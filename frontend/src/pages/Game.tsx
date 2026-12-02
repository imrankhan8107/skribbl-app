import { useEffect, useState, useCallback, useRef } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useWebSocket } from "../hooks/useWebSocket";
import type { Action } from "../types";
import Canvas from "../components/Canvas";
import Chat from "../components/Chat";
import PlayerList from "../components/PlayerList";
import TimerBar from "../components/TimerBar";
import VoteKickBanner from "../components/VoteKickBanner";
import { VoiceControls } from "../components/VoiceControls";
import { SoundboardBar } from "../components/SoundboardBar";
import { useGameAudio } from "../hooks/useGameAudio";
import type { ChaosCardType } from "../types";

const CHAOS_LABELS: Record<ChaosCardType, string> = {
  flip: "🙃 Flip Canvas (180°)",
  rainbow: "🌈 Rainbow Glitch",
  invisible: "🙈 Invisible Ink",
  earthquake: "🫨 Earthquake Brush",
};
import { HeaderBar } from "../components/HeaderBar";
import { Confetti } from "../components/Confetti";
import { getAvatarForPlayer } from "../utils/avatars";

/**
 * Game page — renders the active game view with canvas, chat, player list,
 * hint display, timer, and round indicators.
 * Requirements: 12.2, 12.3, 12.4, 12.5, 12.8
 */
