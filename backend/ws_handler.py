"""WebSocket Handler — Connection lifecycle and message dispatch.

Manages the raw WebSocket connection for each client. On connect, starts
a heartbeat task and awaits an `identify` message (player name + action).
On disconnect, stops the heartbeat and delegates to RoomManager for cleanup.

All message handlers are wrapped in try/except to prevent unhandled exceptions
from crashing the connection or mutating room state.

Cross-worker proxy support:
When a player joins a room owned by another worker, the local room is marked
as a proxy (room.is_proxy = True). All subsequent game messages from that
player are forwarded to the owning worker via Redis RPC rather than processed
locally. Broadcasts from the owner reach this worker via Redis pub/sub and
are forwarded to the player's WebSocket by the existing handle_redis_message.
"""

import logging
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect

from backend.fast_json import JSONDecodeError, json_loads

from backend import game_engine
from backend import redis_pubsub
from backend.heartbeat import start_heartbeat, stop_heartbeat
from backend.models import RoomState
from backend.room_manager import RoomManager

logger = logging.getLogger(__name__)

# Singleton RoomManager instance shared across all connections
room_manager = RoomManager()


async def websocket_handler(websocket: WebSocket) -> None:
    """Main WebSocket handler for a single client connection.

    Accepts the connection, starts heartbeat monitoring, awaits the
    identify message, then enters the message dispatch loop.

    For proxy connections (player's room owned by another worker), all game
    messages are forwarded to the owning worker via Redis RPC.

    Args:
        websocket: The FastAPI WebSocket connection.
    """
    await websocket.accept()

    player_id: str | None = None
    room_code: str | None = None
    stylus_room_code: str | None = None
    stylus_drawer_id: str | None = None
    heartbeat_task = start_heartbeat(websocket)

    try:
        # Main message loop (supports both JSON text frames and binary drawing frames)
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break

            raw_bytes = message.get("bytes")
            if raw_bytes is not None:
                if len(raw_bytes) > 65536:
                    await _send_error(websocket, "MESSAGE_TOO_LARGE", "Message exceeds 64KB limit")
                    continue
                if stylus_room_code is not None and stylus_drawer_id is not None:
                    await room_manager.broadcast_binary(
                        stylus_room_code, stylus_drawer_id, raw_bytes, include_sender=True
                    )
                    continue
                if player_id is None:
                    p_info = room_manager._ws_to_player.get(websocket)
                    if p_info:
                        player_id = p_info["player_id"]
                        room_code = p_info["room_code"]
                if player_id is not None and room_code is not None:
                    await room_manager.broadcast_binary(room_code, player_id, raw_bytes)
                continue

            raw = message.get("text")
            if raw is None:
                continue

            try:
                # Guard against oversized messages (prevents JSON parsing DoS)
                if len(raw) > 65536:
                    await _send_error(websocket, "MESSAGE_TOO_LARGE", "Message exceeds 64KB limit")
                    continue
                msg = json_loads(raw)
            except JSONDecodeError:
                await _send_error(websocket, "INVALID_MESSAGE", "Invalid JSON")
                continue

            msg_type = msg.get("type")
            payload = msg.get("payload", {})

            try:
                # Dispatch based on message type
                if msg_type == "create_room":
                    name = payload.get("name", "")
                    avatar = payload.get("avatar")
                    password = payload.get("password")
                    max_players = payload.get("max_players")
                    result = await room_manager.create_room(
                        name, websocket, avatar=avatar, password=password, max_players=max_players
                    )
                    if result.get("type") == "room_created":
                        player_id = result["payload"]["player_id"]
                        room_code = result["payload"]["room_code"]
                    await websocket.send_json(result)

                elif msg_type == "join_room":
                    name = payload.get("name", "")
                    rc = payload.get("room_code", "")
                    avatar = payload.get("avatar")
                    as_spectator = payload.get("as_spectator", False)
                    password = payload.get("password")
                    result = await room_manager.join_room(name, rc, websocket, avatar=avatar, as_spectator=as_spectator, password=password)
                    if result.get("type") == "room_joined":
                        player_id = result["payload"]["player_id"]
                        room_code = result["payload"]["room_code"]
                    await websocket.send_json(result)

                elif msg_type == "reconnect":
                    name = payload.get("name", "")
                    rc = payload.get("room_code", "")
                    avatar = payload.get("avatar")
                    result = await room_manager.handle_reconnect(name, rc, websocket, avatar=avatar)
                    if result.get("type") == "reconnected":
                        player_id = result["payload"]["player_id"]
                        room_code = result["payload"]["room_code"]
                    await websocket.send_json(result)

                elif msg_type == "cancel_join_request":
                    request_id = payload.get("request_id") if isinstance(payload, dict) else None
                    await room_manager.cancel_pending_join_request(request_id or websocket)

                elif msg_type == "pong":
                    # Application-level pong for heartbeat — always handle locally
                    pass

                elif msg_type == "stylus_connect":
                    rc = str(payload.get("room_code", "")).strip().upper() if isinstance(payload, dict) else ""
                    drawer_id = str(payload.get("drawer_id", "")).strip() if isinstance(payload, dict) else ""
                    target_room = room_manager.rooms.get(rc)
                    target_player = target_room.get_player(drawer_id) if target_room else None
                    if target_room is None or target_player is None:
                        await _send_error(websocket, "ROOM_NOT_FOUND", "Room or player not found for stylus")
                    else:
                        stylus_room_code = rc
                        stylus_drawer_id = drawer_id
                        stylus_sockets = getattr(target_room, "_stylus_websockets", None)
                        if stylus_sockets is None:
                            stylus_sockets = set()
                            target_room._stylus_websockets = stylus_sockets
                        stylus_sockets.add(websocket)
                        await websocket.send_json({"type": "stylus_connected", "payload": {"room_code": rc}})
                        if target_player.is_connected and target_player.websocket is not None:
                            try:
                                await target_player.websocket.send_json({"type": "stylus_status", "payload": {"connected": True}})
                            except Exception:
                                pass

                elif msg_type in ("stylus_stroke", "stylus_clear") and stylus_room_code and stylus_drawer_id:
                    target_room = room_manager.rooms.get(stylus_room_code)
                    if (
                        target_room is not None
                        and target_room.state == RoomState.PLAYING
                        and target_room.turn
                        and target_room.turn.drawer_id == stylus_drawer_id
                    ):
                        if msg_type == "stylus_clear":
                            await room_manager.broadcast(stylus_room_code, {"type": "clear_canvas", "payload": {}})
                        elif isinstance(payload, dict):
                            await room_manager.broadcast(stylus_room_code, {"type": "stroke", "payload": payload})

                else:
                    # Check if this websocket was approved via midgame join request
                    if player_id is None:
                        p_info = room_manager._ws_to_player.get(websocket)
                        if p_info:
                            player_id = p_info["player_id"]
                            room_code = p_info["room_code"]

                    # All other messages require an identified player
                    if player_id is None:
                        # Check if it's a known message type that needs auth
                        known_types = {
                            "update_settings", "start_game", "select_word",
                            "guess", "chat", "stroke", "fill", "clear_canvas",
                            "kick_player", "leave_room", "reaction", "typing",
                            "toggle_ready", "rematch", "end_game_now", "update_profile",
                            "undo", "shape", "highlighter", "respond_join_request", "cancel_join_request",
                            "request_become_player", "respond_spectator_role_request", "cancel_spectator_role_request",
                            "webrtc_signal", "voice_state", "use_chaos_card", "soundboard",
                        }
                        if msg_type not in known_types:
                            await _send_error(websocket, "UNKNOWN_MESSAGE", f"Unknown message type: {msg_type}")
                        else:
                            await _send_error(websocket, "GAME_NOT_ACTIVE", "Not identified")
                        continue

                    # Check if this is a proxy connection — forward to owning worker
                    if room_code and _is_proxy_connection(room_code):
                        await _forward_to_owner(room_code, player_id, msg)
                        continue

                    # Local handling — room is owned by this worker
                    left = await _handle_local_message(
                        websocket, player_id, msg_type, payload
                    )
                    if left:
                        player_id = None
                        room_code = None

            except Exception as exc:
                # Catch-all for handler exceptions — log and send error without mutating state
                logger.exception("Error handling message type '%s': %s", msg_type, exc)
                await _send_error(websocket, "INTERNAL_ERROR", "An internal error occurred")

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.exception("WebSocket connection error: %s", exc)
    finally:
        # Stop heartbeat task
        stop_heartbeat(heartbeat_task)

        if stylus_room_code:
            stylus_room = room_manager.rooms.get(stylus_room_code)
            if stylus_room is not None:
                stylus_sockets = getattr(stylus_room, "_stylus_websockets", None)
                if stylus_sockets is not None:
                    stylus_sockets.discard(websocket)

        # Check if player was identified via mid-game join
        if player_id is None:
            p_info = room_manager._ws_to_player.get(websocket)
            if p_info:
                player_id = p_info.get("player_id")
                room_code = p_info.get("room_code")
            else:
                await room_manager.cancel_pending_join_request(websocket)
        room_manager._ws_to_player.pop(websocket, None)

        # Handle disconnect if player was identified
        if player_id is not None:
            try:
                # If proxy connection, notify the owning worker of the disconnect
                if room_code and _is_proxy_connection(room_code):
                    await _notify_owner_disconnect(room_code, player_id)
                    # Also clean up the local proxy room's player entry
                    room = room_manager.rooms.get(room_code)
                    if room:
                        room.remove_player(player_id)
                        room_manager._player_to_room.pop(player_id, None)
                        # If no local players remain in the proxy room, clean it up
                        if not room.players:
                            await redis_pubsub.unsubscribe_room(room_code)
                            room_manager.rooms.pop(room_code, None)
                else:
                    await room_manager.update_voice_state(player_id, joined=False, muted=False)
                    await room_manager.handle_disconnect(player_id, game_engine)
            except Exception as exc:
                logger.exception("Error during disconnect handling: %s", exc)


