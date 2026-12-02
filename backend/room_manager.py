"""Room Manager — Room CRUD and Player Management.

Owns the in-memory registry of all active Room objects. Responsible for:
- Generating unique Room_Code values (6-character alphanumeric, uppercase)
- Adding/removing players
- Host reassignment on host disconnect
- Broadcasting player-list updates
- Disconnection handling with 120-second grace window
- Reconnection handling within the grace window
- Cross-worker message relay via Redis pub/sub (when REDIS_URL is set)
"""

import asyncio
import logging
import os
import random
import string
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional, Any, Union
from uuid import uuid4
import re

from backend.fast_json import json_dumps, json_loads

from backend.models import GameConfig, Player, Room, RoomState, TurnState
from backend import redis_pubsub
from backend.virtual_transport import VirtualTransport

logger = logging.getLogger(__name__)

# Gate [trace] logs behind the TRACE_ENABLED env flag (default OFF).
_TRACE_ENABLED = os.environ.get("TRACE_ENABLED", "false").lower() in ("true", "1", "yes")


# Hard cap on players per room regardless of config
MAX_PLAYERS_HARD_CAP = 12

# Loss-tolerant, high-rate broadcast types. These are safe to drop under
# backpressure at the gateway (a dropped stroke is superseded by the next one).
# Everything else — turn_started, turn_ended, game_over, chat_message,
# hint_update, player_list, etc. — is must-deliver and must NOT be dropped.
LOSSY_BROADCAST_TYPES = frozenset({"stroke", "fill", "clear_canvas", "cursor"})

# Display name constraints
MIN_NAME_LENGTH = 1
MAX_NAME_LENGTH = 20


@dataclass
class PendingJoinRequest:
    request_id: str
    room_code: str
    name: str
    avatar: Optional[str]
    websocket: object
    created_at: float
    timeout_task: Optional[asyncio.Task] = None


@dataclass
class PendingSpectatorRoleRequest:
    request_id: str
    room_code: str
    player_id: str
    name: str
    avatar: Optional[str]
    created_at: float
    timeout_task: Optional[asyncio.Task] = None


@dataclass
class VoteKickState:
    target_id: str
    target_name: str
    initiator_id: str
    initiator_name: str
    room_code: str
    votes: set[str] = field(default_factory=set)
    timeout_task: Optional[asyncio.Task] = None
    created_at: float = field(default_factory=time.time)