export default function Game() {
  const navigate = useNavigate();
  const { roomCode: routeRoomCode } = useParams<{ roomCode: string }>();
  const { gameState, send, dispatch, mutedPlayerIds, toggleMutePlayer } = useWebSocket();
  useGameAudio(gameState);
  const [countdown, setCountdown] = useState(0);
  const [showRoundTransition, setShowRoundTransition] = useState(false);
  const [selectedPackIndex, setSelectedPackIndex] = useState(0);
  const prevRoundRef = useRef(0);
  const shownForRoundRef = useRef(0);

  // Reset selected pack index when round or drawer changes
  useEffect(() => {
    setSelectedPackIndex(0);
  }, [gameState.currentRound, gameState.drawerId]);

  // Track when the round number changes
  useEffect(() => {
    if (gameState.currentRound > 0 && gameState.currentRound !== prevRoundRef.current) {
      prevRoundRef.current = gameState.currentRound;
      // If the canvas is visible (playing phase), show immediately
      if (gameState.phase === "playing") {
        shownForRoundRef.current = gameState.currentRound;
        setShowRoundTransition(true);
      }
      // Otherwise (word_selection for drawer), we'll trigger when phase becomes "playing"
    }
  }, [gameState.currentRound, gameState.phase]);

  // For the drawer: show animation when entering "playing" phase if not yet shown for this round
  useEffect(() => {
    if (
      gameState.phase === "playing" &&
      gameState.currentRound > 0 &&
      shownForRoundRef.current !== gameState.currentRound
    ) {
      shownForRoundRef.current = gameState.currentRound;
      setShowRoundTransition(true);
    }
  }, [gameState.phase, gameState.currentRound]);

  const handleTransitionComplete = useCallback(() => {
    setShowRoundTransition(false);
  }, []);

  // Drive the countdown timer: dispatch TICK every second while playing
  useEffect(() => {
    if (gameState.phase !== "playing") return;
    const id = setInterval(() => {
      dispatch({ type: "TICK" });
    }, 1000);
    return () => clearInterval(id);
  }, [gameState.phase, dispatch]);

  // Navigate to game over when phase transitions
  useEffect(() => {
    if (gameState.phase === "game_over" && gameState.roomCode) {
      navigate(`/gameover/${gameState.roomCode}`);
    }
  }, [gameState.phase, gameState.roomCode, navigate]);

  // Navigate to landing when kicked or on error while idle
  useEffect(() => {
    if (gameState.phase === "idle" && gameState.errorMessage) {
      navigate("/");
    }
  }, [gameState.phase, gameState.errorMessage, navigate]);

  // When a player is on /game/:roomCode directly without an active session,
  // redirect to landing homepage with roomCode prefilled
  useEffect(() => {
    if (gameState.phase === "idle" && !gameState.errorMessage && routeRoomCode) {
      const sessionStr =
        typeof sessionStorage !== "undefined" ? sessionStorage.getItem("skribbl_session") : null;
      let hasMatchingSession = false;
      if (sessionStr) {
        try {
          const parsed = JSON.parse(sessionStr);
          if (parsed.roomCode && parsed.roomCode.toUpperCase() === routeRoomCode.toUpperCase()) {
            hasMatchingSession = true;
          }
        } catch {
          hasMatchingSession = false;
        }
      }
      if (!hasMatchingSession) {
        navigate(`/?room=${routeRoomCode}`);
      }
    }
  }, [gameState.phase, gameState.errorMessage, routeRoomCode, navigate]);

  // Reconnection countdown timer
  useEffect(() => {
    if (gameState.waitingForReconnect) {
      setCountdown(gameState.reconnectCountdown);
      const id = setInterval(() => {
        setCountdown((prev) => {
          if (prev <= 1) {
            clearInterval(id);
            return 0;
          }
          return prev - 1;
        });
      }, 1000);
      return () => clearInterval(id);
    } else {
      setCountdown(0);
    }
  }, [gameState.waitingForReconnect, gameState.reconnectCountdown]);

  // Word selection phase — show choices to drawer, waiting message to guessers
  const drawerName =
    gameState.players.find((p) => p.id === gameState.drawerId)?.name ?? "The drawer";

  // Show loading state while reconnecting (or redirecting if kicked)
  if (gameState.phase === "idle" || gameState.phase === "lobby") {
    if (gameState.phase === "idle" && gameState.errorMessage) {
      return (
        <div className="game-page" data-testid="game-page">
          <h2>Redirecting...</h2>
          <p>{gameState.errorMessage}</p>
        </div>
      );
    }
    return (
      <div className="game-page" data-testid="game-page">
        <h2>Reconnecting...</h2>
        <p>Please wait while we restore your session.</p>
      </div>
    );
  }

  // Reconnection banner component
  const reconnectBanner = gameState.waitingForReconnect ? (
    <div
      className="reconnect-banner"
      data-testid="reconnect-banner"
      style={{
        background: "#fff3cd",
        border: "1px solid #ffc107",
        borderRadius: "8px",
        padding: "12px 16px",
        margin: "8px 0",
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: "12px",
      }}
    >
      <span>Player disconnected — waiting for reconnection ({countdown}s remaining)...</span>
      {gameState.isHost && (
        <button
          className="end-game-now-btn"
          data-testid="end-game-now-btn"
          onClick={() => send("end_game_now", {})}
          style={{
            background: "#dc3545",
            color: "white",
            border: "none",
            borderRadius: "4px",
            padding: "6px 12px",
            cursor: "var(--app-pointer, pointer)",
          }}
        >
          End Game Now
        </button>
      )}
    </div>
  ) : null;

  // Host Join Approval Banner
  const hostJoinRequests =
    gameState.isHost && gameState.pendingJoinRequests && gameState.pendingJoinRequests.length > 0
      ? gameState.pendingJoinRequests
      : [];

  // Host Spectator Promotion Requests
  const hostSpectatorRequests =
    gameState.isHost &&
    gameState.pendingSpectatorRoleRequests &&
    gameState.pendingSpectatorRoleRequests.length > 0
      ? gameState.pendingSpectatorRoleRequests
      : [];

  const hostApprovalBanner =
    hostJoinRequests.length > 0 || hostSpectatorRequests.length > 0 ? (
      <div className="host-join-approval-container" data-testid="host-join-approval-container">
        {hostJoinRequests.map((req) => {
          const avatarInfo = getAvatarForPlayer(req.playerName, req.avatar);
          return (
            <div
              key={req.requestId}
              className="host-join-approval-card"
              data-testid={`join-request-${req.requestId}`}
            >
              <div className="host-join-info">
                <span className="host-join-avatar">{avatarInfo?.emoji || "👋"}</span>
                <div className="host-join-text">
                  <span className="host-join-title">
                    <strong>{req.playerName}</strong> wants to join the match!
                  </span>
                  <span className="host-join-subtitle">Choose how they should join:</span>
                </div>
              </div>
              <div className="host-join-actions">
                <button
                  type="button"
                  className="btn btn-primary btn-sm join-approve-player-btn"
                  data-testid={`approve-player-${req.requestId}`}
                  onClick={() =>
                    send("respond_join_request", {
                      request_id: req.requestId,
                      action: "accept_player",
                    })
                  }
                >
                  🎮 Accept as Player
                </button>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm join-approve-spectator-btn"
                  data-testid={`approve-spectator-${req.requestId}`}
                  onClick={() =>
                    send("respond_join_request", {
                      request_id: req.requestId,
                      action: "accept_spectator",
                    })
                  }
                >
                  👁️ Accept as Spectator
                </button>
                <button
                  type="button"
                  className="btn btn-danger btn-sm join-decline-btn"
                  data-testid={`decline-request-${req.requestId}`}
                  onClick={() =>
                    send("respond_join_request", {
                      request_id: req.requestId,
                      action: "decline",
                    })
                  }
                >
                  ✕ Decline
                </button>
              </div>
            </div>
          );
        })}

        {hostSpectatorRequests.map((req) => {
          const avatarInfo = getAvatarForPlayer(req.playerName, req.avatar);
          return (
            <div
              key={req.requestId}
              className="host-join-approval-card spectator-role-approval-card"
              data-testid={`spectator-request-${req.requestId}`}
            >
              <div className="host-join-info">
                <span className="host-join-avatar">{avatarInfo?.emoji || "👀"}</span>
                <div className="host-join-text">
                  <span className="host-join-title">
                    Spectator <strong>{req.playerName}</strong> wants to become a player!
                  </span>
                  <span className="host-join-subtitle">
                    They will enter the ongoing match with 0 score:
                  </span>
                </div>
              </div>
              <div className="host-join-actions">
                <button
                  type="button"
                  className="btn btn-primary btn-sm join-approve-player-btn"
                  data-testid={`approve-spectator-btn-${req.requestId}`}
                  onClick={() =>
                    send("respond_spectator_role_request", {
                      request_id: req.requestId,
                      action: "accept",
                    })
                  }
                >
                  🎮 Approve as Player
                </button>
                <button
                  type="button"
                  className="btn btn-danger btn-sm join-decline-btn"
                  data-testid={`decline-spectator-btn-${req.requestId}`}
                  onClick={() =>
                    send("respond_spectator_role_request", {
                      request_id: req.requestId,
                      action: "decline",
                    })
                  }
                >
                  ✕ Decline
                </button>
              </div>
            </div>
          );
        })}
      </div>
    ) : null;

  const spectatorRequestsRemaining = gameState.spectatorRequestsRemaining ?? 2;
  const isSpectatorRequestPending = Boolean(gameState.spectatorRoleRequestPending);

  const spectatorBanner = gameState.isSpectator ? (
    <div className="spectator-banner" data-testid="spectator-banner">
      <div className="spectator-banner-content">
        <span className="spectator-banner-icon">👀</span>
        <span>You are spectating this match live. Guesses will appear as spectator chat.</span>
      </div>
      <div className="spectator-banner-actions">
        {isSpectatorRequestPending ? (
          <div className="spectator-request-pending-box" data-testid="spectator-request-pending">
            <span className="spectator-request-pending-text">⏳ Request pending approval...</span>
            <button
              type="button"
              className="btn btn-secondary btn-sm spectator-cancel-btn"
              data-testid="cancel-spectator-request-btn"
              onClick={() => {
                send("cancel_spectator_role_request", {
                  request_id: gameState.pendingSpectatorRoleRequestId,
                });
                dispatch({ type: "CANCEL_SPECTATOR_ROLE_REQUEST" });
              }}
            >
              Cancel
            </button>
          </div>
        ) : spectatorRequestsRemaining > 0 ? (
          <button
            type="button"
            className="btn btn-primary btn-sm spectator-join-player-btn"
            data-testid="request-become-player-btn"
            onClick={() => send("request_become_player", {})}
          >
            🎮 Join as Player ({spectatorRequestsRemaining} left)
          </button>
        ) : (
          <span className="spectator-request-limit-text" data-testid="request-limit-reached-text">
            ⚠️ Max requests reached (0 left)
          </span>
        )}
      </div>
    </div>
  ) : null;

  const handleVoteKick = (targetId: string) => {
    const target = gameState.players.find((p) => p.id === targetId);
    const name = target?.name || "this player";
    if (window.confirm(`Initiate a vote to kick ${name}?`)) {
      send("vote_kick", { target_player_id: targetId });
    }
  };

  if (gameState.phase === "word_selection") {
    return (
      <>
        <Confetti />
        <HeaderBar roomCode={gameState.roomCode} phase={gameState.phase} />
        <div className="game-page" data-testid="game-page">
          {reconnectBanner}
          {hostApprovalBanner}
          {spectatorBanner}
          <VoteKickBanner />
          <div className="game-header" data-testid="game-header">
            <span className="round-indicator" data-testid="round-indicator">
              Round {gameState.currentRound || 1} /{" "}
              {gameState.totalRounds || gameState.config?.numRounds || 3}
            </span>
          </div>
          {gameState.isDrawer &&
          ((gameState.wordPacks && gameState.wordPacks.length > 0) ||
            gameState.wordChoices.length > 0) ? (
            <div className="word-selection" data-testid="word-selection">
              <h2>Choose a theme & word to draw:</h2>
              {gameState.wordPacks && gameState.wordPacks.length > 0 && (
                <div className="word-pack-tabs" data-testid="word-pack-tabs">
                  {gameState.wordPacks.map((pack, idx) => (
                    <button
                      key={pack.id}
                      type="button"
                      className={`word-pack-tab ${idx === selectedPackIndex ? "active" : ""}`}
                      onClick={() => setSelectedPackIndex(idx)}
                      data-testid={`pack-tab-${pack.id}`}
                    >
                      <span className="pack-tab-emoji">{pack.emoji}</span>
                      <span className="pack-tab-name">{pack.name}</span>
                    </button>
                  ))}
                </div>
              )}
              <div className="word-choices" data-testid="word-choices">
                {(gameState.wordPacks && gameState.wordPacks[selectedPackIndex]
                  ? gameState.wordPacks[selectedPackIndex].words
                  : gameState.wordChoices
                ).map((word) => (
                  <button
                    key={word}
                    className="word-choice-btn"
                    onClick={() => {
                      send("select_word", { word });
                      dispatch({ type: "WORD_SELECTED", payload: { word } } as unknown as Action);
                    }}
                  >
                    {word}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <div className="word-selection-waiting" data-testid="word-selection-waiting">
              <h2>{drawerName} is choosing a word...</h2>
            </div>
          )}
          <div className="game-content" data-testid="game-content">
            <div className="game-left">
              <PlayerList
                players={gameState.players}
                drawerId={gameState.drawerId}
                localPlayerId={gameState.localPlayerId}
                mutedPlayerIds={mutedPlayerIds}
                onToggleMute={toggleMutePlayer}
                onVoteKick={handleVoteKick}
                canVoteKick={gameState.players.filter((p) => p.isConnected).length >= 3}
              />
            </div>
          </div>
        </div>
      </>
    );
  }

  // Playing phase — full game UI
  return (
    <>
      <Confetti />
      <HeaderBar roomCode={gameState.roomCode} phase={gameState.phase} />
      <div className="game-page" data-testid="game-page">
        {reconnectBanner}
        {hostApprovalBanner}
        {spectatorBanner}
        <VoteKickBanner />

        {/* Round and turn indicators */}
        <div className="game-header" data-testid="game-header">
          <span className="round-indicator" data-testid="round-indicator">
            Round {gameState.currentRound} /{" "}
            {gameState.totalRounds || gameState.config?.numRounds || 3}
          </span>
          {gameState.currentTheme && (
            <span className="round-theme-badge" data-testid="round-theme-badge">
              {gameState.currentTheme.emoji} {gameState.currentTheme.name}
            </span>
          )}
          <TimerBar seconds={gameState.timerSeconds} total={gameState.config?.turnDuration ?? 80} />
          <VoiceControls />
          <SoundboardBar />
        </div>

        {gameState.activeChaos && (
          <div className="chaos-banner" data-testid="chaos-banner">
            🎭 <strong>{gameState.activeChaos.byPlayerName}</strong> unleashed{" "}
            <strong>{CHAOS_LABELS[gameState.activeChaos.card]}</strong> for 6 seconds!
          </div>
        )}

        {!gameState.isDrawer && gameState.chaosCard && (
          <div className="chaos-card-tray">
            <button
              type="button"
              className="chaos-card-btn"
              data-testid="use-chaos-card-btn"
              onClick={() => {
                send("use_chaos_card", {});
                dispatch({ type: "USE_CHAOS_CARD" });
              }}
            >
              🎭 Play Chaos Card: {CHAOS_LABELS[gameState.chaosCard]}
            </button>
          </div>
        )}

        {/* Hint display — drawer sees the actual word */}
        <div className="hint-display" data-testid="hint-display">
          {gameState.isDrawer && gameState.currentWord ? (
            <span className="hint-char hint-word" data-testid="hint-word">
              {gameState.currentWord}
            </span>
          ) : (
            gameState.hint.map((char, idx) => (
              <span
                key={idx}
                className={`hint-char${char === "_" ? " hint-hidden" : ""}`}
                data-testid="hint-char"
              >
                {char === "_" ? "_" : char}
              </span>
            ))
          )}
        </div>

        {/* Main game area: canvas + chat */}
        <div className="game-content" data-testid="game-content">
          <div className="game-left">
            {/* Player list with live scores and avatar */}
            <PlayerList
              players={gameState.players}
              drawerId={gameState.drawerId}
              typingUsers={gameState.typingUsers}
              voicePeers={gameState.voicePeers}
              localPlayerId={gameState.localPlayerId}
              mutedPlayerIds={mutedPlayerIds}
              onToggleMute={toggleMutePlayer}
              onVoteKick={handleVoteKick}
              canVoteKick={gameState.players.filter((p) => p.isConnected).length >= 3}
            />
          </div>
          <div className="game-center">
            <Canvas
              isDrawer={gameState.isDrawer}
              showRoundTransition={showRoundTransition}
              roundInfo={{
                round: gameState.currentRound,
                totalRounds: gameState.totalRounds || gameState.config?.numRounds || 3,
              }}
              onTransitionComplete={handleTransitionComplete}
            />
          </div>
          <div className="game-right">
            <Chat />
          </div>
        </div>
      </div>
    </>
  );
}
