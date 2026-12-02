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
    // Real-time dual-delay-line pitch shifter (+1.55x / ~+7.6 semitones helium shift)
    // using two 180-deg out-of-phase Hann-windowed delay taps so pitch shifts up smoothly.
    const windowSec = 0.06;
    const pitchRatio = 1.55;
    const minDelay = 0.005;
    const maxSweep = windowSec * (pitchRatio - 1);
    const bufLen = Math.max(128, Math.round(windowSec * ctx.sampleRate));

    const delayBufA = ctx.createBuffer(1, bufLen, ctx.sampleRate);
    const delayBufB = ctx.createBuffer(1, bufLen, ctx.sampleRate);
    const gainBufA = ctx.createBuffer(1, bufLen, ctx.sampleRate);
    const gainBufB = ctx.createBuffer(1, bufLen, ctx.sampleRate);

    const dA = delayBufA.getChannelData(0);
    const dB = delayBufB.getChannelData(0);
    const gA = gainBufA.getChannelData(0);
    const gB = gainBufB.getChannelData(0);

    for (let i = 0; i < bufLen; i++) {
      const phaseA = i / bufLen;
      const phaseB = (phaseA + 0.5) % 1;
      dA[i] = minDelay + (1 - phaseA) * maxSweep;
      dB[i] = minDelay + (1 - phaseB) * maxSweep;
      gA[i] = 0.5 * (1 - Math.cos(2 * Math.PI * phaseA));
      gB[i] = 0.5 * (1 - Math.cos(2 * Math.PI * phaseB));
    }

    const delayA = ctx.createDelay(0.2);
    const delayB = ctx.createDelay(0.2);
    delayA.delayTime.value = 0;
    delayB.delayTime.value = 0;

    const gainA = ctx.createGain();
    const gainB = ctx.createGain();
    gainA.gain.value = 0;
    gainB.gain.value = 0;

    const makeLoopSource = (buffer: AudioBuffer) => {
      const s = ctx.createBufferSource();
      s.buffer = buffer;
      s.loop = true;
      return s;
    };

    const delaySrcA = makeLoopSource(delayBufA);
    const delaySrcB = makeLoopSource(delayBufB);
    const gainSrcA = makeLoopSource(gainBufA);
    const gainSrcB = makeLoopSource(gainBufB);

    const highpass = ctx.createBiquadFilter();
    highpass.type = "highpass";
    highpass.frequency.value = 220;

    const formantBoost = ctx.createBiquadFilter();
    formantBoost.type = "peaking";
    formantBoost.frequency.value = 2800;
    formantBoost.Q.value = 1.4;
    formantBoost.gain.value = 5;

    const outGain = ctx.createGain();
    outGain.gain.value = 1.15;

    source.connect(highpass);
    highpass.connect(delayA);
    highpass.connect(delayB);

    delayA.connect(gainA);
    delayB.connect(gainB);
    gainA.connect(formantBoost);
    gainB.connect(formantBoost);
    formantBoost.connect(outGain);
    outGain.connect(dest);

    delaySrcA.connect(delayA.delayTime);
    delaySrcB.connect(delayB.delayTime);
    gainSrcA.connect(gainA.gain);
    gainSrcB.connect(gainB.gain);

    const startAt = ctx.currentTime + 0.01;
    delaySrcA.start(startAt);
    delaySrcB.start(startAt);
    gainSrcA.start(startAt);
    gainSrcB.start(startAt);
    stoppers.push(
      () => delaySrcA.stop(),
      () => delaySrcB.stop(),
      () => gainSrcA.stop(),
      () => gainSrcB.stop()
    );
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
    // Crunchy bullhorn: tight 650-2600Hz band + nasal 1400Hz horn resonance
    // + high pre-gain hard overdrive + subtle 18ms metallic horn slapback.
    const highpass = ctx.createBiquadFilter();
    highpass.type = "highpass";
    highpass.frequency.value = 650;

    const lowpass = ctx.createBiquadFilter();
    lowpass.type = "lowpass";
    lowpass.frequency.value = 2600;

    const hornPeak = ctx.createBiquadFilter();
    hornPeak.type = "peaking";
    hornPeak.frequency.value = 1400;
    hornPeak.Q.value = 2.6;
    hornPeak.gain.value = 14;

    const preGain = ctx.createGain();
    preGain.gain.value = 6.0;

    const shaper = ctx.createWaveShaper();
    const curve = new Float32Array(256);
    for (let i = 0; i < 256; i++) {
      const x = (i * 2) / 256 - 1;
      curve[i] = Math.tanh(4.5 * x) * 0.85;
    }
    shaper.curve = curve;

    const slapDelay = ctx.createDelay(0.1);
    slapDelay.delayTime.value = 0.018;
    const slapGain = ctx.createGain();
    slapGain.gain.value = 0.25;

    const outGain = ctx.createGain();
    outGain.gain.value = 0.5;

    source.connect(highpass);
    highpass.connect(lowpass);
    lowpass.connect(hornPeak);
    hornPeak.connect(preGain);
    preGain.connect(shaper);
    shaper.connect(outGain);
    shaper.connect(slapDelay);
    slapDelay.connect(slapGain);
    slapGain.connect(outGain);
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