class RoomManager:
    """Manages all active rooms in memory."""

    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}  # room_code -> Room
        self._player_to_room: dict[str, str] = {}  # player_id -> room_code (O(1) lookup)
        self._pending_join_requests: dict[str, PendingJoinRequest] = {}  # request_id -> PendingJoinRequest
        self._pending_spectator_role_requests: dict[str, PendingSpectatorRoleRequest] = {}  # request_id -> PendingSpectatorRoleRequest
        self._ws_to_pending_request: dict[object, str] = {}  # websocket -> request_id
        self._ws_to_player: dict[object, dict] = {}  # websocket -> {"player_id": str, "room_code": str}
        self._active_vote_kicks: dict[str, VoteKickState] = {}  # room_code -> VoteKickState
        self._vote_kick_cooldowns: dict[str, dict[str, float]] = {}  # room_code -> {target_id: expire_ts}

    def _generate_room_code(self) -> str:
        """Generate a unique 6-character alphanumeric uppercase room code."""
        while True:
            code = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
            if code not in self.rooms:
                return code

    async def _delete_room(self, room_code: str) -> None:
        """Delete a room and clean up Redis registrations."""
        room = self.rooms.pop(room_code, None)
        if room is not None:
            for p in room.players:
                self._player_to_room.pop(p.id, None)

        # Cancel and clean up any pending join requests for this room
        to_cancel = [rid for rid, req in self._pending_join_requests.items() if req.room_code == room_code]
        for rid in to_cancel:
            req = self._pending_join_requests.pop(rid, None)
            if req:
                if req.timeout_task and not req.timeout_task.done():
                    req.timeout_task.cancel()
                self._ws_to_pending_request.pop(req.websocket, None)

        # Cancel and clean up any pending spectator role requests for this room
        s_to_cancel = [rid for rid, req in self._pending_spectator_role_requests.items() if req.room_code == room_code]
        for rid in s_to_cancel:
            s_req = self._pending_spectator_role_requests.pop(rid, None)
            if s_req and s_req.timeout_task and not s_req.timeout_task.done():
                s_req.timeout_task.cancel()

        # Cancel and clean up any active vote-kick in this room
        vk = self._active_vote_kicks.pop(room_code, None)
        if vk and vk.timeout_task and not vk.timeout_task.done():
            vk.timeout_task.cancel()
        self._vote_kick_cooldowns.pop(room_code, None)

        if redis_pubsub.is_redis_enabled():
            try:
                await redis_pubsub.unsubscribe_room(room_code)
                await redis_pubsub.unregister_room_with_ttl(room_code)
                await redis_pubsub.remove_room_worker(room_code)
                await redis_pubsub.remove_room_info(room_code)
                # Report updated load after room deletion
                await redis_pubsub.report_worker_load(
                    len([r for r in self.rooms.values() if not r.is_proxy]),
                    sum(len(r.players) for r in self.rooms.values()),
                )
            except Exception as e:
                logger.error("Failed to clean up Redis for room %s: %s", room_code, e)

    def _validate_name(self, name: str) -> str | None:
        """Validate display name. Returns error message or None if valid."""
        if not isinstance(name, str):
            return "Display name must be a string"
        if len(name) < MIN_NAME_LENGTH or len(name) > MAX_NAME_LENGTH:
            return f"Display name must be between {MIN_NAME_LENGTH} and {MAX_NAME_LENGTH} characters"
        return None

    def _serialize_player(
        self,
        player: Player,
        room: Optional[Room] = None,
        is_host: Optional[bool] = None,
    ) -> dict:
        """Serialize a Player to a JSON-safe dict (excludes websocket)."""
        data = {
            "id": player.id,
            "name": player.name,
            "score": player.score,
            "has_guessed": player.has_guessed,
            "is_connected": player.is_connected,
            "is_ready": player.is_ready,
            "is_spectator": getattr(player, "is_spectator", False),
        }
        if is_host is not None:
            data["is_host"] = is_host
        else:
            target_room = room
            if target_room is None:
                rc = self._player_to_room.get(player.id)
                if rc:
                    target_room = self.rooms.get(rc)
            if target_room is not None:
                data["is_host"] = (player.id == target_room.host_id)
            else:
                data["is_host"] = False
        if player.avatar:
            data["avatar"] = player.avatar
        if getattr(player, "session_wins", 0) > 0:
            data["session_wins"] = player.session_wins
        if getattr(player, "session_score", 0) > 0:
            data["session_score"] = player.session_score
        return data

    def _serialize_config(self, config: GameConfig) -> dict:
        """Serialize a GameConfig to a JSON-safe dict."""
        return {
            "num_rounds": config.num_rounds,
            "turn_duration": config.turn_duration,
            "max_players": config.max_players,
            "custom_words": list(config.custom_words) if getattr(config, "custom_words", None) else [],
            "is_private": bool(getattr(config, "password", None)),
        }

    def snapshot_room(self, room: Room) -> dict:
        """Serialize a room's complete state into a JSON-safe dict for Redis snapshotting."""
        turn_data = None
        if room.turn is not None:
            turn_data = {
                "drawer_id": room.turn.drawer_id,
                "word": room.turn.word,
                "hint": room.turn.hint,
                "start_time": room.turn.start_time,
                "word_choices": room.turn.word_choices,
                "guess_order": list(room.turn.guess_order),
            }

        cfg_dict = self._serialize_config(room.config)
        if getattr(room.config, "password", None):
            cfg_dict["_password"] = room.config.password

        return {
            "code": room.code,
            "host_id": room.host_id,
            "state": room.state.value,
            "current_round": room.current_round,
            "drawer_index": room.drawer_index,
            "config": cfg_dict,
            "used_words": list(room.used_words),
            "word_pool": list(room.word_pool),
            "players": [
                {
                    "id": p.id,
                    "name": p.name,
                    "score": p.score,
                    "has_guessed": p.has_guessed,
                    "is_connected": p.is_connected,
                    "is_ready": p.is_ready,
                    "avatar": p.avatar,
                    "disconnect_time": p.disconnect_time,
                }
                for p in room.players
            ],
            "turn": turn_data,
            "snapshot_time": time.time(),
        }

    def restore_room(self, snapshot: dict) -> Room:
        """Reconstruct a Room instance from a snapshot dict and register in local maps."""
        cfg_data = snapshot.get("config", {})
        config = GameConfig(
            num_rounds=cfg_data.get("num_rounds", 3),
            turn_duration=cfg_data.get("turn_duration", 80),
            max_players=cfg_data.get("max_players", 12),
            custom_words=cfg_data.get("custom_words", []),
            password=cfg_data.get("_password"),
        )

        state_str = snapshot.get("state", "lobby")
        try:
            state = RoomState(state_str)
        except ValueError:
            state = RoomState.LOBBY

        room = Room(
            code=snapshot["code"],
            host_id=snapshot["host_id"],
            config=config,
            state=state,
            current_round=snapshot.get("current_round", 0),
            drawer_index=snapshot.get("drawer_index", 0),
            used_words=set(snapshot.get("used_words", [])),
            word_pool=deque(snapshot.get("word_pool", [])),
        )

        for p_data in snapshot.get("players", []):
            p = Player(
                id=p_data["id"],
                name=p_data["name"],
                score=p_data.get("score", 0),
                has_guessed=p_data.get("has_guessed", False),
                is_connected=False,  # Reconnection restores connection
                is_ready=p_data.get("is_ready", False),
                avatar=p_data.get("avatar"),
                disconnect_time=p_data.get("disconnect_time") or time.time(),
            )
            room.add_player(p)
            self._player_to_room[p.id] = room.code

        turn_data = snapshot.get("turn")
        if turn_data and state in (RoomState.PLAYING, RoomState.WORD_SELECTION):
            room.turn = TurnState(
                drawer_id=turn_data["drawer_id"],
                word=turn_data["word"],
                hint=turn_data.get("hint", []),
                start_time=time.time(),  # refresh start time for restored turn
                word_choices=turn_data.get("word_choices", []),
                guess_order=turn_data.get("guess_order", []),
            )

        self.rooms[room.code] = room
        logger.info(
            "Restored room %s from snapshot (state=%s, players=%d)",
            room.code, room.state.value, len(room.players)
        )
        return room

    async def drain_active_rooms(self) -> int:
        """Snapshot all locally owned non-proxy rooms to Redis and notify players."""
        count = 0
        local_rooms = [r for r in self.rooms.values() if not r.is_proxy]
        logger.info("Draining %d local active rooms...", len(local_rooms))
        for room in local_rooms:
            try:
                # Notify players in this room to trigger reconnect
                await self.broadcast(
                    room.code,
                    {
                        "type": "worker_draining",
                        "payload": {
                            "room_code": room.code,
                            "action": "reconnect",
                            "message": "Worker is restarting. Reconnecting...",
                        },
                    },
                )
                # Snapshot room to Redis
                snapshot = self.snapshot_room(room)
                await redis_pubsub.save_room_snapshot(room.code, snapshot)
                count += 1
            except Exception as e:
                logger.error("Failed to drain room %s: %s", room.code, e)
        return count

    async def create_room(
        self,
        name: str,
        websocket,
        avatar: Optional[str] = None,
        password: Optional[str] = None,
        max_players: Optional[int] = None,
    ) -> dict:
        """Create a new room with the given player as host.

        Args:
            name: Display name for the host player.
            websocket: WebSocket connection for the host.
            avatar: Optional avatar identifier for the host player.
            password: Optional room password for private rooms.
            max_players: Optional maximum active players (2–12). Defaults to 12.

        Returns:
            A dict payload for the `room_created` message, or an error payload.
        """
        # Reject new room creations if worker is draining
        if redis_pubsub.is_worker_draining():
            return {
                "type": "error",
                "payload": {
                    "code": "WORKER_DRAINING",
                    "message": "Worker is draining and cannot accept new rooms",
                },
            }
        # Validate name
        name_error = self._validate_name(name)
        if name_error:
            return {
                "type": "error",
                "payload": {"code": "INVALID_NAME", "message": name_error},
            }

        # Generate room code and player ID
        room_code = self._generate_room_code()
        player_id = str(uuid4())

        # Create the host player
        host = Player(id=player_id, name=name, websocket=websocket, avatar=avatar)

        # Create the room with optional password and max_players
        pwd = password.strip()[:64] if isinstance(password, str) and password.strip() else None
        cfg_kwargs: dict[str, Any] = {"password": pwd}
        if max_players is not None and isinstance(max_players, int) and 2 <= max_players <= 12:
            cfg_kwargs["max_players"] = max_players
        config = GameConfig(**cfg_kwargs)
        room = Room(code=room_code, host_id=player_id, config=config)
        room.add_player(host)
        self.rooms[room_code] = room
        self._player_to_room[player_id] = room_code

        # Register room ownership and subscribe in Redis (no-op if not configured).
        # These four registrations are INDEPENDENT writes, so issue them
        # concurrently with asyncio.gather instead of five sequential round-trips.
        # create_room is processed inline on a per-worker gRPC stream (sequential
        # `async for`), so serial Redis RTTs here directly serialize room creation
        # and produce the multi-second create tail observed under a connect burst.
        # Parallelizing collapses ~5 RTTs of head-of-line blocking to ~1.
        if redis_pubsub.is_redis_enabled():
            await asyncio.gather(
                redis_pubsub.register_room_with_ttl(room_code),
                redis_pubsub.register_room_worker(room_code),
                redis_pubsub.subscribe_room(room_code),
                redis_pubsub.set_room_info(room_code, {
                    "state": room.state.value,
                    "player_count": len(room.players),
                    "config": self._serialize_config(room.config),
                    "host_id": player_id,
                }),
                redis_pubsub.report_worker_load(
                    len([r for r in self.rooms.values() if not r.is_proxy]),
                    sum(len(r.players) for r in self.rooms.values()),
                ),
            )

        return {
            "type": "room_created",
            "payload": {
                "room_code": room_code,
                "player_id": player_id,
                "players": [self._serialize_player(p) for p in room.players],
                "config": self._serialize_config(room.config),
            },
        }

    async def join_room(
        self,
        name: str,
        room_code: str,
        websocket,
        avatar: Optional[str] = None,
        as_spectator: bool = False,
        password: Optional[str] = None,
    ) -> dict:
        """Join an existing room.

        If the room exists locally and is owned by this worker, joins directly.
        If the room is on another worker (including when a proxy room already
        exists locally from a previous joiner), sends an RPC request to the
        owning worker to register the player, then tracks the player locally
        as a proxy.

        Args:
            name: Display name for the joining player.
            room_code: The room code to join.
            websocket: WebSocket connection for the player.
            avatar: Optional avatar identifier for the joining player.
            as_spectator: True if joining as a spectator.
            password: Optional password for private rooms.

        Returns:
            A dict payload for the `room_joined` message, or an error payload.
        """
        # Validate name
        name_error = self._validate_name(name)
        if name_error:
            return {
                "type": "error",
                "payload": {"code": "INVALID_NAME", "message": name_error},
            }

        # Check room exists locally first
        room = self.rooms.get(room_code)
        if room is not None and not room.is_proxy:
            # Room is truly owned by this worker — join directly
            return await self._join_room_local(
                room, room_code, name, websocket, avatar=avatar, as_spectator=as_spectator, password=password
            )

        # Room is either not local or is a proxy (owned by another worker).
        # In both cases, route via RPC to the owning worker.
        if redis_pubsub.is_redis_enabled():
            owner_worker = None
            for _attempt in range(5):
                owner_worker = await redis_pubsub.get_room_worker_with_ttl(room_code)
                if owner_worker is not None:
                    break
                # Room may not be registered yet — brief wait
                await asyncio.sleep(0.3)
            if owner_worker is not None:
                return await self._join_room_remote(
                    room_code, name, websocket, owner_worker, avatar=avatar, as_spectator=as_spectator, password=password
                )

        # Check if a snapshot exists from a drained or restarted worker
        if redis_pubsub.is_redis_enabled():
            snapshot = await redis_pubsub.get_room_snapshot(room_code)
            if snapshot:
                room = self.restore_room(snapshot)
                await redis_pubsub.delete_room_snapshot(room_code)
                await asyncio.gather(
                    redis_pubsub.register_room_with_ttl(room_code),
                    redis_pubsub.register_room_worker(room_code),
                    redis_pubsub.subscribe_room(room_code),
                    return_exceptions=True,
                )
                return await self._join_room_local(
                    room, room_code, name, websocket, avatar=avatar, as_spectator=as_spectator, password=password
                )

        return {
            "type": "error",
            "payload": {"code": "ROOM_NOT_FOUND", "message": "Room not found"},
        }

    async def _join_room_local(
        self,
        room,
        room_code: str,
        name: str,
        websocket,
        avatar: Optional[str] = None,
        as_spectator: bool = False,
        password: Optional[str] = None,
    ) -> dict:
        """Join a room that exists on this worker."""
        # Check room password if configured
        if getattr(room.config, "password", None):
            provided_pwd = (password or "").strip()
            if not provided_pwd:
                return {
                    "type": "error",
                    "payload": {
                        "code": "PASSWORD_REQUIRED",
                        "message": "This room is private. Please enter the password.",
                    },
                }
            if provided_pwd != room.config.password:
                return {
                    "type": "error",
                    "payload": {
                        "code": "INVALID_PASSWORD",
                        "message": "Incorrect room password",
                    },
                }

        is_spectator = as_spectator

        # Active player limit & spectator limit
        active_count = sum(1 for p in room.players if not getattr(p, "is_spectator", False))
        spectator_count = sum(1 for p in room.players if getattr(p, "is_spectator", False))

        # Mid-game join with host approval:
        # If room is in active match (not in lobby) and not explicitly joining as spectator:
        if room.state != RoomState.LOBBY and not as_spectator:
            # Check if both player capacity and spectator capacity are full
            if active_count >= min(room.config.max_players, MAX_PLAYERS_HARD_CAP) and spectator_count >= 50:
                return {
                    "type": "error",
                    "payload": {"code": "ROOM_FULL", "message": "Room is full"},
                }

            host = room.get_player(room.host_id)
            if not host or not host.is_connected or not host.websocket:
                return {
                    "type": "error",
                    "payload": {
                        "code": "HOST_UNAVAILABLE",
                        "message": "Room host is currently unavailable to approve join requests.",
                    },
                }

            request_id = str(uuid4())
            req = PendingJoinRequest(
                request_id=request_id,
                room_code=room_code,
                name=name,
                avatar=avatar,
                websocket=websocket,
                created_at=time.time(),
            )
            self._pending_join_requests[request_id] = req
            self._ws_to_pending_request[websocket] = request_id
            if not hasattr(room, "_pending_join_requests"):
                room._pending_join_requests = {}
            room._pending_join_requests[request_id] = req

            async def _timeout_request():
                try:
                    await asyncio.sleep(30.0)
                    await self._handle_join_request_timeout(request_id)
                except asyncio.CancelledError:
                    pass

            req.timeout_task = asyncio.create_task(_timeout_request())

            # Notify the host
            try:
                msg = {
                    "type": "join_request_received",
                    "payload": {
                        "request_id": request_id,
                        "player_name": name,
                        "avatar": avatar,
                        "room_code": room_code,
                    },
                }
                if hasattr(host.websocket, "send_text"):
                    await host.websocket.send_text(json_dumps(msg))
                elif hasattr(host.websocket, "send_json"):
                    await host.websocket.send_json(msg)
            except Exception as e:
                logger.warning("Failed to send join_request_received to host: %s", e)

            return {
                "type": "join_request_pending",
                "payload": {
                    "request_id": request_id,
                    "room_code": room_code,
                    "message": "Waiting for host approval...",
                },
            }

        if not is_spectator and active_count >= min(room.config.max_players, MAX_PLAYERS_HARD_CAP):
            return {
                "type": "error",
                "payload": {"code": "ROOM_FULL", "message": "Room is full"},
            }

        if is_spectator and spectator_count >= 50:
            return {
                "type": "error",
                "payload": {"code": "ROOM_FULL", "message": "Spectator capacity reached"},
            }

        # Create the new player
        player_id = str(uuid4())
        player = Player(id=player_id, name=name, websocket=websocket, avatar=avatar, is_spectator=is_spectator)
        room.add_player(player)
        self._player_to_room[player_id] = room_code
        self._ws_to_player[websocket] = {"player_id": player_id, "room_code": room_code}

        # Update room info in Redis
        if redis_pubsub.is_redis_enabled():
            await redis_pubsub.set_room_info(room_code, {
                "state": room.state.value,
                "player_count": len(room.players),
                "config": self._serialize_config(room.config),
                "host_id": room.host_id,
            })

        # Broadcast updated player list to all existing players
        await self.broadcast(
            room_code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p) for p in room.players]
                },
            },
        )

        resp_payload = {
            "room_code": room_code,
            "player_id": player_id,
            "players": [self._serialize_player(p) for p in room.players],
            "config": self._serialize_config(room.config),
            "state": room.state.value,
            "is_spectator": is_spectator,
            "current_round": room.current_round,
            "total_rounds": room.config.num_rounds,
            "host_id": room.host_id,
            "drawer_id": room.turn.drawer_id if room.turn else None,
            "hint": room.turn.hint if room.turn else [],
            "voice_peers": dict(getattr(room, "_voice_peers", {})),
        }
        if room.turn is not None and room.state == RoomState.PLAYING:
            elapsed = time.time() - room.turn.start_time
            remaining = max(0, int(room.config.turn_duration - elapsed))
            resp_payload["duration"] = remaining
            if getattr(room.turn, "theme", None):
                resp_payload["theme"] = room.turn.theme

        return {
            "type": "room_joined",
            "payload": resp_payload,
        }

    async def _join_room_remote(
        self,
        room_code: str,
        name: str,
        websocket,
        owner_worker: str,
        avatar: Optional[str] = None,
        as_spectator: bool = False,
        password: Optional[str] = None,
    ) -> dict:
        """Join a room that exists on another worker via Redis RPC.

        The player's WebSocket lives on this worker. We register the player
        on the owning worker (so it's part of the room's player list), but
        keep the WebSocket reference locally. Broadcasts from the owning
        worker reach us via Redis pub/sub.
        """
        from uuid import uuid4 as _uuid4

        # Generate player_id locally
        player_id = str(_uuid4())
        request_id = str(_uuid4())

        # Subscribe to this room's Redis channel so we receive broadcasts
        await redis_pubsub.subscribe_room(room_code)

        # Send RPC to the owning worker
        await redis_pubsub.publish_rpc_request(owner_worker, {
            "type": "join_room",
            "request_id": request_id,
            "room_code": room_code,
            "player_id": player_id,
            "player_name": name,
            "avatar": avatar,
            "as_spectator": as_spectator,
            "password": password,
        })

        # Wait for response from the owning worker
        response = await redis_pubsub.wait_for_rpc_response(request_id, timeout=5.0)
        if response is None:
            await redis_pubsub.unsubscribe_room(room_code)
            return {
                "type": "error",
                "payload": {"code": "ROOM_NOT_FOUND", "message": "Room owner did not respond"},
            }

        if response.get("type") == "error":
            await redis_pubsub.unsubscribe_room(room_code)
            return response

        # Success — create a local proxy room to track this player's WebSocket
        # This allows broadcasts received from Redis to be forwarded to this client
        if room_code not in self.rooms:
            # Create a minimal proxy room (only used for WebSocket routing)
            proxy_room = Room(code=room_code, host_id=response["payload"].get("host_id", ""))
            proxy_room.state = RoomState.LOBBY
            proxy_room.is_proxy = True
            self.rooms[room_code] = proxy_room

        proxy_room = self.rooms[room_code]
        player = Player(id=player_id, name=name, websocket=websocket, avatar=avatar)
        proxy_room.add_player(player)
        self._player_to_room[player_id] = room_code

        return response

    async def _handle_join_request_timeout(self, request_id: str) -> None:
        """Handle 30s timeout on an unapproved join request."""
        req = self._pending_join_requests.pop(request_id, None)
        if not req:
            return
        self._ws_to_pending_request.pop(req.websocket, None)
        room = self.rooms.get(req.room_code)
        if room and hasattr(room, "_pending_join_requests"):
            room._pending_join_requests.pop(request_id, None)

        # Notify joiner
        try:
            msg = {
                "type": "join_request_declined",
                "payload": {
                    "request_id": request_id,
                    "reason": "timeout",
                    "message": "Host did not respond to your join request.",
                },
            }
            if hasattr(req.websocket, "send_text"):
                await req.websocket.send_text(json_dumps(msg))
            elif hasattr(req.websocket, "send_json"):
                await req.websocket.send_json(msg)
        except Exception:
            pass

        # Broadcast to room so host UI dismisses the card
        if room:
            await self.broadcast(
                room.code,
                {
                    "type": "join_request_resolved",
                    "payload": {"request_id": request_id, "status": "timeout"},
                },
            )

    async def cancel_pending_join_request(self, identifier: Union[object, str]) -> None:
        """Cancel a pending join request when the joiner cancels or disconnects."""
        if isinstance(identifier, str):
            request_id = identifier
            req = self._pending_join_requests.pop(request_id, None)
            if not req:
                # Also check by websocket.player_id if identifier is player_id
                for rid, r in list(self._pending_join_requests.items()):
                    if getattr(r.websocket, "player_id", None) == identifier:
                        req = self._pending_join_requests.pop(rid, None)
                        request_id = rid
                        break
        else:
            request_id = self._ws_to_pending_request.pop(identifier, None)
            req = self._pending_join_requests.pop(request_id, None) if request_id else None

        if not req:
            return

        if req.timeout_task and not req.timeout_task.done():
            req.timeout_task.cancel()

        self._ws_to_pending_request.pop(req.websocket, None)
        room = self.rooms.get(req.room_code)
        if room and hasattr(room, "_pending_join_requests"):
            room._pending_join_requests.pop(req.request_id, None)

        # Broadcast to room so host UI dismisses the card
        if room:
            await self.broadcast(
                room.code,
                {
                    "type": "join_request_resolved",
                    "payload": {
                        "request_id": req.request_id,
                        "status": "cancelled",
                        "player_name": req.name,
                    },
                },
            )

    async def respond_join_request(self, host_player_id: str, request_id: str, action: str) -> dict:
        """Handle host approval response for a pending mid-game join request.

        Args:
            host_player_id: ID of the host responding to the request.
            request_id: UUID of the pending join request.
            action: One of 'accept_player', 'accept_spectator', or 'decline'.
        """
        req = self._pending_join_requests.get(request_id)
        if not req:
            return {
                "type": "error",
                "payload": {"code": "REQUEST_NOT_FOUND", "message": "Join request not found or expired"},
            }

        room = self.rooms.get(req.room_code)
        if not room:
            return {
                "type": "error",
                "payload": {"code": "ROOM_NOT_FOUND", "message": "Room not found"},
            }

        if room.host_id != host_player_id:
            return {
                "type": "error",
                "payload": {"code": "PERMISSION_DENIED", "message": "Only the host can respond to join requests"},
            }

        if action == "decline":
            if req.timeout_task and not req.timeout_task.done():
                req.timeout_task.cancel()
            self._pending_join_requests.pop(request_id, None)
            self._ws_to_pending_request.pop(req.websocket, None)
            if hasattr(room, "_pending_join_requests"):
                room._pending_join_requests.pop(request_id, None)

            # Notify requester
            try:
                d_msg = {
                    "type": "join_request_declined",
                    "payload": {
                        "request_id": request_id,
                        "reason": "declined",
                        "message": "The host declined your join request.",
                    },
                }
                if hasattr(req.websocket, "send_text"):
                    await req.websocket.send_text(json_dumps(d_msg))
                elif hasattr(req.websocket, "send_json"):
                    await req.websocket.send_json(d_msg)
            except Exception:
                pass

            resolved_msg = {
                "type": "join_request_resolved",
                "payload": {"request_id": request_id, "status": "declined"},
            }
            await self.broadcast(room.code, resolved_msg)
            return resolved_msg

        is_spectator = (action == "accept_spectator")
        active_count = sum(1 for p in room.players if not getattr(p, "is_spectator", False))
        spectator_count = sum(1 for p in room.players if getattr(p, "is_spectator", False))

        if not is_spectator and active_count >= min(room.config.max_players, MAX_PLAYERS_HARD_CAP):
            return {
                "type": "error",
                "payload": {
                    "code": "ROOM_FULL",
                    "message": "Room has reached maximum active players. You can accept them as spectator.",
                },
            }

        if is_spectator and spectator_count >= 50:
            return {
                "type": "error",
                "payload": {"code": "ROOM_FULL", "message": "Spectator capacity reached"},
            }

        # Cancel timeout and pop request
        if req.timeout_task and not req.timeout_task.done():
            req.timeout_task.cancel()
        self._pending_join_requests.pop(request_id, None)
        self._ws_to_pending_request.pop(req.websocket, None)
        if hasattr(room, "_pending_join_requests"):
            room._pending_join_requests.pop(request_id, None)

        player_id = str(uuid4())
        player = Player(
            id=player_id,
            name=req.name,
            websocket=req.websocket,
            avatar=req.avatar,
            score=0,
            is_spectator=is_spectator,
            is_connected=True,
            has_guessed=False,
        )
        room.add_player(player)
        self._player_to_room[player_id] = room.code
        self._ws_to_player[req.websocket] = {"player_id": player_id, "room_code": room.code}

        # Cancel insufficient players countdown if now >= 2 connected players
        connected = sum(1 for p in room.players if p.is_connected)
        if connected >= 2:
            task = getattr(room, '_insufficient_players_task', None)
            if task and not task.done():
                task.cancel()
                room._insufficient_players_task = None

        if redis_pubsub.is_redis_enabled():
            await redis_pubsub.set_room_info(room.code, {
                "state": room.state.value,
                "player_count": len(room.players),
                "config": self._serialize_config(room.config),
                "host_id": room.host_id,
            })

        # Broadcast updated player list
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p, room=room) for p in room.players]
                },
            },
        )

        # Broadcast system chat announcement
        join_msg = (
            f"👁️ {player.name} joined as a spectator."
            if is_spectator
            else f"🎮 {player.name} joined the game!"
        )
        await self.broadcast(
            room.code,
            {
                "type": "chat_message",
                "payload": {
                    "sender_id": "",
                    "sender_name": "System",
                    "text": join_msg,
                    "type": "system",
                },
            },
        )

        resp_payload = {
            "room_code": room.code,
            "player_id": player_id,
            "players": [self._serialize_player(p, room=room) for p in room.players],
            "config": self._serialize_config(room.config),
            "state": room.state.value,
            "is_spectator": is_spectator,
            "current_round": room.current_round,
            "total_rounds": room.config.num_rounds,
            "host_id": room.host_id,
            "drawer_id": room.turn.drawer_id if room.turn else None,
            "hint": room.turn.hint if room.turn else [],
            "voice_peers": dict(getattr(room, "_voice_peers", {})),
        }
        if room.turn is not None and room.state == RoomState.PLAYING:
            elapsed = time.time() - room.turn.start_time
            remaining = max(0, int(room.config.turn_duration - elapsed))
            resp_payload["duration"] = remaining
            if getattr(room.turn, "theme", None):
                resp_payload["theme"] = room.turn.theme

        # Send room_joined to requester
        joined_msg = {"type": "room_joined", "payload": resp_payload}
        try:
            if hasattr(req.websocket, "send_text"):
                await req.websocket.send_text(json_dumps(joined_msg))
            elif hasattr(req.websocket, "send_json"):
                await req.websocket.send_json(joined_msg)
        except Exception as e:
            logger.warning("Failed to send room_joined to accepted player: %s", e)

        # Update VirtualTransport player_id if running via gRPC
        if hasattr(req.websocket, "player_id"):
            req.websocket.player_id = player_id

        resolved_msg = {
            "type": "join_request_resolved",
            "payload": {
                "request_id": request_id,
                "status": "accepted_spectator" if is_spectator else "accepted_player",
                "player_id": player_id,
            },
        }

        # Broadcast join_request_resolved to room so host approval card disappears immediately
        await self.broadcast(room.code, resolved_msg)

        return resolved_msg

    async def request_become_player(self, player_id: str) -> dict:
        """Allow a spectator in the room to request becoming an active player.

        Enforces a hard limit of 2 requests per game to prevent spamming.
        """
        room = self._find_room_by_player(player_id)
        if not room:
            return {
                "type": "error",
                "payload": {"code": "ROOM_NOT_FOUND", "message": "Player is not in a room"},
            }

        player = room.get_player(player_id)
        if not player or not player.is_connected:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_NOT_FOUND", "message": "Player not found or disconnected"},
            }

        if not getattr(player, "is_spectator", False):
            return {
                "type": "error",
                "payload": {"code": "ALREADY_PLAYER", "message": "You are already an active player"},
            }

        # Check limit: maximum 2 requests per game
        if getattr(player, "become_player_requests_count", 0) >= 2:
            return {
                "type": "error",
                "payload": {
                    "code": "MAX_REQUESTS_EXCEEDED",
                    "message": "You have reached the maximum of 2 player join requests for this game.",
                },
            }

        # Check if a request from this player is already pending
        if not hasattr(room, "_pending_spectator_role_requests"):
            room._pending_spectator_role_requests = {}
        for r in room._pending_spectator_role_requests.values():
            if r.player_id == player_id:
                return {
                    "type": "error",
                    "payload": {
                        "code": "REQUEST_ALREADY_PENDING",
                        "message": "Your request to join as a player is already pending host approval.",
                    },
                }

        # Check room active player capacity
        active_count = sum(1 for p in room.players if not getattr(p, "is_spectator", False))
        if active_count >= min(room.config.max_players, MAX_PLAYERS_HARD_CAP):
            return {
                "type": "error",
                "payload": {
                    "code": "ROOM_FULL",
                    "message": "Room has reached maximum active players.",
                },
            }

        player.become_player_requests_count = getattr(player, "become_player_requests_count", 0) + 1
        request_id = str(uuid4())

        # Auto-expire after 45 seconds if host doesn't respond
        async def _expire_request():
            try:
                await asyncio.sleep(45)
                req = self._pending_spectator_role_requests.pop(request_id, None)
                if hasattr(room, "_pending_spectator_role_requests"):
                    room._pending_spectator_role_requests.pop(request_id, None)
                if req and player.websocket and player.is_connected:
                    exp_msg = {
                        "type": "spectator_role_request_declined",
                        "payload": {
                            "request_id": request_id,
                            "reason": "expired",
                            "message": "Host did not respond in time.",
                            "requests_remaining": max(0, 2 - player.become_player_requests_count),
                        },
                    }
                    try:
                        if hasattr(player.websocket, "send_text"):
                            await player.websocket.send_text(json_dumps(exp_msg))
                        elif hasattr(player.websocket, "send_json"):
                            await player.websocket.send_json(exp_msg)
                    except Exception:
                        pass
                await self.broadcast(
                    room.code,
                    {
                        "type": "spectator_role_request_resolved",
                        "payload": {"request_id": request_id, "status": "expired"},
                    },
                )
            except asyncio.CancelledError:
                pass

        timeout_task = asyncio.create_task(_expire_request())
        req = PendingSpectatorRoleRequest(
            request_id=request_id,
            room_code=room.code,
            player_id=player_id,
            name=player.name,
            avatar=player.avatar,
            created_at=time.time(),
            timeout_task=timeout_task,
        )
        self._pending_spectator_role_requests[request_id] = req
        room._pending_spectator_role_requests[request_id] = req

        # Send notification to host
        host = room.get_player(room.host_id)
        if host and host.websocket and host.is_connected:
            h_msg = {
                "type": "spectator_role_request_received",
                "payload": {
                    "request_id": request_id,
                    "player_id": player.id,
                    "player_name": player.name,
                    "avatar": player.avatar,
                    "room_code": room.code,
                },
            }
            try:
                if hasattr(host.websocket, "send_text"):
                    await host.websocket.send_text(json_dumps(h_msg))
                elif hasattr(host.websocket, "send_json"):
                    await host.websocket.send_json(h_msg)
            except Exception:
                pass

        return {
            "type": "become_player_request_pending",
            "payload": {
                "request_id": request_id,
                "requests_remaining": max(0, 2 - player.become_player_requests_count),
            },
        }

    async def respond_spectator_role_request(
        self, host_player_id: str, request_id: str, action: str
    ) -> dict:
        """Handle host approval or decline for a spectator requesting to become a player."""
        req = self._pending_spectator_role_requests.get(request_id)
        if not req:
            return {
                "type": "error",
                "payload": {"code": "REQUEST_NOT_FOUND", "message": "Spectator request not found or expired"},
            }

        room = self.rooms.get(req.room_code)
        if not room:
            return {
                "type": "error",
                "payload": {"code": "ROOM_NOT_FOUND", "message": "Room not found"},
            }

        if room.host_id != host_player_id:
            return {
                "type": "error",
                "payload": {"code": "PERMISSION_DENIED", "message": "Only the host can respond to requests"},
            }

        if req.timeout_task and not req.timeout_task.done():
            req.timeout_task.cancel()
        self._pending_spectator_role_requests.pop(request_id, None)
        if hasattr(room, "_pending_spectator_role_requests"):
            room._pending_spectator_role_requests.pop(request_id, None)

        player = room.get_player(req.player_id)

        if action == "decline":
            if player and player.websocket and player.is_connected:
                d_msg = {
                    "type": "spectator_role_request_declined",
                    "payload": {
                        "request_id": request_id,
                        "reason": "declined",
                        "message": "The host declined your request to join as a player.",
                        "requests_remaining": max(0, 2 - getattr(player, "become_player_requests_count", 0)),
                    },
                }
                try:
                    if hasattr(player.websocket, "send_text"):
                        await player.websocket.send_text(json_dumps(d_msg))
                    elif hasattr(player.websocket, "send_json"):
                        await player.websocket.send_json(d_msg)
                except Exception:
                    pass

            resolved_msg = {
                "type": "spectator_role_request_resolved",
                "payload": {"request_id": request_id, "status": "declined"},
            }
            await self.broadcast(room.code, resolved_msg)
            return resolved_msg

        # action == "accept"
        if not player or not player.is_connected:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_NOT_FOUND", "message": "Player disconnected before approval"},
            }

        active_count = sum(1 for p in room.players if not getattr(p, "is_spectator", False))
        if active_count >= min(room.config.max_players, MAX_PLAYERS_HARD_CAP):
            return {
                "type": "error",
                "payload": {"code": "ROOM_FULL", "message": "Room has reached maximum active players."},
            }

        # Transition spectator to active player with 0 score
        player.is_spectator = False
        player.score = 0
        player.has_guessed = False

        # Broadcast updated player list so all clients reflect the change immediately
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p, room=room) for p in room.players]
                },
            },
        )

        # Broadcast system chat announcement
        await self.broadcast(
            room.code,
            {
                "type": "chat_message",
                "payload": {
                    "id": str(uuid4()),
                    "sender_id": "",
                    "sender_name": "System",
                    "text": f"🎮 {player.name} joined the game as an active player!",
                    "type": "system",
                },
            },
        )

        resolved_msg = {
            "type": "spectator_role_request_resolved",
            "payload": {
                "request_id": request_id,
                "status": "accepted",
                "player_id": player.id,
            },
        }
        await self.broadcast(room.code, resolved_msg)
        return resolved_msg

    async def cancel_spectator_role_request(self, player_id: str, request_id: Optional[str] = None) -> dict:
        """Allow a spectator to cancel their pending request to become a player."""
        room = self._find_room_by_player(player_id)
        if not room:
            return {"type": "spectator_role_request_resolved", "payload": {"status": "cancelled"}}

        req_to_cancel = None
        if hasattr(room, "_pending_spectator_role_requests"):
            for rid, req in list(room._pending_spectator_role_requests.items()):
                if req.player_id == player_id and (request_id is None or rid == request_id):
                    req_to_cancel = req
                    room._pending_spectator_role_requests.pop(rid, None)
                    self._pending_spectator_role_requests.pop(rid, None)
                    break

        if req_to_cancel:
            if req_to_cancel.timeout_task and not req_to_cancel.timeout_task.done():
                req_to_cancel.timeout_task.cancel()
            resolved_msg = {
                "type": "spectator_role_request_resolved",
                "payload": {"request_id": req_to_cancel.request_id, "status": "cancelled"},
            }
            await self.broadcast(room.code, resolved_msg)
            return resolved_msg

        return {"type": "spectator_role_request_resolved", "payload": {"status": "cancelled"}}

    async def remove_player(self, player_id: str) -> None:
        """Remove a player from their room, handling host reassignment and cleanup.

        Args:
            player_id: The ID of the player to remove.
        """
        # Find the room containing this player
        room = self._find_room_by_player(player_id)
        if room is None:
            return

        # Remove the player from the room
        room.remove_player(player_id)
        self._player_to_room.pop(player_id, None)

        # If no players remain, delete the room
        if not room.players:
            await self._delete_room(room.code)
            return

        # If the removed player was the host, reassign host
        if room.host_id == player_id:
            eligible = [p for p in room.players if p.is_connected and not getattr(p, "is_spectator", False)]
            if not eligible:
                eligible = [p for p in room.players if p.is_connected]
            if not eligible and room.players:
                eligible = [room.players[0]]
            if eligible:
                new_host = eligible[0]
                room.host_id = new_host.id
                await self.broadcast(
                    room.code,
                    {
                        "type": "host_changed",
                        "payload": {
                            "new_host_id": new_host.id,
                            "new_host_name": new_host.name,
                        },
                    },
                )

        # Broadcast updated player list to remaining players
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p, room=room) for p in room.players]
                },
            },
        )

    async def handle_disconnect(self, player_id: str, game_engine=None) -> None:
        """Handle a player disconnection with 120-second grace window.

        Marks the player as disconnected, schedules cleanup after 120 seconds,
        and handles game-specific logic (drawer disconnect, insufficient players).

        Args:
            player_id: The ID of the disconnecting player.
            game_engine: Optional game engine module for handling in-game disconnections.
        """
        room = self._find_room_by_player(player_id)
        if room is None:
            await self.cancel_pending_join_request(player_id)
            return

        player = next((p for p in room.players if p.id == player_id), None)
        if player is None:
            return

        # Mark player as disconnected
        player.is_connected = False
        player.disconnect_time = time.time()
        player.websocket = None

        # Check active vote-kick in this room
        if room.code in self._active_vote_kicks:
            vk = self._active_vote_kicks[room.code]
            if vk.target_id == player_id:
                if vk.timeout_task and not vk.timeout_task.done():
                    vk.timeout_task.cancel()
                self._active_vote_kicks.pop(room.code, None)
                await self.broadcast(room.code, {
                    "type": "vote_kick_ended",
                    "payload": {
                        "target_id": player_id,
                        "target_name": vk.target_name,
                        "result": "cancelled",
                        "message": f"Vote to kick {vk.target_name} was cancelled (player disconnected).",
                    },
                })
            else:
                vk.votes.discard(player_id)
                connected_voters = [p for p in room.players if p.is_connected and p.id != vk.target_id]
                if len(connected_voters) < 2:
                    if vk.timeout_task and not vk.timeout_task.done():
                        vk.timeout_task.cancel()
                    self._active_vote_kicks.pop(room.code, None)
                    await self.broadcast(room.code, {
                        "type": "vote_kick_ended",
                        "payload": {
                            "target_id": vk.target_id,
                            "target_name": vk.target_name,
                            "result": "cancelled",
                            "message": f"Vote to kick {vk.target_name} was cancelled (not enough players).",
                        },
                    })
                else:
                    new_req = (len(connected_voters) // 2) + 1
                    if len(vk.votes) >= new_req:
                        if vk.timeout_task and not vk.timeout_task.done():
                            vk.timeout_task.cancel()
                        self._active_vote_kicks.pop(room.code, None)
                        target = room.get_player(vk.target_id)
                        if target:
                            await self._execute_vote_kick_passed(room, target, game_engine)
                    else:
                        await self.broadcast(room.code, {
                            "type": "vote_kick_updated",
                            "payload": {
                                "target_id": vk.target_id,
                                "current_votes": len(vk.votes),
                                "required_votes": new_req,
                            },
                        })

        # If disconnecting player is the host, schedule host reassignment after 3s grace window
        if room.host_id == player_id:
            connected_players = [p for p in room.players if p.is_connected]
            if not connected_players:
                # No connected players remain — delete room if in lobby or game over
                if room.state in (RoomState.LOBBY, RoomState.GAME_OVER):
                    await self._delete_room(room.code)
                    return
            else:
                # Schedule host reassignment after 3 seconds if host does not reconnect
                if getattr(player, "host_reassign_task", None) is not None and not player.host_reassign_task.done():
                    player.host_reassign_task.cancel()

                async def reassign_host_after_timeout():
                    try:
                        await asyncio.sleep(3.0)
                        await self._reassign_host_if_disconnected(room.code, player_id)
                    except asyncio.CancelledError:
                        pass

                player.host_reassign_task = asyncio.create_task(reassign_host_after_timeout())

        # Schedule cleanup task (120 seconds)
        async def cleanup_after_timeout():
            await asyncio.sleep(120)
            await self._permanently_remove_player(player_id)

        player.cleanup_task = asyncio.create_task(cleanup_after_timeout())

        # Broadcast updated player list
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p, room=room) for p in room.players]
                },
            },
        )

        # Handle in-game disconnection scenarios
        if room.state in (RoomState.PLAYING, RoomState.WORD_SELECTION):
            # Check if the disconnecting player is the current drawer
            if room.turn is not None and room.turn.drawer_id == player_id:
                # Drawer disconnected — end turn immediately with 0 points
                if game_engine is not None:
                    from backend.models import TurnEndReason
                    await game_engine.end_turn(room, TurnEndReason.DRAWER_DISCONNECTED, self)
            else:
                # Guesser or spectator disconnected — check if < 2 connected active players remain
                connected_active_count = sum(1 for p in room.players if p.is_connected and not getattr(p, "is_spectator", False))
                if connected_active_count < 2:
                    await self._end_game_insufficient_players(room)
                else:
                    # Check if all remaining connected active guessers have guessed
                    if room.turn is not None and room.state == RoomState.PLAYING:
                        all_guessed = all(
                            p.has_guessed
                            for p in room.players
                            if p.id != room.turn.drawer_id and p.is_connected and not getattr(p, "is_spectator", False)
                        )
                        if all_guessed:
                            if game_engine is not None:
                                from backend.models import TurnEndReason
                                await game_engine.end_turn(room, TurnEndReason.ALL_GUESSED, self)

    async def _reassign_host_if_disconnected(self, room_code: str, old_host_id: str) -> None:
        """Reassign host to another connected player if old host is still disconnected after grace period."""
        room = self.rooms.get(room_code)
        if room is None or room.host_id != old_host_id:
            return
        old_host = room.get_player(old_host_id)
        if old_host is not None and old_host.is_connected:
            return  # Reconnected within 3s

        eligible = [p for p in room.players if p.is_connected and not getattr(p, "is_spectator", False)]
        if not eligible:
            eligible = [p for p in room.players if p.is_connected]
        if not eligible:
            if room.state in (RoomState.LOBBY, RoomState.GAME_OVER):
                await self._delete_room(room.code)
            return

        new_host = eligible[0]
        room.host_id = new_host.id

        await self.broadcast(
            room.code,
            {
                "type": "host_changed",
                "payload": {
                    "new_host_id": new_host.id,
                    "new_host_name": new_host.name,
                },
            },
        )
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p, room=room) for p in room.players]
                },
            },
        )
        await self.broadcast(
            room.code,
            {
                "type": "chat_message",
                "payload": {
                    "sender_id": "",
                    "sender_name": "System",
                    "text": f"👑 {new_host.name} is now the room host.",
                    "type": "system",
                },
            },
        )
        if redis_pubsub.is_redis_enabled():
            await redis_pubsub.set_room_info(room.code, {
                "state": room.state.value,
                "player_count": len(room.players),
                "config": self._serialize_config(room.config),
                "host_id": room.host_id,
            })

        # Forward any pending join requests to the new host
        if hasattr(room, "_pending_join_requests"):
            for req in room._pending_join_requests.values():
                if new_host.websocket:
                    try:
                        f_msg = {
                            "type": "join_request_received",
                            "payload": {
                                "request_id": req.request_id,
                                "player_name": req.name,
                                "avatar": req.avatar,
                                "room_code": room.code,
                            },
                        }
                        if hasattr(new_host.websocket, "send_text"):
                            await new_host.websocket.send_text(json_dumps(f_msg))
                        elif hasattr(new_host.websocket, "send_json"):
                            await new_host.websocket.send_json(f_msg)
                    except Exception:
                        pass

        # Forward any pending spectator role requests to the new host
        if hasattr(room, "_pending_spectator_role_requests"):
            for s_req in room._pending_spectator_role_requests.values():
                if new_host.websocket:
                    try:
                        sf_msg = {
                            "type": "spectator_role_request_received",
                            "payload": {
                                "request_id": s_req.request_id,
                                "player_id": s_req.player_id,
                                "player_name": s_req.name,
                                "avatar": s_req.avatar,
                                "room_code": room.code,
                            },
                        }
                        if hasattr(new_host.websocket, "send_text"):
                            await new_host.websocket.send_text(json_dumps(sf_msg))
                        elif hasattr(new_host.websocket, "send_json"):
                            await new_host.websocket.send_json(sf_msg)
                    except Exception:
                        pass

    async def handle_reconnect(self, name: str, room_code: str, websocket, avatar: Optional[str] = None) -> dict:
        """Handle a player reconnecting within the 120-second grace window.

        Matches by room_code and display name. Cancels the cleanup task,
        restores the player's connection, and broadcasts player_reconnected.

        Args:
            name: Display name of the reconnecting player.
            room_code: The room code to reconnect to.
            websocket: New WebSocket connection for the player.
            avatar: Optional avatar identifier for the reconnecting player.

        Returns:
            A dict payload for the reconnection response, or an error payload.
        """
        room = self.rooms.get(room_code)
        if room is None and redis_pubsub.is_redis_enabled():
            snapshot = await redis_pubsub.get_room_snapshot(room_code)
            if snapshot:
                room = self.restore_room(snapshot)
                await redis_pubsub.delete_room_snapshot(room_code)
                await asyncio.gather(
                    redis_pubsub.register_room_with_ttl(room_code),
                    redis_pubsub.register_room_worker(room_code),
                    redis_pubsub.subscribe_room(room_code),
                    return_exceptions=True,
                )

        if room is None:
            return {
                "type": "error",
                "payload": {"code": "ROOM_NOT_FOUND", "message": "Room not found"},
            }

        # Find disconnected player matching name in this room
        player = next(
            (p for p in room.players if p.name == name and not p.is_connected),
            None,
        )
        if player is None:
            # Fast reconnect fallback: player exists with matching name but is still
            # marked connected (e.g. fast browser refresh where the new connection
            # arrived before the old socket teardown finished). Take over the session.
            player = next(
                (p for p in room.players if p.name == name),
                None,
            )
            if player is not None and player.websocket is not None and player.websocket != websocket:
                try:
                    if hasattr(player.websocket, "close"):
                        asyncio.create_task(player.websocket.close())
                except Exception:
                    pass

        if player is None:
            return {
                "type": "error",
                "payload": {
                    "code": "RECONNECT_FAILED",
                    "message": "No disconnected player with that name found in this room",
                },
            }

        # Cancel the cleanup task
        if player.cleanup_task is not None and not player.cleanup_task.done():
            player.cleanup_task.cancel()
            player.cleanup_task = None

        # Cancel the host reassignment task if any
        if getattr(player, "host_reassign_task", None) is not None and not player.host_reassign_task.done():
            player.host_reassign_task.cancel()
            player.host_reassign_task = None

        # Restore player connection
        player.is_connected = True
        player.disconnect_time = None
        player.websocket = websocket
        if avatar and not player.avatar:
            player.avatar = avatar

        # Check if we should cancel the insufficient players countdown
        connected = sum(1 for p in room.players if p.is_connected)
        if connected >= 2:
            task = getattr(room, '_insufficient_players_task', None)
            if task and not task.done():
                task.cancel()
                room._insufficient_players_task = None
                await self.broadcast(room.code, {"type": "reconnect_resumed", "payload": {}})

        # Broadcast player_reconnected to all players
        await self.broadcast(
            room.code,
            {
                "type": "player_reconnected",
                "payload": {"player_id": player.id, "name": player.name},
            },
        )

        # Broadcast updated player list
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p, room=room) for p in room.players]
                },
            },
        )

        return {
            "type": "reconnected",
            "payload": {
                "room_code": room_code,
                "player_id": player.id,
                "score": player.score,
                "is_host": (player.id == room.host_id),
                "players": [self._serialize_player(p, room=room) for p in room.players],
                "config": self._serialize_config(room.config),
                "state": room.state.value,
                "current_round": room.current_round,
                "host_id": room.host_id,
                "drawer_id": room.turn.drawer_id if room.turn else None,
                "hint": room.turn.hint if room.turn else [],
            },
        }

    async def _permanently_remove_player(self, player_id: str) -> None:
        """Permanently remove a player after the 120-second grace window expires.

        Removes the player record and all associated data from the room.
        Broadcasts updated player list. Ends the game if < 2 connected players remain.

        Args:
            player_id: The ID of the player to permanently remove.
        """
        room = self._find_room_by_player(player_id)
        if room is None:
            return

        # Remove the player from the room
        room.remove_player(player_id)
        self._player_to_room.pop(player_id, None)

        # If no players or no connected players remain, delete the room
        if not room.players or not any(p.is_connected for p in room.players):
            await self._delete_room(room.code)
            return

        # If the removed player was the host, reassign host
        if room.host_id == player_id:
            eligible = [p for p in room.players if p.is_connected and not getattr(p, "is_spectator", False)]
            if not eligible:
                eligible = [p for p in room.players if p.is_connected]
            if not eligible and room.players:
                eligible = [room.players[0]]
            if eligible:
                new_host = eligible[0]
                room.host_id = new_host.id
                await self.broadcast(
                    room.code,
                    {
                        "type": "host_changed",
                        "payload": {
                            "new_host_id": new_host.id,
                            "new_host_name": new_host.name,
                        },
                    },
                )

        # Broadcast updated player list
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p, room=room) for p in room.players]
                },
            },
        )

        # Check if < 2 connected players remain during an active game
        if room.state in (RoomState.PLAYING, RoomState.WORD_SELECTION):
            connected_count = sum(1 for p in room.players if p.is_connected)
            if connected_count < 2:
                await self._end_game_insufficient_players(room)

    async def _end_game_insufficient_players(self, room: Room) -> None:
        """Start a 20-second countdown before ending the game due to insufficient connected players.

        If a player reconnects during the countdown, it will be cancelled.
        Broadcasts `waiting_for_reconnect` message to remaining players.

        Args:
            room: The Room instance.
        """
        # If already waiting, don't start another countdown
        if getattr(room, '_insufficient_players_task', None) is not None:
            return

        # Broadcast warning to remaining players
        await self.broadcast(room.code, {
            "type": "waiting_for_reconnect",
            "payload": {"seconds": 20},
        })

        # Schedule actual game end after 20 seconds
        async def end_after_wait():
            await asyncio.sleep(20)
            # Check again if still insufficient
            connected = sum(1 for p in room.players if p.is_connected)
            if connected < 2:
                # Actually end the game now
                await self._end_game_insufficient_players_immediate(room)
            room._insufficient_players_task = None

        room._insufficient_players_task = asyncio.create_task(end_after_wait())

    async def _end_game_insufficient_players_immediate(self, room: Room) -> None:
        """Immediately end the game due to insufficient connected players.

        Cancels any active turn timers and broadcasts game_ended_insufficient_players.

        Args:
            room: The Room instance.
        """
        # Cancel any active turn tasks
        if room.turn is not None:
            for task in (room.turn.timer_task, room.turn.hint_task_40, room.turn.hint_task_70):
                if task is not None and not task.done():
                    task.cancel()
            room.turn = None

        # Cancel auto-select task if present
        auto_select_task = getattr(room, '_auto_select_task', None)
        if auto_select_task is not None and not auto_select_task.done():
            auto_select_task.cancel()
            room._auto_select_task = None

        room.state = RoomState.GAME_OVER

        await self.broadcast(
            room.code,
            {"type": "game_ended_insufficient_players", "payload": {}},
        )

    async def broadcast(self, room_code: str, message: dict) -> None:
        """Send a JSON message to all connected players in a room.

        Sends sequentially with error tolerance — if one send fails,
        continues to the next player without blocking indefinitely.

        Args:
            room_code: The room code to broadcast to.
            message: The message dict to serialize and send.
        """
        if _TRACE_ENABLED:
            logger.info("[trace] BE_BROADCAST room=%s type=%s", room_code, message.get("type"))

        room = self.rooms.get(room_code)
        if room is None:
            return

        # Step 1: Send to all local connected players.
        # Serialize once and reuse for every recipient and (if needed) the Redis
        # relay. In the same pass, detect whether any player is remote — a remote
        # player is added by the owner's join_room RPC with websocket=None, so a
        # None websocket is our race-free signal that a cross-worker relay is
        # actually needed. All-local rooms (the common gateway-routed case) skip
        # the redundant publish + self-loopback entirely.
        data = json_dumps(message)
        local_recipients = 0
        has_remote_players = False

        # Fast path (gRPC/gateway mode): when local players are gRPC-backed
        # (VirtualTransport), the gateway owns connection fan-out. Instead of
        # emitting one targeted BroadcastMessage per player (P protobufs + P queue
        # puts + P gRPC frames for a P-player room), emit ONE room-wide message
        # (empty target list) per distinct stream queue. The gateway's
        # FanOutDispatcher then expands it to every session in the room on
        # already-serialized bytes.
        #
        # In the production gateway all players of a room share a single
        # RoomStream (one send_queue). An empty-target message tells the gateway
        # to expand it to every session in the room (GetByRoom). We can therefore
        # use this O(1) path ONLY when every connected gRPC player shares ONE
        # queue. If players span multiple streams (reconnect races, or the
        # multi-stream integration harness), emitting an empty-target message on
        # each queue would make the gateway double-deliver to every client — so
        # in that case we fall back to per-player targeted sends, which are
        # unambiguous.
        seen_queues: set[int] = set()
        single_queue_transport: VirtualTransport | None = None
        has_real_websocket = False
        for player in room.players:
            ws = player.websocket
            if ws is None:
                # websocket is None → player lives on another worker (proxy/remote).
                has_remote_players = True
                continue
            if not player.is_connected:
                continue
            local_recipients += 1
            if isinstance(ws, VirtualTransport):
                qid = id(ws._send_queue)
                if qid not in seen_queues:
                    seen_queues.add(qid)
                    single_queue_transport = ws
            else:
                has_real_websocket = True

        # Classify the message ONCE: strokes/draw events are loss-tolerant and
        # may be dropped at the gateway under backpressure; everything else
        # (turn_started, turn_ended, game_over, chat, player_list, ...) is
        # must-deliver. This tag is what lets the gateway drop strokes but never
        # drop game_over — the fix for games failing to complete under a stroke
        # flood (control messages were being dropped indiscriminately).
        lossy = message.get("type") in LOSSY_BROADCAST_TYPES

        if len(seen_queues) == 1 and not has_real_websocket:
            # gRPC path, single shared stream (production invariant): ONE
            # room-wide fan-out message. Gateway expands to all room sessions.
            try:
                await single_queue_transport.send_room(data, room_code=room_code, lossy=lossy)
            except Exception:
                pass
        else:
            # FastAPI path (real WebSockets), mixed transports, or gRPC players
            # spanning multiple streams: write to each recipient individually.
            # For real WebSockets there is no multiplexer to expand a room-wide
            # message; for multi-stream gRPC, per-player targeted sends avoid the
            # double-delivery an empty-target message would cause. We still tag
            # strokes lossy on this path (VirtualTransport only) so the gateway
            # can protect must-deliver events even when a room spans streams.
            for player in room.players:
                ws = player.websocket
                if ws is not None and player.is_connected:
                    try:
                        # No per-send timeout: the gateway/uvicorn send is a
                        # non-blocking buffer write, and a 5s per-message timer
                        # only added task/timer churn on the hot path.
                        # Backpressure for genuinely slow clients belongs in a
                        # bounded per-conn queue, not a per-message timeout.
                        if isinstance(ws, VirtualTransport):
                            await ws.send_text(data, lossy=lossy)
                        else:
                            await ws.send_text(data)
                    except Exception:
                        # Send failed — skip this player, don't block others.
                        pass

        if message.get("type") in {"stroke", "highlighter", "fill", "clear_canvas", "turn_started"}:
            for sws in list(getattr(room, "_stylus_websockets", ())):
                try:
                    await sws.send_text(data)
                except Exception:
                    pass

        if _TRACE_ENABLED:
            logger.info(
                "[trace] BE_BROADCAST_LOCAL room=%s type=%s recipients=%d",
                room_code, message.get("type"), local_recipients,
            )

        # Step 2: Publish to Redis for cross-worker relay only when a remote
        # player is actually present. This eliminates the redundant second
        # json.dumps + PUBLISH + self-loopback json.loads/discard on every
        # broadcast for all-local rooms (no-op if Redis not configured).
        if has_remote_players and redis_pubsub.is_redis_enabled():
            try:
                await redis_pubsub.publish_to_room(room_code, message)
            except Exception as e:
                logger.error("Failed to publish to Redis for room %s: %s", room_code, e)

    async def broadcast_binary(self, room_code: str, sender_id: str, data: bytes, include_sender: bool = False) -> None:
        """Broadcast a binary drawing frame from the current drawer to other local players."""
        room = self.rooms.get(room_code)
        if (
            room is None
            or room.state != RoomState.PLAYING
            or not room.turn
            or room.turn.drawer_id != sender_id
        ):
            return

        for player in room.players:
            if not include_sender and player.id == sender_id:
                continue
            ws = player.websocket
            if ws is not None and player.is_connected and not isinstance(ws, VirtualTransport):
                try:
                    await ws.send_bytes(data)
                except Exception:
                    pass

        if not include_sender:
            for sws in list(getattr(room, "_stylus_websockets", ())):
                try:
                    await sws.send_bytes(data)
                except Exception:
                    pass

    async def relay_webrtc_signal(self, sender_id: str, target_player_id: str, signal: Any) -> None:
        """Relay a WebRTC signaling message (offer/answer/ICE) to a peer in the same room."""
        room = self._find_room_by_player(sender_id)
        if room is None or not target_player_id or target_player_id == sender_id:
            return
        target = room.get_player(target_player_id)
        if target is None or not target.is_connected or target.websocket is None:
            return
        msg = json_dumps({
            "type": "webrtc_signal",
            "payload": {
                "from_player_id": sender_id,
                "signal": signal,
            },
        })
        try:
            await target.websocket.send_text(msg)
        except Exception:
            pass

    async def update_voice_state(self, player_id: str, joined: bool, muted: bool) -> None:
        """Update and broadcast a player's WebRTC voice chat participation/mute state."""
        room = self._find_room_by_player(player_id)
        if room is None:
            return
        voice_peers: dict[str, dict[str, bool]] = getattr(room, "_voice_peers", None)
        if voice_peers is None:
            voice_peers = {}
            room._voice_peers = voice_peers
        if joined:
            voice_peers[player_id] = {"muted": bool(muted)}
        else:
            voice_peers.pop(player_id, None)
        await self.broadcast(room.code, {
            "type": "voice_state",
            "payload": {
                "player_id": player_id,
                "joined": bool(joined),
                "muted": bool(muted),
                "voice_peers": dict(voice_peers),
            },
        })

    async def handle_redis_message(self, channel: str, data: dict) -> None:
        """Handle a message received from Redis pub/sub (from another worker).

        Handles two types of messages:
        1. Room broadcasts: forwards to local clients connected to the room.
        2. RPC requests: processes cross-worker join requests.

        Args:
            channel: The Redis channel (format: "room:<room_code>" or "worker:<worker_id>")
            data: The message payload containing 'source_worker' and either 'message' or 'rpc'.
        """
        # Handle RPC requests (worker-to-worker)
        if "rpc" in data:
            await self._handle_rpc(data)
            return

        # Handle room broadcasts — extract room code from channel name
        room_code = channel.replace("room:", "", 1)

        message = data.get("message")
        if message is None:
            return

        # Find the room locally and forward to connected players
        room = self.rooms.get(room_code)
        if room is None:
            return

        json_data = json_dumps(message)
        for player in room.players:
            if player.is_connected and player.websocket is not None:
                try:
                    await asyncio.wait_for(player.websocket.send_text(json_data), timeout=5.0)
                except (asyncio.TimeoutError, Exception):
                    pass

    async def _handle_rpc(self, data: dict) -> None:
        """Handle an RPC request from another worker.

        Currently supports:
        - join_room: Add a player to a room owned by this worker.
        - forward_message: Process a forwarded player message on the owning worker.
        - player_disconnected: Handle a remote player's disconnection on the owning worker.
        """
        rpc = data.get("rpc", {})
        rpc_type = rpc.get("type")

        if rpc_type == "join_room":
            request_id = rpc.get("request_id")
            room_code = rpc.get("room_code")
            player_id = rpc.get("player_id")
            player_name = rpc.get("player_name")
            as_spectator = rpc.get("as_spectator", False)

            room = self.rooms.get(room_code)
            room_pwd = getattr(room.config, "password", None) if room else None
            provided_pwd = (rpc.get("password") or "").strip()
            if room is None:
                response = {
                    "type": "error",
                    "payload": {"code": "ROOM_NOT_FOUND", "message": "Room not found on owner"},
                }
            elif room_pwd and not provided_pwd:
                response = {
                    "type": "error",
                    "payload": {"code": "PASSWORD_REQUIRED", "message": "This room is private. Please enter the password."},
                }
            elif room_pwd and provided_pwd != room_pwd:
                response = {
                    "type": "error",
                    "payload": {"code": "INVALID_PASSWORD", "message": "Incorrect room password"},
                }
            elif room.state != RoomState.LOBBY and not as_spectator:
                response = {
                    "type": "error",
                    "payload": {"code": "ROOM_IN_PROGRESS", "message": "Room is not accepting new players"},
                }
            else:
                is_spectator = as_spectator
                active_count = sum(1 for p in room.players if not getattr(p, "is_spectator", False))
                spectator_count = sum(1 for p in room.players if getattr(p, "is_spectator", False))

                if not is_spectator and active_count >= min(room.config.max_players, MAX_PLAYERS_HARD_CAP):
                    response = {
                        "type": "error",
                        "payload": {"code": "ROOM_FULL", "message": "Room is full"},
                    }
                elif is_spectator and spectator_count >= 50:
                    response = {
                        "type": "error",
                        "payload": {"code": "ROOM_FULL", "message": "Spectator capacity reached"},
                    }
                else:
                    # Add the player to the room (no WebSocket — it's on the other worker)
                    avatar = rpc.get("avatar")
                    player = Player(id=player_id, name=player_name, websocket=None, avatar=avatar, is_spectator=is_spectator)
                    player.is_connected = True  # Logically connected (via remote worker)
                    room.add_player(player)
                    self._player_to_room[player_id] = room_code

                    # Update room info in Redis
                    await redis_pubsub.set_room_info(room_code, {
                        "state": room.state.value,
                        "player_count": len(room.players),
                        "config": self._serialize_config(room.config),
                        "host_id": room.host_id,
                    })

                    # Broadcast player_list to local players
                    await self.broadcast(room_code, {
                        "type": "player_list",
                        "payload": {
                            "players": [self._serialize_player(p) for p in room.players]
                        },
                    })

                    resp_payload = {
                        "room_code": room_code,
                        "player_id": player_id,
                        "players": [self._serialize_player(p) for p in room.players],
                        "config": self._serialize_config(room.config),
                        "state": room.state.value,
                        "is_spectator": is_spectator,
                        "current_round": room.current_round,
                        "total_rounds": room.config.num_rounds,
                        "host_id": room.host_id,
                        "drawer_id": room.turn.drawer_id if room.turn else None,
                        "hint": room.turn.hint if room.turn else [],
                    }
                    if room.turn is not None and room.state == RoomState.PLAYING:
                        elapsed = time.time() - room.turn.start_time
                        remaining = max(0, int(room.config.turn_duration - elapsed))
                        resp_payload["duration"] = remaining
                        if getattr(room.turn, "theme", None):
                            resp_payload["theme"] = room.turn.theme

                    response = {
                        "type": "room_joined",
                        "payload": resp_payload,
                    }

            # Send response back via Redis
            if request_id:
                await redis_pubsub.set_rpc_response(request_id, response)

        elif rpc_type == "forward_message":
            await self._handle_forwarded_message(rpc)

        elif rpc_type == "player_disconnected":
            await self._handle_remote_disconnect(rpc)

    async def _handle_forwarded_message(self, rpc: dict) -> None:
        """Handle a message forwarded from a proxy worker.

        The proxy worker sends this RPC when a player connected to it sends
        a game message (guess, stroke, chat, etc.). We process it as if the
        player sent it directly on this worker.

        Args:
            rpc: The RPC payload containing room_code, player_id, and message.
        """
        from backend import game_engine as _game_engine

        room_code = rpc.get("room_code")
        player_id = rpc.get("player_id")
        message = rpc.get("message")

        if not room_code or not player_id or not message:
            return

        room = self.rooms.get(room_code)
        if room is None:
            return

        # Verify the player exists in this room
        player = room.get_player(player_id)
        if player is None:
            return

        msg_type = message.get("type")
        payload = message.get("payload", {})

        try:
            if msg_type == "guess":
                text = payload.get("text", "")
                await _game_engine.handle_guess(room, player_id, text, self)

            elif msg_type == "chat":
                text = payload.get("text", "")
                if room.state == RoomState.LOBBY:
                    if player:
                        await self.broadcast(room.code, {
                            "type": "chat_message",
                            "payload": {
                                "player_name": player.name,
                                "text": text,
                                "is_system": False,
                            },
                        })
                else:
                    await _game_engine.handle_chat(room, player_id, text, self)

            elif msg_type == "stroke":
                await self.broadcast(room.code, {
                    "type": "stroke",
                    "payload": payload,
                })

            elif msg_type == "fill":
                await self.broadcast(room.code, {
                    "type": "fill",
                    "payload": payload,
                })

            elif msg_type == "clear_canvas":
                await self.broadcast(room.code, {
                    "type": "clear_canvas",
                    "payload": {},
                })

            elif msg_type == "toggle_ready":
                await self.toggle_ready(player_id)

            elif msg_type == "update_profile":
                name = payload.get("name") if isinstance(payload, dict) else None
                avatar = payload.get("avatar") if isinstance(payload, dict) else None
                await self.update_profile(player_id, name=name, avatar=avatar)

            elif msg_type == "start_game":
                result = await self.start_game(player_id)
                if result.get("type") != "error":
                    # Game started successfully — start the first turn
                    await _game_engine.start_turn(room, self)

            elif msg_type == "select_word":
                word = payload.get("word", "")
                await _game_engine.handle_word_selection(room, player_id, word, self)

            elif msg_type == "reaction":
                emoji = payload.get("emoji", "")
                await self.broadcast(room.code, {
                    "type": "reaction",
                    "payload": {
                        "player_name": player.name if player else "Unknown",
                        "emoji": emoji,
                    },
                })

            elif msg_type == "typing":
                is_typing = bool(payload.get("is_typing", False))
                await self.broadcast(room.code, {
                    "type": "typing",
                    "payload": {
                        "player_id": player_id,
                        "player_name": player.name if player else "Unknown",
                        "is_typing": is_typing,
                    },
                })

            elif msg_type == "leave_room":
                await self.remove_player(player_id)

            elif msg_type == "kick_player":
                target_id = payload.get("target_player_id", "")
                await self.kick_player(player_id, target_id)

            elif msg_type == "update_settings":
                settings = payload if isinstance(payload, dict) else {}
                await self.update_settings(player_id, settings)

            elif msg_type == "rematch":
                await self.handle_rematch(player_id)

            elif msg_type == "end_game_now":
                if room.host_id == player_id:
                    task = getattr(room, '_insufficient_players_task', None)
                    if task and not task.done():
                        task.cancel()
                        room._insufficient_players_task = None
                    await self._end_game_insufficient_players_immediate(room)

            elif msg_type == "respond_join_request":
                request_id = payload.get("request_id", "") if isinstance(payload, dict) else ""
                action = payload.get("action", "") if isinstance(payload, dict) else ""
                await self.respond_join_request(player_id, request_id, action)

            elif msg_type == "request_become_player":
                await self.request_become_player(player_id)

            elif msg_type == "respond_spectator_role_request":
                request_id = payload.get("request_id", "") if isinstance(payload, dict) else ""
                action = payload.get("action", "") if isinstance(payload, dict) else ""
                await self.respond_spectator_role_request(player_id, request_id, action)

            elif msg_type == "cancel_spectator_role_request":
                request_id = payload.get("request_id") if isinstance(payload, dict) else None
                await self.cancel_spectator_role_request(player_id, request_id)

        except Exception as exc:
            logger.exception(
                "Error handling forwarded message type '%s' for player %s in room %s: %s",
                msg_type, player_id, room_code, exc
            )

    async def _handle_remote_disconnect(self, rpc: dict) -> None:
        """Handle a remote player's disconnection reported by a proxy worker.

        When a player disconnects from the proxy worker, that worker sends
        this RPC to the owning worker so the player can be properly marked
        as disconnected and the grace window/cleanup can begin.

        Args:
            rpc: The RPC payload containing room_code and player_id.
        """
        from backend import game_engine as _game_engine

        room_code = rpc.get("room_code")
        player_id = rpc.get("player_id")

        if not room_code or not player_id:
            return

        room = self.rooms.get(room_code)
        if room is None:
            return

        player = room.get_player(player_id)
        if player is None:
            return

        # Delegate to existing disconnect handling logic
        await self.handle_disconnect(player_id, _game_engine)

    def _find_room_by_player(self, player_id: str) -> Room | None:
        """O(1) lookup of room containing a player via index, with linear fallback."""
        room_code = self._player_to_room.get(player_id)
        if room_code is not None:
            return self.rooms.get(room_code)
        # Fallback: linear scan (for rooms created outside normal flow, e.g., tests)
        for room in self.rooms.values():
            if room.get_player(player_id) is not None:
                self._player_to_room[player_id] = room.code  # cache for next time
                return room
            # Also check the list directly in case players_by_id wasn't populated
            for player in room.players:
                if player.id == player_id:
                    room.players_by_id[player_id] = player  # fix the index
                    self._player_to_room[player_id] = room.code
                    return room
        return None

    def get_room(self, room_code: str) -> Room | None:
        """Get a room by its code."""
        return self.rooms.get(room_code)

    def get_player(self, player_id: str) -> Player | None:
        """O(1) player lookup across all rooms."""
        room = self._find_room_by_player(player_id)
        if room is None:
            return None
        return room.get_player(player_id)

    async def update_settings(self, player_id: str, settings_dict: dict) -> dict:
        """Update game settings for the room. Only the host can update settings.

        Args:
            player_id: The ID of the player requesting the update.
            settings_dict: A dict with optional keys: num_rounds, turn_duration, max_players.

        Returns:
            A dict payload for the `settings_updated` message, or an error payload.
        """
        # Find the room containing this player
        room = self._find_room_by_player(player_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        # Check that the player is the host
        if room.host_id != player_id:
            return {
                "type": "error",
                "payload": {"code": "PERMISSION_DENIED", "message": "Only the host can update settings"},
            }

        # Check that the room is in LOBBY state
        if room.state != RoomState.LOBBY:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Settings can only be changed in the lobby"},
            }

        # Validate settings ranges
        if "num_rounds" in settings_dict:
            num_rounds = settings_dict["num_rounds"]
            if not isinstance(num_rounds, int) or num_rounds < 2 or num_rounds > 10:
                return {
                    "type": "error",
                    "payload": {"code": "INVALID_SETTINGS", "message": "num_rounds must be between 2 and 10"},
                }

        if "turn_duration" in settings_dict:
            turn_duration = settings_dict["turn_duration"]
            if not isinstance(turn_duration, int) or turn_duration < 30 or turn_duration > 180:
                return {
                    "type": "error",
                    "payload": {"code": "INVALID_SETTINGS", "message": "turn_duration must be between 30 and 180"},
                }

        if "max_players" in settings_dict:
            max_players = settings_dict["max_players"]
            if not isinstance(max_players, int) or max_players < 2 or max_players > 12:
                return {
                    "type": "error",
                    "payload": {"code": "INVALID_SETTINGS", "message": "max_players must be between 2 and 12"},
                }

        # Apply valid settings
        if "num_rounds" in settings_dict:
            room.config.num_rounds = settings_dict["num_rounds"]
        if "turn_duration" in settings_dict:
            room.config.turn_duration = settings_dict["turn_duration"]
        if "max_players" in settings_dict:
            room.config.max_players = settings_dict["max_players"]
        if "custom_words" in settings_dict:
            raw_words = settings_dict["custom_words"]
            sanitized_words: list[str] = []
            if isinstance(raw_words, str):
                raw_list = [w.strip() for w in re.split(r"[\n,]+", raw_words)]
            elif isinstance(raw_words, list):
                raw_list = [str(w).strip() for w in raw_words if isinstance(w, (str, int))]
            else:
                raw_list = []

            seen = set()
            for w in raw_list:
                w = w[:40].strip()
                if w and w.lower() not in seen:
                    seen.add(w.lower())
                    sanitized_words.append(w)
            room.config.custom_words = sanitized_words[:500]
        if "password" in settings_dict:
            raw_pwd = settings_dict["password"]
            if raw_pwd is None or (isinstance(raw_pwd, str) and not raw_pwd.strip()):
                room.config.password = None
            elif isinstance(raw_pwd, str):
                room.config.password = raw_pwd.strip()[:64]

        # Broadcast settings_updated to all players in the room
        await self.broadcast(
            room.code,
            {
                "type": "settings_updated",
                "payload": {"config": self._serialize_config(room.config)},
            },
        )

        return {
            "type": "settings_updated",
            "payload": {"config": self._serialize_config(room.config)},
        }

    async def handle_rematch(self, player_id: str) -> dict:
        """Handle a rematch request from the host.

        Resets all game state and transitions the room back to LOBBY.
        Only the host can initiate a rematch, and only from GAME_OVER state.

        Args:
            player_id: The ID of the player requesting the rematch.

        Returns:
            A dict payload for the `rematch_started` message, or an error payload.
        """
        # Find the room containing this player
        room = self._find_room_by_player(player_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        # Check that the player is the host
        if room.host_id != player_id:
            return {
                "type": "error",
                "payload": {"code": "PERMISSION_DENIED", "message": "Only the host can initiate a rematch"},
            }

        # Check that the room is in GAME_OVER state
        if room.state != RoomState.GAME_OVER:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Rematch can only be initiated from game over state"},
            }

        # Reset all player per-game stats to initial state (session stats persist)
        for player in room.players:
            player.score = 0
            player.has_guessed = False
            player.streak = 0
            player.max_streak = 0
            player.correct_guesses_count = 0
            player.fastest_guess_time = None
            player.drawer_points_earned = 0
            player.become_player_requests_count = 0

        # Reset round counter and drawer index
        room.current_round = 0
        room.drawer_index = 0

        # Clear used_words and word_pool
        room.used_words = set()
        room.word_pool = []

        # Clear turn state
        room.turn = None

        # Transition room to LOBBY
        room.state = RoomState.LOBBY

        # Build the rematch_started payload with lobby state
        payload = {
            "players": [self._serialize_player(p) for p in room.players],
            "config": self._serialize_config(room.config),
        }

        # Broadcast rematch_started to all players
        await self.broadcast(
            room.code,
            {"type": "rematch_started", "payload": payload},
        )

        return {
            "type": "rematch_started",
            "payload": payload,
        }

    async def transfer_host(self, host_player_id: str, target_player_id: str) -> dict:
        """Transfer room host role to another player. Only the current host can do this.

        Args:
            host_player_id: The ID of the host player transferring the role.
            target_player_id: The ID of the player receiving the host role.

        Returns:
            A dict payload for success, or an error payload.
        """
        room = self._find_room_by_player(host_player_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        # Check caller is the host
        if room.host_id != host_player_id:
            return {
                "type": "error",
                "payload": {"code": "PERMISSION_DENIED", "message": "Only the host can transfer host role"},
            }

        # Cannot transfer to self
        if target_player_id == host_player_id:
            return {
                "type": "error",
                "payload": {"code": "INVALID_ACTION", "message": "Cannot transfer host to yourself"},
            }

        # Check target is in the room
        target = room.get_player(target_player_id)
        if target is None:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_NOT_FOUND", "message": "Target player not found in room"},
            }

        # Target must be connected
        if not target.is_connected:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_DISCONNECTED", "message": "Cannot transfer host to a disconnected player"},
            }

        # Target cannot be a spectator
        if getattr(target, "is_spectator", False):
            return {
                "type": "error",
                "payload": {"code": "INVALID_TARGET", "message": "Cannot transfer host to a spectator"},
            }

        # Update host
        old_host = room.get_player(host_player_id)
        old_host_name = old_host.name if old_host else "Host"
        room.host_id = target_player_id

        # Update room info in Redis if enabled
        if redis_pubsub.is_redis_enabled():
            await redis_pubsub.set_room_info(room.code, {
                "state": room.state.value,
                "player_count": len(room.players),
                "config": self._serialize_config(room.config),
                "host_id": room.host_id,
            })

        # Broadcast host_changed event
        await self.broadcast(
            room.code,
            {
                "type": "host_changed",
                "payload": {
                    "new_host_id": target_player_id,
                    "new_host_name": target.name,
                    "old_host_id": host_player_id,
                    "old_host_name": old_host_name,
                },
            },
        )

        # Broadcast updated player list with is_host flags
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p, room=room) for p in room.players]
                },
            },
        )

        # Forward any pending join requests to the new host
        if hasattr(room, "_pending_join_requests"):
            for req in room._pending_join_requests.values():
                if target.websocket:
                    try:
                        f_msg = {
                            "type": "join_request_received",
                            "payload": {
                                "request_id": req.request_id,
                                "player_name": req.name,
                                "avatar": req.avatar,
                                "room_code": room.code,
                            },
                        }
                        if hasattr(target.websocket, "send_text"):
                            await target.websocket.send_text(json_dumps(f_msg))
                        elif hasattr(target.websocket, "send_json"):
                            await target.websocket.send_json(f_msg)
                    except Exception:
                        pass

        # Forward any pending spectator role requests to the new host
        if hasattr(room, "_pending_spectator_role_requests"):
            for s_req in room._pending_spectator_role_requests.values():
                if target.websocket:
                    try:
                        sf_msg = {
                            "type": "spectator_role_request_received",
                            "payload": {
                                "request_id": s_req.request_id,
                                "player_id": s_req.player_id,
                                "player_name": s_req.name,
                                "avatar": s_req.avatar,
                                "room_code": room.code,
                            },
                        }
                        if hasattr(target.websocket, "send_text"):
                            await target.websocket.send_text(json_dumps(sf_msg))
                        elif hasattr(target.websocket, "send_json"):
                            await target.websocket.send_json(sf_msg)
                    except Exception:
                        pass

        return {
            "type": "host_transferred",
            "payload": {
                "new_host_id": target_player_id,
                "new_host_name": target.name,
            },
        }

    async def kick_player(self, host_player_id: str, target_player_id: str) -> dict:
        """Kick a player from the room. Only the host can kick, and only in LOBBY state.

        Args:
            host_player_id: The ID of the host player initiating the kick.
            target_player_id: The ID of the player to kick.

        Returns:
            A dict payload for the success message, or an error payload.
        """
        # Find the room containing the host
        room = self._find_room_by_player(host_player_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        # Validate the requester is the host
        if room.host_id != host_player_id:
            return {
                "type": "error",
                "payload": {"code": "PERMISSION_DENIED", "message": "Only the host can kick players"},
            }

        # Validate room is in LOBBY state
        if room.state != RoomState.LOBBY:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Players can only be kicked in the lobby"},
            }

        # Validate target is in the room
        target = room.get_player(target_player_id)
        if target is None:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_NOT_FOUND", "message": "Target player not found in room"},
            }

        # Cannot kick the host
        if target_player_id == room.host_id:
            return {
                "type": "error",
                "payload": {"code": "PERMISSION_DENIED", "message": "Cannot kick the host"},
            }

        # Send kicked message to the target player's websocket
        if target.websocket is not None and target.is_connected:
            try:
                kicked_msg = json_dumps({
                    "type": "kicked",
                    "payload": {"message": "You were kicked out of the room"},
                })
                if hasattr(target.websocket, "send_text"):
                    await target.websocket.send_text(kicked_msg)
                elif hasattr(target.websocket, "send_json"):
                    await target.websocket.send_json(json.loads(kicked_msg))
            except Exception:
                pass

        # Remove the target player from the room
        room.remove_player(target_player_id)
        self._player_to_room.pop(target_player_id, None)

        # Broadcast updated player list to remaining players
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p) for p in room.players]
                },
            },
        )

        return {
            "type": "player_kicked",
            "payload": {"target_player_id": target_player_id},
        }

    async def start_vote_kick(self, initiator_id: str, target_id: str, game_engine=None) -> dict:
        """Initiate a vote-to-kick against a player. Requires majority vote to kick."""
        room = self._find_room_by_player(initiator_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        # Check if vote already in progress
        if room.code in self._active_vote_kicks:
            return {
                "type": "error",
                "payload": {"code": "VOTE_ALREADY_ACTIVE", "message": "A vote-to-kick is already in progress"},
            }

        # Cannot target self
        if initiator_id == target_id:
            return {
                "type": "error",
                "payload": {"code": "INVALID_TARGET", "message": "Cannot vote to kick yourself"},
            }

        # Check target is in room
        target = room.get_player(target_id)
        if target is None:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_NOT_FOUND", "message": "Target player not found in room"},
            }

        # Target must be connected
        if not target.is_connected:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_DISCONNECTED", "message": "Cannot vote to kick a disconnected player"},
            }

        # Check connected players count (minimum 3 required)
        connected_players = [p for p in room.players if p.is_connected]
        if len(connected_players) < 3:
            return {
                "type": "error",
                "payload": {"code": "NOT_ENOUGH_PLAYERS", "message": "At least 3 connected players are required to initiate a vote-to-kick"},
            }

        # Check cooldown
        cooldowns = self._vote_kick_cooldowns.get(room.code, {})
        if cooldowns.get(target_id, 0) > time.time():
            return {
                "type": "error",
                "payload": {"code": "COOLDOWN_ACTIVE", "message": "Vote-to-kick cooldown is active for this player"},
            }

        # Eligible voters: connected players excluding target
        eligible_voters = [p for p in connected_players if p.id != target_id]
        required_votes = (len(eligible_voters) // 2) + 1
        votes = {initiator_id}

        initiator = room.get_player(initiator_id)
        initiator_name = initiator.name if initiator else "Player"

        # If somehow required_votes reached immediately
        if len(votes) >= required_votes:
            await self._execute_vote_kick_passed(room, target, game_engine)
            return {
                "type": "vote_kick_started",
                "payload": {"target_id": target_id, "result": "passed"},
            }

        vote_kick = VoteKickState(
            target_id=target_id,
            target_name=target.name,
            initiator_id=initiator_id,
            initiator_name=initiator_name,
            room_code=room.code,
            votes=votes,
        )

        async def _vote_timeout():
            try:
                await asyncio.sleep(30)
                await self._handle_vote_kick_timeout(room.code, target_id)
            except asyncio.CancelledError:
                pass

        vote_kick.timeout_task = asyncio.create_task(_vote_timeout())
        self._active_vote_kicks[room.code] = vote_kick

        await self.broadcast(room.code, {
            "type": "vote_kick_started",
            "payload": {
                "target_id": target_id,
                "target_name": target.name,
                "initiator_id": initiator_id,
                "initiator_name": initiator_name,
                "current_votes": len(votes),
                "required_votes": required_votes,
                "timeout_seconds": 30,
            },
        })

        await self.broadcast(room.code, {
            "type": "chat_message",
            "payload": {
                "player_name": "System",
                "text": f"🗳️ {initiator_name} started a vote to kick {target.name} ({len(votes)}/{required_votes} votes needed).",
                "is_system": True,
            },
        })

        return {
            "type": "vote_kick_started",
            "payload": {
                "target_id": target_id,
                "current_votes": len(votes),
                "required_votes": required_votes,
            },
        }

    async def cast_vote_kick(self, voter_id: str, vote: bool, game_engine=None) -> dict:
        """Cast a vote (yes/no) on the active vote-to-kick in the player's room."""
        room = self._find_room_by_player(voter_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        vote_kick = self._active_vote_kicks.get(room.code)
        if vote_kick is None:
            return {
                "type": "error",
                "payload": {"code": "NO_ACTIVE_VOTE", "message": "No active vote-to-kick in progress"},
            }

        if voter_id == vote_kick.target_id:
            return {
                "type": "error",
                "payload": {"code": "INVALID_VOTER", "message": "Target player cannot vote on their own kick"},
            }

        voter = room.get_player(voter_id)
        if voter is None or not voter.is_connected:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_NOT_FOUND", "message": "Voter not found or disconnected"},
            }

        connected_voters = [p for p in room.players if p.is_connected and p.id != vote_kick.target_id]
        required_votes = (len(connected_voters) // 2) + 1

        if vote:
            vote_kick.votes.add(voter_id)
        else:
            vote_kick.votes.discard(voter_id)

        if len(vote_kick.votes) >= required_votes:
            if vote_kick.timeout_task and not vote_kick.timeout_task.done():
                vote_kick.timeout_task.cancel()
            self._active_vote_kicks.pop(room.code, None)
            target = room.get_player(vote_kick.target_id)
            if target:
                await self._execute_vote_kick_passed(room, target, game_engine)
            return {"type": "vote_kick_updated", "payload": {"result": "passed"}}
        else:
            await self.broadcast(room.code, {
                "type": "vote_kick_updated",
                "payload": {
                    "target_id": vote_kick.target_id,
                    "current_votes": len(vote_kick.votes),
                    "required_votes": required_votes,
                },
            })
            return {
                "type": "vote_kick_updated",
                "payload": {
                    "current_votes": len(vote_kick.votes),
                    "required_votes": required_votes,
                },
            }

    async def _execute_vote_kick_passed(self, room: Room, target: Player, game_engine=None) -> None:
        target_id = target.id
        target_name = target.name
        was_host = (room.host_id == target_id)
        was_drawer = (room.turn is not None and room.turn.drawer_id == target_id)

        if target.websocket is not None and target.is_connected:
            try:
                kicked_msg = json_dumps({
                    "type": "kicked",
                    "payload": {"message": "You were kicked by majority vote"},
                })
                if hasattr(target.websocket, "send_text"):
                    await target.websocket.send_text(kicked_msg)
                elif hasattr(target.websocket, "send_json"):
                    await target.websocket.send_json(json.loads(kicked_msg))
            except Exception:
                pass

        room.remove_player(target_id)
        self._player_to_room.pop(target_id, None)

        if was_host:
            eligible = [p for p in room.players if p.is_connected and not getattr(p, "is_spectator", False)]
            if not eligible:
                eligible = [p for p in room.players if p.is_connected]
            if eligible:
                new_host = eligible[0]
                room.host_id = new_host.id
                await self.broadcast(
                    room.code,
                    {
                        "type": "host_changed",
                        "payload": {
                            "new_host_id": new_host.id,
                            "new_host_name": new_host.name,
                        },
                    },
                )

        await self.broadcast(room.code, {
            "type": "vote_kick_ended",
            "payload": {
                "target_id": target_id,
                "target_name": target_name,
                "result": "passed",
                "message": f"{target_name} was kicked by majority vote.",
            },
        })

        await self.broadcast(room.code, {
            "type": "chat_message",
            "payload": {
                "player_name": "System",
                "text": f"🗳️ {target_name} was kicked by majority vote.",
                "is_system": True,
            },
        })

        await self.broadcast(room.code, {
            "type": "player_list",
            "payload": {
                "players": [self._serialize_player(p, room=room) for p in room.players]
            },
        })

        if was_drawer and game_engine is not None:
            from backend.models import TurnEndReason
            await game_engine.end_turn(room, TurnEndReason.DRAWER_DISCONNECTED, self)

        if room.state in (RoomState.PLAYING, RoomState.WORD_SELECTION):
            connected_count = sum(1 for p in room.players if p.is_connected and not getattr(p, "is_spectator", False))
            if connected_count < 2:
                await self._end_game_insufficient_players(room)
            elif not was_drawer and room.turn is not None and room.state == RoomState.PLAYING:
                all_guessed = all(
                    p.has_guessed
                    for p in room.players
                    if p.id != room.turn.drawer_id and p.is_connected and not getattr(p, "is_spectator", False)
                )
                if all_guessed and game_engine is not None:
                    from backend.models import TurnEndReason
                    await game_engine.end_turn(room, TurnEndReason.ALL_GUESSED, self)

    async def _handle_vote_kick_timeout(self, room_code: str, target_id: str) -> None:
        vote_kick = self._active_vote_kicks.get(room_code)
        if vote_kick is not None and vote_kick.target_id == target_id:
            self._active_vote_kicks.pop(room_code, None)
            if room_code not in self._vote_kick_cooldowns:
                self._vote_kick_cooldowns[room_code] = {}
            self._vote_kick_cooldowns[room_code][target_id] = time.time() + 30

            await self.broadcast(room_code, {
                "type": "vote_kick_ended",
                "payload": {
                    "target_id": target_id,
                    "target_name": vote_kick.target_name,
                    "result": "failed",
                    "message": f"Vote to kick {vote_kick.target_name} failed (timed out).",
                },
            })
            await self.broadcast(room_code, {
                "type": "chat_message",
                "payload": {
                    "player_name": "System",
                    "text": f"🗳️ Vote to kick {vote_kick.target_name} failed (not enough votes).",
                    "is_system": True,
                },
            })

    async def leave_room(self, player_id: str) -> dict:
        """Allow a player to voluntarily leave the room in LOBBY state.

        Args:
            player_id: The ID of the player leaving.

        Returns:
            A dict payload for the `left_room` message, or an error payload.
        """
        # Find the room containing this player
        room = self._find_room_by_player(player_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        # Validate room is in LOBBY state
        if room.state != RoomState.LOBBY:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Can only leave during lobby phase"},
            }

        # Check if this player is the host
        was_host = room.host_id == player_id

        # Remove the player from the room
        room.remove_player(player_id)
        self._player_to_room.pop(player_id, None)

        # If no players remain, delete the room
        if not room.players:
            await self._delete_room(room.code)
            return {
                "type": "left_room",
                "payload": {},
            }

        # If player was host, reassign host to next player
        if was_host:
            room.host_id = room.players[0].id

        # Broadcast updated player list to remaining players
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p) for p in room.players]
                },
            },
        )

        return {
            "type": "left_room",
            "payload": {},
        }

    async def toggle_ready(self, player_id: str) -> dict:
        """Toggle a player's ready status in the lobby.

        Args:
            player_id: The ID of the player toggling their ready status.

        Returns:
            A dict payload for success, or an error payload.
        """
        room = self._find_room_by_player(player_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        # Only allow in lobby state
        if room.state != RoomState.LOBBY:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Ready toggle only available in lobby"},
            }

        player = room.get_player(player_id)
        if player is None:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_NOT_FOUND", "message": "Player not found"},
            }

        # Toggle the is_ready field
        player.is_ready = not player.is_ready

        # Broadcast updated player list
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p) for p in room.players]
                },
            },
        )

        return {
            "type": "ready_toggled",
            "payload": {"is_ready": player.is_ready},
        }

    async def update_profile(
        self, player_id: str, name: Optional[str] = None, avatar: Optional[str] = None
    ) -> dict:
        """Update a player's name and/or avatar while in the lobby.

        Args:
            player_id: The ID of the player updating their profile.
            name: New display name (optional, 1-20 characters).
            avatar: New avatar identifier (optional).

        Returns:
            A dict payload for success, or an error payload.
        """
        room = self._find_room_by_player(player_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        # Only allow updating profile in lobby state
        if room.state != RoomState.LOBBY:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Profile changes only allowed in lobby"},
            }

        player = room.get_player(player_id)
        if player is None:
            return {
                "type": "error",
                "payload": {"code": "PLAYER_NOT_FOUND", "message": "Player not found"},
            }

        if name is not None:
            clean_name = name.strip()
            if not (1 <= len(clean_name) <= 20):
                return {
                    "type": "error",
                    "payload": {"code": "INVALID_NAME", "message": "Name must be between 1 and 20 characters"},
                }
            # Check for duplicate names in the room (case-insensitive) excluding self
            for other in room.players:
                if other.id != player_id and other.name.lower() == clean_name.lower():
                    return {
                        "type": "error",
                        "payload": {"code": "DUPLICATE_NAME", "message": "Name already taken in this room"},
                    }
            player.name = clean_name

        if avatar is not None:
            player.avatar = avatar

        # Broadcast updated player list
        await self.broadcast(
            room.code,
            {
                "type": "player_list",
                "payload": {
                    "players": [self._serialize_player(p) for p in room.players]
                },
            },
        )

        return {
            "type": "profile_updated",
            "payload": {
                "player_id": player.id,
                "name": player.name,
                "avatar": player.avatar,
            },
        }

    async def start_game(self, player_id: str) -> dict:
        """Start the game. Only the host can start the game.

        Args:
            player_id: The ID of the player requesting to start the game.

        Returns:
            A dict payload for the `game_started` message, or an error payload.
        """
        # Find the room containing this player
        room = self._find_room_by_player(player_id)
        if room is None:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Player is not in a room"},
            }

        # Check that the player is the host
        if room.host_id != player_id:
            return {
                "type": "error",
                "payload": {"code": "PERMISSION_DENIED", "message": "Only the host can start the game"},
            }

        # Check that the room is in LOBBY state
        if room.state != RoomState.LOBBY:
            return {
                "type": "error",
                "payload": {"code": "GAME_NOT_ACTIVE", "message": "Game can only be started from the lobby"},
            }

        # Check that there are at least 2 active players
        active_players = [p for p in room.players if not getattr(p, "is_spectator", False)]
        if len(active_players) < 2:
            return {
                "type": "error",
                "payload": {"code": "INSUFFICIENT_PLAYERS", "message": "At least 2 active players are required to start the game"},
            }

        # Reset all is_ready flags and spectator request counts when game starts
        for player in room.players:
            player.is_ready = False
            player.become_player_requests_count = 0

        # Transition room state to WORD_SELECTION
        room.state = RoomState.WORD_SELECTION
        room.current_round = 1

        # Set initial drawer_index to first connected active player
        for idx, p in enumerate(room.players):
            if p.is_connected and not getattr(p, "is_spectator", False):
                room.drawer_index = idx
                break

        # Build game_started payload
        payload = {
            "drawer_id": room.players[room.drawer_index].id,
            "round": room.current_round,
            "total_rounds": room.config.num_rounds,
        }

        # Broadcast game_started to all players
        await self.broadcast(
            room.code,
            {"type": "game_started", "payload": payload},
        )

        return {
            "type": "game_started",
            "payload": payload,
        }
