class DishaSampler extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buf = new Float32Array(2048);
    this.used = 0;
  }
  process(inputs) {
    const mono = inputs[0]?.[0];
    if (!mono) return true;
    for (let i = 0; i < mono.length; i++) {
      this.buf[this.used++] = mono[i];
      if (this.used === this.buf.length) {
        const out = this.buf;
        this.port.postMessage(out, [out.buffer]);
        this.buf = new Float32Array(2048);
        this.used = 0;
      }
    }
    return true;
  }
}
registerProcessor("disha-local-sampler", DishaSampler);
