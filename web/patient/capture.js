/* Local, bounded PCM capture only. No network requests or voice recognition here. */
(() => {
  "use strict";
  const TARGET = 16000,
    MAX = 11;
  function wave(parts, sourceRate) {
    const total = parts.reduce((n, a) => n + a.length, 0),
      src = new Float32Array(total);
    let at = 0;
    for (const a of parts) {
      src.set(a, at);
      at += a.length;
    }
    const count = Math.min(MAX * TARGET, Math.floor((total * TARGET) / sourceRate));
    const buf = new ArrayBuffer(44 + 2 * count),
      v = new DataView(buf);
    const str = (off, s) => {
      for (let i = 0; i < s.length; i++) v.setUint8(off + i, s.charCodeAt(i));
    };
    str(0, "RIFF");
    v.setUint32(4, 36 + 2 * count, true);
    str(8, "WAVE");
    str(12, "fmt ");
    v.setUint32(16, 16, true);
    v.setUint16(20, 1, true);
    v.setUint16(22, 1, true);
    v.setUint32(24, TARGET, true);
    v.setUint32(28, TARGET * 2, true);
    v.setUint16(32, 2, true);
    v.setUint16(34, 16, true);
    str(36, "data");
    v.setUint32(40, count * 2, true);
    // Area resampling, averaging the input span rather than dropping samples.
    const ratio = sourceRate / TARGET;
    for (let i = 0; i < count; i++) {
      const start = i * ratio,
        end = Math.min((i + 1) * ratio, total);
      let sum = 0;
      for (let j = Math.floor(start); j < Math.ceil(end); j++) {
        const w = Math.min(end, j + 1) - Math.max(start, j);
        sum += (src[j] || 0) * Math.max(0, w);
      }
      const x = Math.max(-1, Math.min(1, sum / Math.max(end - start, 1e-9)));
      v.setInt16(44 + 2 * i, Math.round(x * (x < 0 ? 32768 : 32767)), true);
    }
    src.fill(0);
    for (const a of parts) a.fill(0);
    return { blob: new Blob([buf], { type: "audio/wav" }), seconds: count / TARGET };
  }
  class Recorder {
    constructor() {
      this.active = null;
      this.generation = 0;
      this.timer = null;
    }
    async start(onLimit, { seconds = MAX, detectSilence = false, keepOpening = false } = {}) {
      const maxSec = Math.max(1, Math.min(MAX, seconds));
      let voiced = 0,
        quiet = 0,
        heard = false,
        armed = !detectSilence || keepOpening;
      this.stop(false);
      const generation = ++this.generation;
      if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext)
        throw new Error("Microphone capture is unavailable here. You can still type.");
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: false,
        },
        video: false,
      });
      if (generation !== this.generation) {
        stream.getTracks().forEach((t) => t.stop());
        throw new DOMException("Cancelled", "AbortError");
      }
      let ctx = null;
      try {
        ctx = new AudioContext();
        const src = ctx.createMediaStreamSource(stream),
          silent = ctx.createGain();
        silent.gain.value = 0;
        const a = { stream, ctx, src, silent, node: null, chunks: [], total: 0, stopped: false };
        this.active = a;
        const accept = (block) => {
          if (a.stopped || generation !== this.generation) return;
          let rms = 0;
          if (detectSilence) {
            for (const x of block) rms += x * x;
            rms = Math.sqrt(rms / Math.max(1, block.length));
            if (keepOpening && a.total < ctx.sampleRate * 0.18 && rms > 0.01)
              a.openingSpeech = true;
          }
          if (detectSilence && !armed) {
            // Require actual quiet at capture start; never invent/pad a clean signal.
            // Retain measured quiet lead-in, dropping speech already underway at activation.
            if (rms > 0.01) {
              for (const old of a.chunks) old.fill(0);
              a.chunks = [];
              a.total = 0;
              return;
            }
            const q = new Float32Array(block);
            a.chunks.push(q);
            a.total += q.length;
            if (a.total >= ctx.sampleRate * 0.18) armed = true;
            return;
          }
          if (
            detectSilence &&
            !heard &&
            rms <= 0.012 &&
            a.total >= ctx.sampleRate * 0.3 &&
            a.chunks.length > 1
          ) {
            const old = a.chunks.shift();
            a.total -= old.length;
            old.fill(0);
          }
          const room = Math.floor(ctx.sampleRate * maxSec) - a.total;
          if (room <= 0) {
            onLimit({ heard, reason: "limit" });
            return;
          }
          const copy = new Float32Array(block.subarray(0, room));
          a.chunks.push(copy);
          a.total += copy.length;
          if (detectSilence) {
            if (rms > 0.012) {
              voiced += copy.length;
              quiet = 0;
              if (voiced >= ctx.sampleRate * 0.12) heard = true;
            } else quiet += copy.length;
            if (heard && quiet >= ctx.sampleRate * (keepOpening ? 0.95 : 0.65)) {
              onLimit({ heard: true, reason: "silence" });
              return;
            }
          }
          if (a.total >= ctx.sampleRate * maxSec) onLimit({ heard, reason: "limit" });
        };
        if (ctx.audioWorklet && typeof AudioWorkletNode !== "undefined") {
          await ctx.audioWorklet.addModule("/audio-worklet.js");
          if (generation !== this.generation) throw new DOMException("Cancelled", "AbortError");
          a.node = new AudioWorkletNode(ctx, "disha-local-sampler", {
            numberOfInputs: 1,
            numberOfOutputs: 1,
            outputChannelCount: [1],
          });
          a.node.port.onmessage = (e) => {
            if (e.data instanceof Float32Array) accept(e.data);
          };
        } else {
          a.node = ctx.createScriptProcessor(2048, 1, 1);
          a.node.onaudioprocess = (e) => accept(e.inputBuffer.getChannelData(0));
        }
        src.connect(a.node);
        a.node.connect(silent);
        silent.connect(ctx.destination);
        await ctx.resume();
        if (generation !== this.generation) throw new DOMException("Cancelled", "AbortError");
        this.timer = setTimeout(() => onLimit({ heard, reason: "limit" }), maxSec * 1000);
      } catch (e) {
        if (generation === this.generation) this.stop(false);
        stream.getTracks().forEach((t) => t.stop());
        if (ctx && ctx.state !== "closed") ctx.close().catch(() => {});
        throw e;
      }
    }
    stop(keep = true) {
      this.generation++;
      clearTimeout(this.timer);
      const a = this.active;
      this.active = null;
      if (!a) return null;
      a.stopped = true;
      a.stream.getTracks().forEach((t) => t.stop());
      if (a.node?.port) {
        a.node.port.onmessage = null;
        a.node.port.close();
      } else if (a.node) {
        a.node.onaudioprocess = null;
      }
      for (const n of [a.src, a.node, a.silent]) {
        try {
          n?.disconnect();
        } catch {
          /* already disconnected */
        }
      }
      const rate = a.ctx.sampleRate;
      a.ctx.close().catch(() => {});
      if (!keep) {
        for (const c of a.chunks) c.fill(0);
        return null;
      }
      return { ...wave(a.chunks, rate), openingSpeech: !!a.openingSpeech };
    }
  }
  window.DishaRecorder = Recorder;
})();
