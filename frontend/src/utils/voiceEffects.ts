// ---------------------------------------------------------------------------
// Real-Time Web Audio Voice Changer & Room Soundboard Synthesizer
// Zero external audio assets — all processing & soundboard SFX are native Web Audio.
// ---------------------------------------------------------------------------

export type VoiceEffectType = "normal" | "chipmunk" | "robot" | "megaphone";
export type SoundboardSound = "drumroll" | "buzzer" | "rimshot" | "airhorn";

export interface ProcessedMicHandle {
  stream: MediaStream;
  cleanup: () => void;
}

/**
 * Process a raw microphone MediaStream through Web Audio API nodes.
 * Returns a clean output MediaStream ready for RTCPeerConnection.
 */
export function createProcessedMicStream(
  rawStream: MediaStream,
  effect: VoiceEffectType
): ProcessedMicHandle {
  if (effect === "normal" || typeof AudioContext === "undefined") {
    return { stream: rawStream, cleanup: () => {} };
  }

  const AudioCtx =
    window.AudioContext ||
    (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!AudioCtx) {
    return { stream: rawStream, cleanup: () => {} };
  }

  const ctx = new AudioCtx();
  const source = ctx.createMediaStreamSource(rawStream);
  const dest = ctx.createMediaStreamDestination();
  const stoppers: Array<() => void> = [];

  if (effect === "chipmunk") {
    // High-pass + bright nasal formant boost + subtle fast FM shimmer
    const highpass = ctx.createBiquadFilter();
    highpass.type = "highpass";
    highpass.frequency.value = 340;

    const peak = ctx.createBiquadFilter();
    peak.type = "peaking";
    peak.frequency.value = 2600;
    peak.Q.value = 2.0;
    peak.gain.value = 12;

    const osc = ctx.createOscillator();
    osc.type = "sine";
    osc.frequency.value = 420;
    const modGain = ctx.createGain();
    modGain.gain.value = 0.28;

    const carrierGain = ctx.createGain();
    carrierGain.gain.value = 1.1;

    osc.connect(modGain);
    modGain.connect(carrierGain.gain);
    source.connect(highpass);
    highpass.connect(peak);
    peak.connect(carrierGain);
    carrierGain.connect(dest);
    osc.start();
    stoppers.push(() => osc.stop());
  } else if (effect === "robot") {
    // Classic 55Hz sawtooth ring-modulation + midrange bandpass
    const bandpass = ctx.createBiquadFilter();
    bandpass.type = "bandpass";
    bandpass.frequency.value = 950;
    bandpass.Q.value = 1.4;

    const osc = ctx.createOscillator();
    osc.type = "sawtooth";
    osc.frequency.value = 55;

    const ringMod = ctx.createGain();
    ringMod.gain.value = 0;

    const dryMix = ctx.createGain();
    dryMix.gain.value = 0.35;

    osc.connect(ringMod.gain);
    source.connect(bandpass);
    bandpass.connect(ringMod);
    bandpass.connect(dryMix);
    ringMod.connect(dest);
    dryMix.connect(dest);
    osc.start();
    stoppers.push(() => osc.stop());
  } else if (effect === "megaphone") {
    // Telephone/megaphone bandpass + soft overdrive waveshaper
    const bandpass = ctx.createBiquadFilter();
    bandpass.type = "bandpass";
    bandpass.frequency.value = 1250;
    bandpass.Q.value = 1.8;

    const shaper = ctx.createWaveShaper();
    const curve = new Float32Array(256);
    for (let i = 0; i < 256; i++) {
      const x = (i * 2) / 256 - 1;
      curve[i] = ((3 + 18) * x * 20 * (Math.PI / 180)) / (Math.PI + 18 * Math.abs(x));
    }
    shaper.curve = curve;

    const outGain = ctx.createGain();
    outGain.gain.value = 1.25;

    source.connect(bandpass);
    bandpass.connect(shaper);
    shaper.connect(outGain);
    outGain.connect(dest);
  }

  return {
    stream: dest.stream,
    cleanup: () => {
      stoppers.forEach((fn) => {
        try {
          fn();
        } catch {
          /* ignore */
        }
      });
      void ctx.close().catch(() => {});
    },
  };
}

/** Synthesize and play a room soundboard effect locally using Web Audio API. */
export function playSoundboardEffect(sound: SoundboardSound): void {
  if (typeof window === "undefined") return;
  const AudioCtx =
    window.AudioContext ||
    (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!AudioCtx) return;

  try {
    const ctx = new AudioCtx();
    const now = ctx.currentTime;

    if (sound === "buzzer") {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sawtooth";
      osc.frequency.setValueAtTime(110, now);
      osc.frequency.linearRampToValueAtTime(88, now + 0.45);
      gain.gain.setValueAtTime(0.22, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.48);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.5);
      setTimeout(() => void ctx.close().catch(() => {}), 650);
    } else if (sound === "airhorn") {
      const freqs = [370, 466, 554];
      freqs.forEach((f) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sawtooth";
        osc.frequency.setValueAtTime(f, now);
        osc.frequency.exponentialRampToValueAtTime(f * 0.94, now + 0.55);
        gain.gain.setValueAtTime(0.1, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.6);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now);
        osc.stop(now + 0.62);
      });
      setTimeout(() => void ctx.close().catch(() => {}), 750);
    } else if (sound === "drumroll") {
      for (let i = 0; i < 12; i++) {
        const t = now + i * 0.065;
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "triangle";
        osc.frequency.setValueAtTime(140 + i * 6, t);
        gain.gain.setValueAtTime(0.14 + i * 0.01, t);
        gain.gain.exponentialRampToValueAtTime(0.001, t + 0.055);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(t);
        osc.stop(t + 0.06);
      }
      setTimeout(() => void ctx.close().catch(() => {}), 950);
    } else if (sound === "rimshot") {
      // Ba-dum-tss!
      const hits = [
        { t: 0, f: 180, dur: 0.09 },
        { t: 0.14, f: 140, dur: 0.09 },
        { t: 0.28, f: 680, dur: 0.25 },
      ];
      hits.forEach(({ t, f, dur }) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = f > 400 ? "square" : "triangle";
        osc.frequency.setValueAtTime(f, now + t);
        gain.gain.setValueAtTime(0.18, now + t);
        gain.gain.exponentialRampToValueAtTime(0.001, now + t + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + t);
        osc.stop(now + t + dur + 0.02);
      });
      setTimeout(() => void ctx.close().catch(() => {}), 700);
    }
  } catch {
    /* ignore audio errors */
  }
}