def _is_proxy_connection(room_code: str) -> bool:
    """Check if a room is a proxy (owned by another worker).

    Args:
        room_code: The room code to check.

    Returns:
        True if the room exists locally and is marked as a proxy.
    """
    room = room_manager.rooms.get(room_code)
    return room is not None and room.is_proxy


async def _forward_to_owner(room_code: str, player_id: str, message: dict) -> None:
    """Forward a player's message to the owning worker via Redis RPC.

    Args:
        room_code: The room code the message is for.
        player_id: The player who sent the message.
        message: The original message dict from the client.
    """
    if redis_pubsub.is_redis_enabled():
        await redis_pubsub.forward_to_room_owner(room_code, player_id, message)


async def _notify_owner_disconnect(room_code: str, player_id: str) -> None:
    """Notify the owning worker that a proxy player has disconnected.

    Args:
        room_code: The room the player was in.
        player_id: The player who disconnected.
    """
    if not redis_pubsub.is_redis_enabled():
        return
    owner_worker = await redis_pubsub.get_room_worker(room_code)
    if owner_worker is None:
        return
    await redis_pubsub.publish_rpc_request(owner_worker, {
        "type": "player_disconnected",
        "room_code": room_code,
        "player_id": player_id,
    })


async def _handle_local_message(
    websocket: WebSocket, player_id: str, msg_type: str, payload: dict
) -> bool:
    """Handle a message for a player whose room is owned by this worker.

    This contains all the original local dispatch logic.

    Args:
        websocket: The player's WebSocket connection.
        player_id: The player's ID.
        msg_type: The message type string.
        payload: The message payload dict.

    Returns:
        True if the player left the room (caller should reset player_id).
    """
    if msg_type == "update_settings":
        settings = payload if isinstance(payload, dict) else {}
        result = await room_manager.update_settings(player_id, settings)
        # settings_updated is already broadcast by room_manager
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "start_game":
        result = await room_manager.start_game(player_id)
        if result.get("type") == "error":
            await websocket.send_json(result)
        else:
            # Game started successfully — start the first turn
            room = room_manager._find_room_by_player(player_id)
            if room is not None:
                await game_engine.start_turn(room, room_manager)

    elif msg_type == "select_word":
        word = payload.get("word", "")
        room = room_manager._find_room_by_player(player_id)
        if room is not None:
            await game_engine.handle_word_selection(room, player_id, word, room_manager)

    elif msg_type == "guess":
        text = payload.get("text", "")
        room = room_manager._find_room_by_player(player_id)
        if room is not None:
            await game_engine.handle_guess(room, player_id, text, room_manager)

    elif msg_type == "chat":
        text = payload.get("text", "")
        room = room_manager._find_room_by_player(player_id)
        if room is not None:
            if room.state == RoomState.LOBBY:
                # In lobby, broadcast chat directly
                player = room.get_player(player_id)
                if player:
                    await room_manager.broadcast(room.code, {
                        "type": "chat_message",
                        "payload": {
                            "player_name": player.name,
                            "text": text,
                            "is_system": False,
                        },
                    })
            else:
                await game_engine.handle_chat(room, player_id, text, room_manager)

    elif msg_type == "stroke":
        room = room_manager._find_room_by_player(player_id)
        if room is not None and room.turn and room.turn.drawer_id == player_id:
            # Broadcast stroke data to all other players in the room
            await room_manager.broadcast(room.code, {
                "type": "stroke",
                "payload": payload,
            })

    elif msg_type == "highlighter":
        room = room_manager._find_room_by_player(player_id)
        if room is not None and room.turn and room.turn.drawer_id == player_id:
            await room_manager.broadcast(room.code, {
                "type": "highlighter",
                "payload": payload,
            })

    elif msg_type == "shape":
        room = room_manager._find_room_by_player(player_id)
        if room is not None and room.turn and room.turn.drawer_id == player_id:
            await room_manager.broadcast(room.code, {
                "type": "shape",
                "payload": payload,
            })

    elif msg_type == "fill":
        room = room_manager._find_room_by_player(player_id)
        if room is not None and room.turn and room.turn.drawer_id == player_id:
            # Broadcast fill data to all other players in the room
            await room_manager.broadcast(room.code, {
                "type": "fill",
                "payload": payload,
            })

    elif msg_type == "clear_canvas":
        room = room_manager._find_room_by_player(player_id)
        if room is not None and room.turn and room.turn.drawer_id == player_id:
            # Broadcast clear_canvas to all players in the room
            await room_manager.broadcast(room.code, {
                "type": "clear_canvas",
                "payload": {},
            })

    elif msg_type == "undo":
        room = room_manager._find_room_by_player(player_id)
        if room is not None and room.turn and room.turn.drawer_id == player_id:
            await room_manager.broadcast(room.code, {
                "type": "undo",
                "payload": payload if isinstance(payload, dict) else {},
            })

    elif msg_type == "kick_player":
        target_id = payload.get("target_player_id", "")
        result = await room_manager.kick_player(player_id, target_id)
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "vote_kick":
        target_id = (payload.get("target_player_id") or payload.get("target_id", "")) if isinstance(payload, dict) else ""
        result = await room_manager.start_vote_kick(player_id, target_id, game_engine)
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "vote_kick_cast":
        vote = payload.get("vote", True) if isinstance(payload, dict) else True
        result = await room_manager.cast_vote_kick(player_id, vote, game_engine)
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "transfer_host":
        target_id = (payload.get("target_player_id") or payload.get("target_id", "")) if isinstance(payload, dict) else ""
        result = await room_manager.transfer_host(player_id, target_id)
        await websocket.send_json(result)

    elif msg_type == "respond_join_request":
        request_id = payload.get("request_id", "") if isinstance(payload, dict) else ""
        action = payload.get("action", "") if isinstance(payload, dict) else ""
        result = await room_manager.respond_join_request(player_id, request_id, action)
        await websocket.send_json(result)

    elif msg_type == "request_become_player":
        result = await room_manager.request_become_player(player_id)
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "respond_spectator_role_request":
        request_id = payload.get("request_id", "") if isinstance(payload, dict) else ""
        action = payload.get("action", "") if isinstance(payload, dict) else ""
        result = await room_manager.respond_spectator_role_request(player_id, request_id, action)
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "cancel_spectator_role_request":
        request_id = payload.get("request_id") if isinstance(payload, dict) else None
        result = await room_manager.cancel_spectator_role_request(player_id, request_id)
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "leave_room":
        await room_manager.update_voice_state(player_id, joined=False, muted=False)
        result = await room_manager.leave_room(player_id)
        await websocket.send_json(result)
        if result.get("type") == "left_room":
            return True  # Signal that player left

    elif msg_type == "webrtc_signal":
        if isinstance(payload, dict):
            target_id = payload.get("target_player_id", "")
            signal = payload.get("signal")
            if target_id and signal is not None:
                await room_manager.relay_webrtc_signal(player_id, target_id, signal)

    elif msg_type == "voice_state":
        if isinstance(payload, dict):
            joined = bool(payload.get("joined", False))
            muted = bool(payload.get("muted", False))
            await room_manager.update_voice_state(player_id, joined=joined, muted=muted)

    elif msg_type == "use_chaos_card":
        room = room_manager._find_room_by_player(player_id)
        if room is not None and room.state == RoomState.PLAYING and room.turn and room.turn.drawer_id != player_id:
            chaos_cards = getattr(room, "_chaos_cards", {})
            card = chaos_cards.pop(player_id, None)
            player = room.get_player(player_id)
            if card and player:
                await room_manager.broadcast(room.code, {
                    "type": "chaos_triggered",
                    "payload": {
                        "card": card,
                        "by_player_name": player.name,
                        "duration_ms": 6000,
                    },
                })

    elif msg_type == "soundboard":
        room = room_manager._find_room_by_player(player_id)
        if room is not None and isinstance(payload, dict):
            sound = payload.get("sound", "")
            if sound in {"drumroll", "buzzer", "rimshot", "airhorn"}:
                player = room.get_player(player_id)
                if player:
                    await room_manager.broadcast(room.code, {
                        "type": "soundboard",
                        "payload": {
                            "sound": sound,
                            "player_id": player_id,
                            "player_name": player.name,
                        },
                    })

    elif msg_type == "reaction":
        room = room_manager._find_room_by_player(player_id)
        if room is not None:
            player = room.get_player(player_id)
            if player:
                emoji = payload.get("emoji", "")
                await room_manager.broadcast(room.code, {
                    "type": "reaction",
                    "payload": {
                        "player_name": player.name,
                        "emoji": emoji,
                    },
                })

    elif msg_type == "typing":
        room = room_manager._find_room_by_player(player_id)
        if room is not None:
            player = room.get_player(player_id)
            if player:
                is_typing = bool(payload.get("is_typing", False))
                await room_manager.broadcast(room.code, {
                    "type": "typing",
                    "payload": {
                        "player_id": player_id,
                        "player_name": player.name,
                        "is_typing": is_typing,
                    },
                })

    elif msg_type == "toggle_ready":
        result = await room_manager.toggle_ready(player_id)
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "update_profile":
        name = payload.get("name") if isinstance(payload, dict) else None
        avatar = payload.get("avatar") if isinstance(payload, dict) else None
        result = await room_manager.update_profile(player_id, name=name, avatar=avatar)
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "rematch":
        result = await room_manager.handle_rematch(player_id)
        if result.get("type") == "error":
            await websocket.send_json(result)

    elif msg_type == "end_game_now":
        room = room_manager._find_room_by_player(player_id)
        if room and room.host_id == player_id:
            task = getattr(room, '_insufficient_players_task', None)
            if task and not task.done():
                task.cancel()
                room._insufficient_players_task = None
            await room_manager._end_game_insufficient_players_immediate(room)
        elif room:
            await _send_error(websocket, "PERMISSION_DENIED", "Only the host can end the game")

    else:
        await _send_error(websocket, "UNKNOWN_MESSAGE", f"Unknown message type: {msg_type}")

    return False


async def _send_error(websocket: WebSocket, code: str, message: str) -> None:
    """Send an error message to the client.

    Args:
        websocket: The WebSocket connection.
        code: The error code string.
        message: A human-readable error description.
    """
    try:
        await websocket.send_json({
            "type": "error",
            "payload": {"code": code, "message": message},
        })
    except Exception:
        # Connection may already be closed
        pass
