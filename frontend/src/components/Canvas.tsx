import { useRef, useEffect, useState } from "react";
import QRCode from "qrcode";
import { useCanvas, BRUSH_SIZES } from "../hooks/useCanvas";
import { useWebSocket } from "../hooks/useWebSocket";
import type { BrushSize, DrawingAction } from "../hooks/useCanvas";
import {
  subscribeDrawing,
  registerCanvasSnapshotter,
  registerCanvasHistoryGetter,
} from "../context/drawingBus";
import RoundTransition from "./RoundTransition";
import FloatingReactions from "./FloatingReactions";
import ReactionToolbar from "./ReactionToolbar";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface CanvasProps {
  isDrawer: boolean;
  showRoundTransition?: boolean;
  roundInfo?: { round: number; totalRounds: number };
  onTransitionComplete?: () => void;
}

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const COLOR_PALETTE = [
  "#000000", // Black
  "#666666", // Dark Gray
  "#A3A3A3", // Light Gray
  "#FFFFFF", // White
  "#E50000", // Red
  "#FF7930", // Orange
  "#FFD700", // Gold / Yellow
  "#00C853", // Green
  "#00796B", // Teal
  "#00B0FF", // Light Blue
  "#2979FF", // Blue
  "#6200EA", // Indigo / Purple
  "#D500F9", // Magenta
  "#FF4081", // Pink
  "#795548", // Brown
  "#F5DEB3", // Beige / Tan
];

const BRUSH_SIZE_OPTIONS: { label: string; value: BrushSize }[] = [
  { label: "XS", value: "xs" },
  { label: "S", value: "small" },
  { label: "M", value: "medium" },
  { label: "L", value: "large" },
  { label: "XL", value: "xl" },
];

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

