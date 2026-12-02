import { useState } from "react";
import { useWebSocket } from "../hooks/useWebSocket";
import type { SoundboardSound } from "../utils/voiceEffects";

const SOUNDBOARD_ITEMS: Array<{ id: SoundboardSound; emoji: string; label: string }> = [
  { id: "drumroll", emoji: "🥁", label: "Drumroll" },
  { id: "rimshot", emoji: "✨", label: "Rimshot" },
  { id: "buzzer", emoji: "🚨", label: "Buzzer" },
  { id: "airhorn", emoji: "📣", label: "Airhorn" },
];

export function SoundboardBar() {
  const { send } = useWebSocket();
  const [cooldown, setCooldown] = useState(false);

  const handleTrigger = (sound: SoundboardSound) => {
    if (cooldown) return;
    send("soundboard", { sound });
    setCooldown(true);
    setTimeout(() => setCooldown(false), 1200);
  };

  return (
    <div className="soundboard-bar" data-testid="soundboard-bar" title="Room Soundboard">
      {SOUNDBOARD_ITEMS.map((item) => (
        <button
          key={item.id}
          type="button"
          className="soundboard-btn"
          data-testid={`soundboard-${item.id}`}
          onClick={() => handleTrigger(item.id)}
          disabled={cooldown}
          title={`Play ${item.label} for everyone`}
        >
          {item.emoji} {item.label}
        </button>
      ))}
    </div>
  );
}
