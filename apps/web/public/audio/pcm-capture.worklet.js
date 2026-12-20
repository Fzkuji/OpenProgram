/**
 * Same-origin AudioWorkletProcessor that captures mono microphone input as
 * 40 ms little-endian PCM16 binary chunks and RMS audio levels.
 *
 * Loaded from `/audio/pcm-capture.worklet.js` to stay within `script-src 'self'`.
 */
class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = (options && options.processorOptions) || {};
    const rate = typeof opts.sampleRate === "number" && opts.sampleRate > 0 ? opts.sampleRate : sampleRate;
    const chunkMs = typeof opts.chunkMs === "number" && opts.chunkMs > 0 ? opts.chunkMs : 40;
    this._chunkSamples = Math.max(1, Math.round((rate * chunkMs) / 1000));
    this._buffer = new Int16Array(this._chunkSamples);
    this._offset = 0;
    this._sumSq = 0;
  }

  process(inputs) {
    const input = inputs && inputs[0];
    const channel = input && input[0];
    if (!channel || channel.length === 0) {
      return true;
    }
    for (let i = 0; i < channel.length; i += 1) {
      let s = channel[i];
      if (s > 1) s = 1;
      else if (s < -1) s = -1;
      this._sumSq += s * s;
      this._buffer[this._offset] = s < 0 ? Math.round(s * 0x8000) : Math.round(s * 0x7fff);
      this._offset += 1;
      if (this._offset >= this._chunkSamples) {
        const level = Math.sqrt(this._sumSq / this._chunkSamples);
        const out = this._buffer;
        this._buffer = new Int16Array(this._chunkSamples);
        this._offset = 0;
        this._sumSq = 0;
        this.port.postMessage({ pcm: out.buffer, level }, [out.buffer]);
      }
    }
    return true;
  }
}

registerProcessor("pcm-capture-processor", PcmCaptureProcessor);
