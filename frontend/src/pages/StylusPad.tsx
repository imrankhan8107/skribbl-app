import { useEffect, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { encodeStroke, decodeBinaryDrawEvents } from "../utils/binaryDrawing";

const STYLUS_COLORS = [
  "#000000",
  "#ef4444",
  "#3b82f6",
  "#22c55e",
  "#eab308",
  "#a855f7",
  "#f97316",
  "#ffffff",
];

const STYLUS_SIZES = [
  { label: "S", size: 4 },
  { label: "M", size: 8 },
  { label: "L", size: 16 },
  { label: "XL", size: 28 },
];

export default function StylusPad() {
  const { roomCode = "" } = useParams<{ roomCode: string }>();
  const [searchParams] = useSearchParams();
  const drawerId = searchParams.get("drawer") || "";

  const canvasRef = useRef<HTMLCanvasElement>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const isDrawingRef = useRef(false);
  const lastPtRef = useRef<[number, number] | null>(null);

  const [status, setStatus] = useState<"connecting" | "connected" | "error">("connecting");
  const [color, setColor] = useState("#000000");
  const [brushSize, setBrushSize] = useState(8);

  useEffect(() => {
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${protocol}//${window.location.host}/ws?room=${roomCode}`);
    ws.binaryType = "arraybuffer";
    wsRef.current = ws;

    ws.onopen = () => {
      ws.send(
        JSON.stringify({
          type: "stylus_connect",
          payload: { room_code: roomCode, drawer_id: drawerId },
        })
      );
    };

    const renderSegment = (
      pts: [number, number][],
      strokeColor: string,
      size: number,
      alpha = 1
    ) => {
      const ctx = canvasRef.current?.getContext("2d");
      if (!ctx || pts.length === 0) return;
      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.strokeStyle = strokeColor;
      ctx.fillStyle = strokeColor;
      ctx.lineWidth = size;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      if (pts.length === 1) {
        ctx.beginPath();
        ctx.arc(pts[0][0], pts[0][1], size / 2, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
        return;
      }
      ctx.beginPath();
      ctx.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < pts.length; i++) {
        ctx.lineTo(pts[i][0], pts[i][1]);
      }
      ctx.stroke();
      ctx.restore();
    };

    const resetCanvas = () => {
      const canvas = canvasRef.current;
      const ctx = canvas?.getContext("2d");
      if (!canvas || !ctx) return;
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
    };

    ws.onmessage = (evt) => {
      if (evt.data instanceof ArrayBuffer) {
        try {
          const events = decodeBinaryDrawEvents(evt.data);
          for (const ev of events) {
            if (ev.type === "stroke") {
              const p = ev.payload as { points: [number, number][]; color: string; size: number };
              renderSegment(p.points, p.color, p.size, 1);
            } else if (ev.type === "highlighter") {
              const p = ev.payload as { points: [number, number][]; color: string; size: number };
              renderSegment(p.points, p.color, p.size, 0.35);
            } else if (ev.type === "clear_canvas") {
              resetCanvas();
            }
          }
        } catch {
          /* ignore malformed binary frame */
        }
        return;
      }
      if (typeof evt.data !== "string") return;
      try {
        const msg = JSON.parse(evt.data);
        if (msg.type === "stylus_connected") {
          setStatus("connected");
        } else if (msg.type === "error") {
          setStatus("error");
        } else if (msg.type === "clear_canvas" || msg.type === "turn_started") {
          resetCanvas();
        } else if (msg.type === "stroke" && msg.payload) {
          renderSegment(msg.payload.points, msg.payload.color, msg.payload.size, 1);
        } else if (msg.type === "highlighter" && msg.payload) {
          renderSegment(msg.payload.points, msg.payload.color, msg.payload.size, 0.35);
        }
      } catch {
        /* ignore */
      }
    };

    ws.onerror = () => setStatus("error");
    ws.onclose = () => setStatus("error");

    return () => {
      ws.close();
    };
  }, [roomCode, drawerId]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
  }, []);

  const toCanvasCoords = (clientX: number, clientY: number): [number, number] => {
    const canvas = canvasRef.current!;
    const rect = canvas.getBoundingClientRect();
    const x = Math.max(0, Math.min(800, Math.round(((clientX - rect.left) / rect.width) * 800)));
    const y = Math.max(0, Math.min(600, Math.round(((clientY - rect.top) / rect.height) * 600)));
    return [x, y];
  };

  const drawLocalSegment = (pts: [number, number][], strokeColor: string, size: number) => {
    const ctx = canvasRef.current?.getContext("2d");
    if (!ctx || pts.length === 0) return;
    ctx.strokeStyle = strokeColor;
    ctx.fillStyle = strokeColor;
    ctx.lineWidth = size;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    if (pts.length === 1) {
      ctx.beginPath();
      ctx.arc(pts[0][0], pts[0][1], size / 2, 0, Math.PI * 2);
      ctx.fill();
      return;
    }
    ctx.beginPath();
    ctx.moveTo(pts[0][0], pts[0][1]);
    for (let i = 1; i < pts.length; i++) {
      ctx.lineTo(pts[i][0], pts[i][1]);
    }
    ctx.stroke();
  };

  const sendStroke = (pts: [number, number][]) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(encodeStroke(pts, color, brushSize, false));
    }
  };

  const handlePointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    e.preventDefault();
    (e.target as HTMLCanvasElement).setPointerCapture(e.pointerId);
    isDrawingRef.current = true;
    const pt = toCanvasCoords(e.clientX, e.clientY);
    lastPtRef.current = pt;
    drawLocalSegment([pt], color, brushSize);
    sendStroke([pt]);
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (!isDrawingRef.current) return;
    e.preventDefault();
    const pt = toCanvasCoords(e.clientX, e.clientY);
    const prev = lastPtRef.current ?? pt;
    lastPtRef.current = pt;
    drawLocalSegment([prev, pt], color, brushSize);
    sendStroke([prev, pt]);
  };

  const handlePointerUp = () => {
    isDrawingRef.current = false;
    lastPtRef.current = null;
  };

  const handleClear = () => {
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext("2d");
    if (canvas && ctx) {
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
    }
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: "stylus_clear", payload: {} }));
    }
  };

  return (
    <div className="stylus-pad-page" data-testid="stylus-pad-page">
      <div className="stylus-pad-header">
        <strong>📱 Phone Stylus — Room {roomCode}</strong>
        <span className={`stylus-status-pill ${status}`} data-testid="stylus-status-pill">
          {status === "connected"
            ? "🟢 Synced"
            : status === "connecting"
              ? "🟡 Connecting..."
              : "🔴 Disconnected"}
        </span>
      </div>

      <div className="stylus-pad-toolbar">
        <div className="stylus-colors">
          {STYLUS_COLORS.map((c) => (
            <button
              key={c}
              type="button"
              className={`stylus-color-dot ${color === c ? "active" : ""}`}
              style={{ backgroundColor: c }}
              onClick={() => setColor(c)}
              aria-label={`Color ${c}`}
            />
          ))}
        </div>
        <div className="stylus-sizes">
          {STYLUS_SIZES.map((s) => (
            <button
              key={s.label}
              type="button"
              className={`stylus-size-btn ${brushSize === s.size ? "active" : ""}`}
              onClick={() => setBrushSize(s.size)}
            >
              {s.label}
            </button>
          ))}
          <button type="button" className="stylus-clear-btn" onClick={handleClear}>
            🗑️ Clear
          </button>
        </div>
      </div>

      <div className="stylus-canvas-wrap">
        <canvas
          ref={canvasRef}
          width={800}
          height={600}
          data-testid="stylus-canvas"
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={handlePointerUp}
        />
      </div>
    </div>
  );
}