export default function Canvas({
  isDrawer,
  showRoundTransition,
  roundInfo,
  onTransitionComplete,
}: CanvasProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const { gameState, send } = useWebSocket();
  const activeChaosCard = gameState.activeChaos?.card ?? null;
  const [showStylusQR, setShowStylusQR] = useState(false);
  const [stylusQRDataUrl, setStylusQRDataUrl] = useState("");
  const {
    color,
    setColor,
    brushSize,
    setBrushSize,
    tool,
    setTool,
    clearCanvas,
    undo,
    redo,
    canUndo,
    canRedo,
    isSnapActive,
    setSnapToggled,
    renderRemoteStroke,
    renderRemoteHighlighter,
    renderRemoteShape,
    renderRemoteFill,
    renderRemoteUndo,
    getHistory,
  } = useCanvas(canvasRef, isDrawer, activeChaosCard);

  useEffect(() => {
    if (!showStylusQR || !gameState.roomCode || !gameState.localPlayerId) return;
    const url = `${window.location.origin}/stylus/${gameState.roomCode}?drawer=${gameState.localPlayerId}`;
    QRCode.toDataURL(url, { width: 220, margin: 2 })
      .then(setStylusQRDataUrl)
      .catch(() => {});
  }, [showStylusQR, gameState.roomCode, gameState.localPlayerId]);

  // Initialize canvas with white background on mount
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.fillStyle = "#FFFFFF";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
  }, []);

  // Register snapshot getter and history getter so game engine can capture artwork and replay upon turn end
  useEffect(() => {
    const unsubSnapshot = registerCanvasSnapshotter(() => {
      const canvas = canvasRef.current;
      if (!canvas) return null;
      try {
        return canvas.toDataURL("image/png");
      } catch {
        return null;
      }
    });
    const unsubHistory = registerCanvasHistoryGetter(() => {
      return getHistory();
    });
    return () => {
      unsubSnapshot();
      unsubHistory();
    };
  }, [getHistory]);

  // Subscribe to incoming drawing events from the server. Rendering happens the
  // instant each event arrives (see drawingBus) so no segment is lost to React
  // batching — the cause of the dashed/broken remote drawings.
  useEffect(() => {
    const unsubscribe = subscribeDrawing((event) => {
      const { type, payload } = event;
      if (type === "stroke" && payload) {
        const p = payload as { points: [number, number][]; color: string; size: number };
        renderRemoteStroke(p);
      } else if (type === "highlighter" && payload) {
        const p = payload as { points: [number, number][]; color: string; size: number };
        renderRemoteHighlighter(p);
      } else if (type === "shape" && payload) {
        const p = payload as {
          shapeType: "line" | "rect" | "circle";
          start: [number, number];
          end: [number, number];
          color: string;
          size: number;
        };
        renderRemoteShape(p);
      } else if (type === "fill" && payload) {
        const p = payload as { x: number; y: number; color: string };
        renderRemoteFill(p);
      } else if (type === "clear_canvas") {
        clearCanvas();
      } else if (type === "undo") {
        const p = payload as { actions?: DrawingAction[] } | undefined;
        renderRemoteUndo(p?.actions);
      }
    });
    return unsubscribe;
  }, [
    renderRemoteStroke,
    renderRemoteHighlighter,
    renderRemoteShape,
    renderRemoteFill,
    clearCanvas,
    renderRemoteUndo,
  ]);

  // Expose render methods on the canvas element for parent access
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    (canvas as unknown as Record<string, unknown>).__renderRemoteStroke = renderRemoteStroke;
    (canvas as unknown as Record<string, unknown>).__renderRemoteHighlighter =
      renderRemoteHighlighter;
    (canvas as unknown as Record<string, unknown>).__renderRemoteShape = renderRemoteShape;
    (canvas as unknown as Record<string, unknown>).__renderRemoteFill = renderRemoteFill;
    (canvas as unknown as Record<string, unknown>).__renderRemoteUndo = renderRemoteUndo;
    (canvas as unknown as Record<string, unknown>).__clearCanvas = clearCanvas;
  }, [
    renderRemoteStroke,
    renderRemoteHighlighter,
    renderRemoteShape,
    renderRemoteFill,
    renderRemoteUndo,
    clearCanvas,
  ]);

  const [cursorPos, setCursorPos] = useState<{ x: number; y: number; scale: number } | null>(null);
  const [isHoveringCanvas, setIsHoveringCanvas] = useState(false);

  const handleClear = () => {
    clearCanvas();
    send("clear_canvas");
  };

  const handleCanvasPointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    setCursorPos({
      x: e.clientX - rect.left,
      y: e.clientY - rect.top,
      scale: rect.width / canvas.width,
    });
    setIsHoveringCanvas(true);
  };

  return (
    <div className="canvas-container" data-testid="canvas-container">
      <div
        className="canvas-wrapper"
        style={{
          position: "relative",
          overflow: "hidden",
          display: "block",
          width: "100%",
          maxWidth: 800,
          margin: "0 auto",
          touchAction: "none",
        }}
      >
        <canvas
          ref={canvasRef}
          width={800}
          height={600}
          data-testid="drawing-canvas"
          onPointerMove={handleCanvasPointerMove}
          onPointerEnter={() => setIsHoveringCanvas(true)}
          onPointerLeave={() => setIsHoveringCanvas(false)}
          style={{
            display: "block",
            width: "100%",
            height: "auto",
            aspectRatio: "4 / 3",
            border: "2px solid #333",
            borderRadius: "var(--radius-md, 8px)",
            cursor: isDrawer ? "var(--canvas-cursor, crosshair)" : "default",
            touchAction: "none",
            transform: isDrawer && activeChaosCard === "flip" ? "rotate(180deg)" : undefined,
            transition: "transform 0.25s ease",
          }}
        />
        {isDrawer && isHoveringCanvas && cursorPos && tool !== "fill" && (
          <div
            className="brush-cursor-preview"
            data-testid="brush-cursor-preview"
            style={{
              position: "absolute",
              left: `${cursorPos.x}px`,
              top: `${cursorPos.y}px`,
              width: `${Math.max(
                4,
                (tool === "highlighter" ? BRUSH_SIZES[brushSize] * 2.5 : BRUSH_SIZES[brushSize]) *
                  cursorPos.scale
              )}px`,
              height: `${Math.max(
                4,
                (tool === "highlighter" ? BRUSH_SIZES[brushSize] * 2.5 : BRUSH_SIZES[brushSize]) *
                  cursorPos.scale
              )}px`,
              transform: "translate(-50%, -50%)",
              borderRadius: tool === "rect" ? "2px" : "50%",
              pointerEvents: "none",
              border:
                tool === "eraser"
                  ? "2px dashed #e11d48"
                  : tool === "line" || tool === "rect" || tool === "circle"
                    ? "1.5px dashed var(--cursor-ring, rgba(0, 0, 0, 0.9))"
                    : "1.5px solid var(--cursor-ring, rgba(0, 0, 0, 0.8))",
              boxShadow: "0 0 0 1px rgba(255, 255, 255, 0.9)",
              backgroundColor:
                tool === "eraser"
                  ? "rgba(255, 255, 255, 0.6)"
                  : tool === "highlighter"
                    ? `${color}60`
                    : `${color}40`,
              zIndex: 20,
            }}
          />
        )}
        <FloatingReactions />
        {isDrawer && isSnapActive && (tool === "line" || tool === "rect" || tool === "circle") && (
          <div
            data-testid="shape-snap-badge"
            style={{
              position: "absolute",
              top: 8,
              left: "50%",
              transform: "translateX(-50%)",
              backgroundColor: "rgba(30, 41, 59, 0.88)",
              color: "#fff",
              padding: "4px 12px",
              borderRadius: 20,
              fontSize: "12px",
              fontWeight: 600,
              pointerEvents: "none",
              zIndex: 25,
              boxShadow: "0 2px 8px rgba(0,0,0,0.25)",
              display: "flex",
              alignItems: "center",
              gap: 6,
            }}
          >
            <span>📐 Shape Snap:</span>
            <span style={{ color: "#a5b4fc" }}>
              {tool === "line" ? "45°/90° Straight" : tool === "rect" ? "1:1 Square" : "1:1 Circle"}
            </span>
          </div>
        )}
        {showRoundTransition && roundInfo && (
          <RoundTransition
            round={roundInfo.round}
            totalRounds={roundInfo.totalRounds}
            show={showRoundTransition}
            onComplete={onTransitionComplete ?? (() => {})}
          />
        )}
      </div>
      {isDrawer ? (
        <div
          className="drawing-toolbar"
          data-testid="drawing-toolbar"
          role="toolbar"
          aria-label="Drawing tools"
        >
          {/* Color Picker */}
          <div className="toolbar-section toolbar-color-picker" data-testid="color-picker">
            {COLOR_PALETTE.map((c) => (
              <button
                key={c}
                type="button"
                className="color-swatch-btn"
                aria-label={`Color ${c}`}
                data-testid={`color-${c}`}
                onClick={() => {
                  setColor(c);
                  if (tool === "eraser") setTool("pen");
                }}
                style={{
                  width: 28,
                  height: 28,
                  backgroundColor: c,
                  border:
                    color.toLowerCase() === c.toLowerCase() && tool !== "eraser"
                      ? "3px solid #333"
                      : "1px solid #ccc",
                  borderRadius: 4,
                  cursor: "var(--app-pointer, pointer)",
                }}
              />
            ))}
            {/* Custom Hex Color Picker */}
            <label
              className="custom-color-picker-label"
              title="Pick custom color"
              data-testid="custom-color-label"
              style={{
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                width: 28,
                height: 28,
                borderRadius: 4,
                border: "1px solid #ccc",
                cursor: "var(--app-pointer, pointer)",
                margin: 2,
                position: "relative",
                overflow: "hidden",
                background:
                  "linear-gradient(135deg, #ff0000, #ffff00, #00ff00, #00ffff, #0000ff, #ff00ff)",
              }}
            >
              <input
                type="color"
                value={color}
                onChange={(e) => {
                  setColor(e.target.value);
                  if (tool === "eraser") setTool("pen");
                }}
                aria-label="Custom color picker"
                data-testid="custom-color-picker"
                style={{
                  position: "absolute",
                  inset: 0,
                  opacity: 0,
                  cursor: "var(--app-pointer, pointer)",
                  width: "100%",
                  height: "100%",
                }}
              />
              <span
                style={{
                  fontSize: "14px",
                  textShadow: "0 1px 2px rgba(0,0,0,0.6)",
                  color: "#fff",
                  pointerEvents: "none",
                }}
              >
                🎨
              </span>
            </label>
          </div>

          {/* Brush Size Selector */}
          <div className="toolbar-section" data-testid="brush-size-selector">
            {BRUSH_SIZE_OPTIONS.map((opt) => (
              <button
                key={opt.value}
                type="button"
                aria-label={`Brush size ${opt.value}`}
                data-testid={`brush-${opt.value}`}
                onClick={() => setBrushSize(opt.value)}
                style={{
                  padding: "4px 10px",
                  border: brushSize === opt.value ? "2px solid #333" : "1px solid #ccc",
                  borderRadius: 4,
                  cursor: "var(--app-pointer, pointer)",
                  fontWeight: brushSize === opt.value ? "bold" : "normal",
                  margin: 2,
                }}
              >
                {opt.label}
              </button>
            ))}
          </div>

          {/* Tool Buttons */}
          <div className="toolbar-section" data-testid="tool-buttons">
            <ToolButton
              label="Pen"
              icon="✏️"
              testId="tool-pen"
              active={tool === "pen"}
              onClick={() => setTool("pen")}
            />
            <ToolButton
              label="Highlighter"
              icon="🖍️"
              testId="tool-highlighter"
              active={tool === "highlighter"}
              onClick={() => setTool("highlighter")}
            />
            <ToolButton
              label="Eraser"
              icon="🧹"
              testId="tool-eraser"
              active={tool === "eraser"}
              onClick={() => setTool("eraser")}
            />
            <ToolButton
              label="Fill"
              icon="🪣"
              testId="tool-fill"
              active={tool === "fill"}
              onClick={() => setTool("fill")}
            />
            <ToolButton
              label="Line"
              icon="📏"
              testId="tool-line"
              active={tool === "line"}
              onClick={() => setTool("line")}
            />
            <ToolButton
              label="Rectangle"
              icon="⬜"
              testId="tool-rect"
              active={tool === "rect"}
              onClick={() => setTool("rect")}
            />
            <ToolButton
              label="Circle"
              icon="⭕"
              testId="tool-circle"
              active={tool === "circle"}
              onClick={() => setTool("circle")}
            />
            {(tool === "line" || tool === "rect" || tool === "circle") && (
              <button
                type="button"
                aria-label="Toggle shape snap constraint"
                data-testid="shape-snap-btn"
                onClick={() => setSnapToggled((prev) => !prev)}
                style={{
                  padding: "4px 8px",
                  fontSize: "12px",
                  border: isSnapActive ? "2px solid #6366f1" : "1px solid #ccc",
                  backgroundColor: isSnapActive ? "#e0e7ff" : "transparent",
                  color: isSnapActive ? "#4338ca" : "inherit",
                  borderRadius: 4,
                  cursor: "var(--app-pointer, pointer)",
                  fontWeight: isSnapActive ? "bold" : "normal",
                  display: "inline-flex",
                  alignItems: "center",
                  gap: "4px",
                  margin: "2px",
                }}
                title="Hold Shift or click to snap perfect circles, squares, and 45°/90° straight lines"
              >
                <span>{isSnapActive ? "🔒" : "🔓"}</span>
                <span>Snap {isSnapActive ? "ON" : "OFF"} (Shift)</span>
              </button>
            )}
          </div>

          {/* Undo / Redo Buttons */}
          <div className="toolbar-section" data-testid="undo-redo-buttons">
            <button
              type="button"
              aria-label="Undo"
              data-testid="undo-btn"
              disabled={!canUndo}
              onClick={undo}
              style={{
                padding: "4px 10px",
                border: "1px solid #ccc",
                borderRadius: 4,
                cursor: canUndo ? "var(--app-pointer, pointer)" : "not-allowed",
                opacity: canUndo ? 1 : 0.5,
                margin: 2,
              }}
            >
              Undo
            </button>
            <button
              type="button"
              aria-label="Redo"
              data-testid="redo-btn"
              disabled={!canRedo}
              onClick={redo}
              style={{
                padding: "4px 10px",
                border: "1px solid #ccc",
                borderRadius: 4,
                cursor: canRedo ? "var(--app-pointer, pointer)" : "not-allowed",
                opacity: canRedo ? 1 : 0.5,
                margin: 2,
              }}
            >
              Redo
            </button>
          </div>

          {/* Clear Canvas & Phone Stylus */}
          <div
            className="toolbar-section"
            style={{ display: "flex", alignItems: "center", gap: "6px" }}
          >
            <ClearButton onClear={handleClear} />
            <button
              type="button"
              className="phone-stylus-btn"
              data-testid="phone-stylus-btn"
              onClick={() => setShowStylusQR(true)}
              title="Scan QR with your phone to draw on your phone screen"
            >
              📱 Phone Stylus
            </button>
          </div>
        </div>
      ) : (
        <ReactionToolbar onReact={(emoji) => send("reaction", { emoji })} />
      )}

      {showStylusQR && (
        <div
          className="modal-backdrop"
          data-testid="stylus-qr-modal"
          onClick={() => setShowStylusQR(false)}
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(15, 23, 42, 0.55)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 80,
          }}
        >
          <div
            className="stylus-qr-modal-card"
            onClick={(e) => e.stopPropagation()}
            style={{
              background: "var(--color-surface, #fff)",
              borderRadius: "12px",
              padding: "1.25rem",
              maxWidth: "320px",
              textAlign: "center",
              boxShadow: "0 16px 40px rgba(0,0,0,0.25)",
            }}
          >
            <h3 style={{ margin: "0 0 0.5rem" }}>📱 Phone-as-a-Stylus</h3>
            <p style={{ fontSize: "0.85rem", opacity: 0.8, marginBottom: "0.75rem" }}>
              Scan this QR code with your phone to turn your phone into a wireless touch drawing
              pad!
            </p>
            {stylusQRDataUrl && (
              <img
                src={stylusQRDataUrl}
                alt="Phone Stylus QR Code"
                style={{ width: 200, height: 200, borderRadius: "8px" }}
              />
            )}
            <div style={{ marginTop: "0.75rem" }}>
              <button type="button" className="voice-btn" onClick={() => setShowStylusQR(false)}>
                Close
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Sub-components
// ---------------------------------------------------------------------------

function ToolButton({
  label,
  testId,
  active,
  onClick,
  icon,
}: {
  label: string;
  testId: string;
  active: boolean;
  onClick: () => void;
  icon?: string;
}) {
  return (
    <button
      type="button"
      aria-label={label}
      aria-pressed={active}
      data-testid={testId}
      onClick={onClick}
      style={{
        padding: "4px 10px",
        border: active ? "2px solid #333" : "1px solid #ccc",
        borderRadius: 4,
        cursor: "var(--app-pointer, pointer)",
        fontWeight: active ? "bold" : "normal",
        margin: 2,
        display: "inline-flex",
        alignItems: "center",
        gap: "4px",
      }}
    >
      {icon && <span style={{ fontSize: "13px" }}>{icon}</span>}
      <span>{label}</span>
    </button>
  );
}

function ClearButton({ onClear }: { onClear: () => void }) {
  return (
    <button
      type="button"
      aria-label="Clear canvas"
      data-testid="clear-canvas-btn"
      onClick={onClear}
      style={{
        padding: "4px 12px",
        border: "1px solid #ccc",
        borderRadius: 4,
        cursor: "var(--app-pointer, pointer)",
        margin: 2,
        backgroundColor: "#ff4444",
        color: "white",
      }}
    >
      Clear
    </button>
  );
}
