/**
 * Microphone capture for composer voice input. Opens the mic only while
 * recording, resamples to 16 kHz in the AudioContext, and hands every
 * finished phrase (cut at a pause by PhraseSegmenter) to `onPhrase` as a
 * WAV blob. `onLevel` feeds the waveform strip about 20 times a second.
 */
import { chosenMicrophone } from "./microphone-choice";
import { reportDictating, reportDictationEnded } from "./microphone-use";
import { PhraseSegmenter, encodeWav } from "./segmenter";

const SAMPLE_RATE = 16_000;
const FRAME = 1024; // 64 ms at 16 kHz
/** The time between two `onLevel` calls. */
export const FRAME_MS = (FRAME / SAMPLE_RATE) * 1000;

export interface RecorderCallbacks {
  onLevel(level: number, speaking: boolean): void;
  onPhrase(wav: Blob): void;
  /** The microphone was unplugged or its permission withdrawn. */
  onEnded?(): void;
}

export class VoiceRecorder {
  private stream: MediaStream | null = null;
  private context: AudioContext | null = null;
  private processor: ScriptProcessorNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private segmenter: PhraseSegmenter | null = null;
  private restarted = false;

  private readonly callbacks: RecorderCallbacks;
  private readonly deviceId?: string;
  private readonly dictates: boolean;

  /** `deviceId` picks an input other than the one of Settings → Voice. `dictates`: what is said is written
   *  down, so nothing else in any window listens or reads aloud meanwhile (microphone-use.ts). */
  constructor(callbacks: RecorderCallbacks, deviceId?: string, dictates = false) {
    this.callbacks = callbacks;
    this.deviceId = deviceId;
    this.dictates = dictates;
  }

  async start(): Promise<void> {
    // Absent on a page without a secure address.
    if (!navigator.mediaDevices?.getUserMedia) throw new DOMException("no microphone for this page", "SecurityError");
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1, echoCancellation: true, noiseSuppression: true,
        ...(this.deviceId ? { deviceId: { exact: this.deviceId } } : chosenMicrophone()),
      },
    });
    if (this.dictates) reportDictating();
    const { onEnded } = this.callbacks;
    if (onEnded) for (const track of this.stream.getAudioTracks()) track.addEventListener("ended", () => { if (this.stream) onEnded(); });
    this.context = new AudioContext({ sampleRate: SAMPLE_RATE });
    this.segmenter = new PhraseSegmenter({ sampleRate: this.context.sampleRate });
    this.source = this.context.createMediaStreamSource(this.stream);
    // ScriptProcessor rather than an AudioWorklet: a worklet needs a
    // separately served module, and one 64 ms frame callback is cheap.
    this.processor = this.context.createScriptProcessor(FRAME, 1, 1);
    this.processor.onaudioprocess = (event) => {
      if (this.dictates) reportDictating();
      const frame = new Float32Array(event.inputBuffer.getChannelData(0));
      const result = this.segmenter!.push(frame);
      this.restarted = false;
      this.callbacks.onLevel(result.level, result.speaking);
      // A phrase that ended in this frame is dropped by a restart too.
      if (result.phrase && !this.restarted) this.emit(result.phrase);
    };
    this.source.connect(this.processor);
    this.processor.connect(this.context.destination);
    // Safari starts a context suspended once the permission question took the
    // press with it, and interrupts it for a phone call; neither delivers frames.
    const context = this.context;
    const run = () => {
      if (context === this.context && context.state !== "running") void context.resume?.()?.catch(() => {});
    };
    context.onstatechange = run;
    run();
  }

  /** Drop what was heard except for the last `keepMs`, and go on listening. */
  restart(keepMs = 0): void {
    this.segmenter?.restart(keepMs);
    this.restarted = true;
  }

  /** Stop and transcribe what was said since the last pause. */
  stop(): void {
    const rest = this.segmenter?.flush();
    if (rest) this.emit(rest);
    this.release();
  }

  /** Stop and drop the phrase in progress. */
  cancel(): void {
    this.release();
  }

  private emit(samples: Float32Array) {
    const rate = this.context?.sampleRate ?? SAMPLE_RATE;
    this.callbacks.onPhrase(new Blob([encodeWav(samples, rate)], { type: "audio/wav" }));
  }

  private release() {
    if (this.dictates && this.stream) reportDictationEnded();
    if (this.processor) this.processor.onaudioprocess = null;
    this.source?.disconnect();
    this.processor?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
    void this.context?.close().catch(() => {});
    this.stream = null;
    this.context = null;
    this.processor = null;
    this.source = null;
    this.segmenter = null;
  }
}
