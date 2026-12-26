/**
 * Full-duplex Web Audio controller for Live Control realtime voice sessions.
 *
 * Captures 40 ms PCM16 chunks via a same-origin AudioWorklet directly at the
 * session's `inputRate` (with browser echo cancellation & noise suppression)
 * and plays model PCM16 output at `outputRate` with exact heard-duration
 * accounting for barge-in truncation (`conversation.item.truncate`).
 */
import { chosenMicrophone } from "../voice/microphone-choice.ts";
import { dictating } from "../voice/microphone-use.ts";

export const WORKLET_URL = "/audio/pcm-capture.worklet.js";
const WORKLET_PROCESSOR_NAME = "pcm-capture-processor";

export interface DuplexAudioStartOptions {
  inputRate: number;
  outputRate: number;
  onChunk: (pcm: ArrayBuffer) => void;
  onLevel: (level: number) => void;
  onDeviceError?: (reason: string) => void;
  stream?: MediaStream;
  workletUrl?: string;
}

export interface FlushedPlayback {
  itemId: string;
  playedMs: number;
}

interface PlaybackSegment {
  itemId: string;
  startTime: number;
  endTime: number;
  source: AudioBufferSourceNode;
}

interface AudioContextCtor {
  new (options?: AudioContextOptions): AudioContext;
}

interface AudioWorkletNodeCtor {
  new (context: BaseAudioContext, name: string, options?: AudioWorkletNodeOptions): AudioWorkletNode;
}

interface MediaDeviceInfoLike {
  kind?: string;
  deviceId?: string;
  groupId?: string;
  label?: string;
}

interface MediaDevicesLike {
  getUserMedia(constraints: MediaStreamConstraints): Promise<MediaStream>;
  enumerateDevices?: () => Promise<ReadonlyArray<MediaDeviceInfoLike>>;
  addEventListener?: (type: string, listener: EventListenerOrEventListenerObject) => void;
  removeEventListener?: (type: string, listener: EventListenerOrEventListenerObject) => void;
}

export interface DuplexAudioDeps {
  AudioContext?: AudioContextCtor;
  AudioWorkletNode?: AudioWorkletNodeCtor;
  mediaDevices?: MediaDevicesLike;
}

export function buildMicConstraints(inputRate: number): MediaStreamConstraints {
  return {
    audio: {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
      channelCount: 1,
      sampleRate: { ideal: inputRate },
      ...chosenMicrophone(),
    },
    video: false,
  };
}

export function decodePcm16Base64(b64: string): ArrayBuffer {
  if (!b64) return new ArrayBuffer(0);
  if (typeof globalThis.atob === "function") {
    const bin = globalThis.atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) {
      bytes[i] = bin.charCodeAt(i);
    }
    return bytes.buffer;
  }
  const buf = Buffer.from(b64, "base64");
  return buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
}

/**
 * Decide whether an incoming SSE `session.stopped` event should tear down the
 * active microphone/duplex controller. Returns false for stale SSE streams and
 * for sessions being intentionally stopped while upgrading to realtime voice.
 */
export function shouldStopMicOnSessionStopped(opts: {
  eventSessionId: string;
  activeSessionId: string | null;
  replacingSessionId: string | null;
  isCurrentSource: boolean;
}): boolean {
  if (!opts.isCurrentSource) return false;
  if (opts.replacingSessionId && opts.replacingSessionId === opts.eventSessionId) return false;
  if (opts.activeSessionId && opts.activeSessionId !== opts.eventSessionId) return false;
  return true;
}

function errorMessage(err: unknown, fallback: string): string {
  if (err instanceof Error && err.message) return err.message;
  if (typeof err === "string" && err.trim()) return err.trim();
  return fallback;
}

export class DuplexAudio {
  private readonly deps: DuplexAudioDeps;
  private inputCtx: AudioContext | null = null;
  private outputCtx: AudioContext | null = null;
  private stream: MediaStream | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private workletNode: AudioWorkletNode | null = null;
  private outputRate = 24000;
  private inputRate = 24000;
  private nextPlayTime = 0;
  private segments: PlaybackSegment[] = [];
  private completedSecByItem = new Map<string, number>();
  private truncatedItems = new Set<string>();
  private lastPlayedItemId: string | null = null;
  private lastDefaultInputSig: string | null = null;
  private active = false;
  private reopening = false;
  private onDeviceError: ((reason: string) => void) | null = null;
  private trackEndedHandler: (() => void) | null = null;
  private deviceChangeHandler: (() => void) | null = null;

  constructor(deps: DuplexAudioDeps = {}) {
    this.deps = deps;
  }

  private getMediaDevices(): MediaDevicesLike {
    const md = this.deps.mediaDevices ?? (typeof navigator !== "undefined" ? navigator.mediaDevices : undefined);
    if (!md || typeof md.getUserMedia !== "function") {
      throw new Error("Microphone capture is not supported in this browser.");
    }
    return md;
  }

  private getAudioContextCtor(): AudioContextCtor {
    const ctor = this.deps.AudioContext ?? (globalThis as unknown as { AudioContext?: AudioContextCtor }).AudioContext;
    if (!ctor) {
      throw new Error("Web Audio API is unavailable.");
    }
    return ctor;
  }

  private getAudioWorkletNodeCtor(): AudioWorkletNodeCtor {
    const ctor =
      this.deps.AudioWorkletNode ??
      (globalThis as unknown as { AudioWorkletNode?: AudioWorkletNodeCtor }).AudioWorkletNode;
    if (!ctor) {
      throw new Error("AudioWorkletNode is unavailable.");
    }
    return ctor;
  }

  async start(opts: DuplexAudioStartOptions): Promise<void> {
    this.stop();
    const inputRate = opts.inputRate > 0 ? opts.inputRate : 24000;
    const outputRate = opts.outputRate > 0 ? opts.outputRate : 24000;
    this.inputRate = inputRate;
    this.outputRate = outputRate;
    this.onDeviceError = opts.onDeviceError ?? null;

    const mediaDevices = this.getMediaDevices();
    const AudioCtx = this.getAudioContextCtor();
    const WorkletNode = this.getAudioWorkletNodeCtor();

    const stream = opts.stream ?? (await mediaDevices.getUserMedia(buildMicConstraints(inputRate)));
    let inputCtx: AudioContext | null = null;
    let outputCtx: AudioContext | null = null;
    try {
      inputCtx = new AudioCtx({ sampleRate: inputRate });
      outputCtx = new AudioCtx({ sampleRate: outputRate });
      if (inputCtx.state === "suspended") await inputCtx.resume();
      if (outputCtx.state === "suspended") await outputCtx.resume();

      const workletUrl = opts.workletUrl ?? WORKLET_URL;
      await inputCtx.audioWorklet.addModule(workletUrl);

      const workletNode = new WorkletNode(inputCtx, WORKLET_PROCESSOR_NAME, {
        numberOfInputs: 1,
        numberOfOutputs: 0,
        channelCount: 1,
        processorOptions: { sampleRate: inputRate, chunkMs: 40 },
      });
      workletNode.port.onmessage = (event: MessageEvent) => {
        if (!this.active) return;
        const payload = event.data as { pcm?: ArrayBuffer; level?: number } | null;
        if (!payload) return;
        if (typeof payload.level === "number") {
          opts.onLevel(payload.level);
        }
        if (payload.pcm instanceof ArrayBuffer && payload.pcm.byteLength > 0) {
          opts.onChunk(payload.pcm);
        }
      };

      const sourceNode = inputCtx.createMediaStreamSource(stream);
      sourceNode.connect(workletNode);

      this.stream = stream;
      this.inputCtx = inputCtx;
      this.outputCtx = outputCtx;
      this.sourceNode = sourceNode;
      this.workletNode = workletNode;
      this.active = true;
      this.bindDeviceWatchers(stream, mediaDevices);
    } catch (err) {
      for (const track of stream.getTracks()) {
        try {
          track.stop();
        } catch {
          // ignore
        }
      }
      if (inputCtx) void inputCtx.close().catch(() => {});
      if (outputCtx) void outputCtx.close().catch(() => {});
      throw err;
    }
  }

  private async readDefaultInputSignature(mediaDevices: MediaDevicesLike): Promise<string | null> {
    if (typeof mediaDevices.enumerateDevices !== "function") return null;
    try {
      const devices = await mediaDevices.enumerateDevices();
      const inputs = devices.filter((d) => d.kind === "audioinput");
      if (inputs.length === 0) return "";
      const def = inputs.find((d) => d.deviceId === "default") ?? inputs[0];
      return `${def.deviceId ?? ""}|${def.groupId ?? ""}|${def.label ?? ""}`;
    } catch {
      return null;
    }
  }

  private bindDeviceWatchers(stream: MediaStream, mediaDevices: MediaDevicesLike): void {
    const onDisconnect = () => {
      if (!this.active || this.reopening) return;
      void this.reopenInputOnce();
    };
    this.trackEndedHandler = onDisconnect;
    for (const track of stream.getAudioTracks()) {
      track.addEventListener?.("ended", onDisconnect);
    }
    if (typeof mediaDevices.enumerateDevices === "function") {
      void this.readDefaultInputSignature(mediaDevices).then((sig) => {
        if (this.active && sig !== null) {
          this.lastDefaultInputSig = sig;
        }
      });
    }
    if (typeof mediaDevices.addEventListener === "function") {
      this.deviceChangeHandler = () => {
        if (!this.active || this.reopening) return;
        const tracks = this.stream?.getAudioTracks() ?? [];
        const ended = tracks.length === 0 || tracks.some((t) => t.readyState === "ended");
        if (ended) {
          void this.reopenInputOnce();
          return;
        }
        if (typeof mediaDevices.enumerateDevices === "function") {
          void this.readDefaultInputSignature(mediaDevices).then((nextSig) => {
            if (!this.active || this.reopening) return;
            if (nextSig === null || this.lastDefaultInputSig === null || nextSig !== this.lastDefaultInputSig) {
              this.lastDefaultInputSig = nextSig;
              void this.reopenInputOnce();
            }
          });
          return;
        }
        void this.reopenInputOnce();
      };
      mediaDevices.addEventListener("devicechange", this.deviceChangeHandler);
    }
  }

  private async reopenInputOnce(): Promise<void> {
    if (!this.active || this.reopening || !this.inputCtx || !this.workletNode) return;
    this.reopening = true;
    try {
      const mediaDevices = this.getMediaDevices();
      const nextStream = await mediaDevices.getUserMedia(buildMicConstraints(this.inputRate));
      if (!this.active || !this.inputCtx || !this.workletNode) {
        for (const t of nextStream.getTracks()) t.stop();
        return;
      }
      this.detachStream(this.stream);
      try {
        this.sourceNode?.disconnect();
      } catch {
        // ignore
      }
      const nextSource = this.inputCtx.createMediaStreamSource(nextStream);
      nextSource.connect(this.workletNode);
      this.stream = nextStream;
      this.sourceNode = nextSource;
      if (this.trackEndedHandler) {
        for (const track of nextStream.getAudioTracks()) {
          track.addEventListener?.("ended", this.trackEndedHandler);
        }
      }
      const nextSig = await this.readDefaultInputSignature(mediaDevices);
      if (this.active && nextSig !== null) {
        this.lastDefaultInputSig = nextSig;
      }
    } catch (err) {
      const cb = this.onDeviceError;
      this.stop();
      // one language: liveVoiceErrorText (live-control-text.ts) recognises it and says it in both
      cb?.(errorMessage(err, "Audio input device disconnected and could not be reopened."));
    } finally {
      this.reopening = false;
    }
  }

  private detachStream(stream: MediaStream | null): void {
    if (!stream) return;
    for (const track of stream.getTracks()) {
      if (this.trackEndedHandler) {
        track.removeEventListener?.("ended", this.trackEndedHandler);
      }
      try {
        track.stop();
      } catch {
        // ignore
      }
    }
  }

  play(itemId: string, pcm16: ArrayBuffer): void {
    if (!this.active || !this.outputCtx) return;
    if (itemId && this.truncatedItems.has(itemId)) return;
    const sampleCount = Math.floor(pcm16.byteLength / 2);
    if (sampleCount <= 0) return;
    if (itemId) {
      this.lastPlayedItemId = itemId;
    }

    const samples = new Int16Array(pcm16, 0, sampleCount);
    const buffer = this.outputCtx.createBuffer(1, sampleCount, this.outputRate);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < sampleCount; i += 1) {
      channel[i] = samples[i] / 0x8000;
    }

    const now = this.outputCtx.currentTime;
    const startTime = Math.max(now, this.nextPlayTime);
    const duration = sampleCount / this.outputRate;
    const endTime = startTime + duration;
    this.nextPlayTime = endTime;

    const source = this.outputCtx.createBufferSource();
    source.buffer = buffer;
    source.connect(this.outputCtx.destination);
    const seg: PlaybackSegment = { itemId, startTime, endTime, source };
    this.segments.push(seg);
    source.onended = () => {
      const idx = this.segments.indexOf(seg);
      if (idx !== -1) {
        this.segments.splice(idx, 1);
      }
      if (seg.itemId) {
        const prev = this.completedSecByItem.get(seg.itemId) ?? 0;
        this.completedSecByItem.set(seg.itemId, prev + (seg.endTime - seg.startTime));
      }
      try {
        source.disconnect();
      } catch {
        // ignore
      }
    };
    source.start(startTime);
  }

  flush(): FlushedPlayback | null {
    if (!this.outputCtx) {
      this.nextPlayTime = 0;
      this.lastPlayedItemId = null;
      return null;
    }
    if (this.segments.length === 0) {
      this.nextPlayTime = 0;
      const fallbackItemId = this.lastPlayedItemId ?? "";
      this.lastPlayedItemId = null;
      if (!fallbackItemId || this.truncatedItems.has(fallbackItemId)) {
        return null;
      }
      const playedSec = this.completedSecByItem.get(fallbackItemId) ?? 0;
      this.completedSecByItem.delete(fallbackItemId);
      this.truncatedItems.add(fallbackItemId);
      return {
        itemId: fallbackItemId,
        playedMs: Math.max(0, Math.round(playedSec * 1000)),
      };
    }
    const now = this.outputCtx.currentTime;
    // Choose the item currently playing (or next in queue if playback has not yet crossed startTime).
    let targetItemId = "";
    for (const seg of this.segments) {
      if (seg.endTime > now) {
        targetItemId = seg.itemId;
        break;
      }
    }
    if (!targetItemId) {
      targetItemId = this.segments[this.segments.length - 1]?.itemId ?? "";
    }

    let playedSec = targetItemId ? (this.completedSecByItem.get(targetItemId) ?? 0) : 0;
    for (const seg of this.segments) {
      if (seg.itemId === targetItemId) {
        // Count ONLY the portion that has genuinely played (<= now), never queued future audio.
        const played = Math.max(0, Math.min(now, seg.endTime) - seg.startTime);
        playedSec += played;
      }
      seg.source.onended = null;
      try {
        seg.source.stop();
      } catch {
        // ignore already-stopped sources
      }
      try {
        seg.source.disconnect();
      } catch {
        // ignore
      }
    }

    this.segments = [];
    this.nextPlayTime = 0;
    this.lastPlayedItemId = null;
    if (targetItemId) {
      this.completedSecByItem.delete(targetItemId);
      this.truncatedItems.add(targetItemId);
    }

    if (!targetItemId) {
      return null;
    }
    return {
      itemId: targetItemId,
      playedMs: Math.max(0, Math.round(playedSec * 1000)),
    };
  }

  stop(): void {
    this.active = false;
    this.reopening = false;
    const mediaDevices = this.deps.mediaDevices ?? (typeof navigator !== "undefined" ? navigator.mediaDevices : undefined);
    if (this.deviceChangeHandler && mediaDevices && typeof mediaDevices.removeEventListener === "function") {
      mediaDevices.removeEventListener("devicechange", this.deviceChangeHandler);
    }
    this.deviceChangeHandler = null;

    this.detachStream(this.stream);
    this.stream = null;
    this.trackEndedHandler = null;

    if (this.workletNode) {
      this.workletNode.port.onmessage = null;
      try {
        this.workletNode.disconnect();
      } catch {
        // ignore
      }
      this.workletNode = null;
    }
    if (this.sourceNode) {
      try {
        this.sourceNode.disconnect();
      } catch {
        // ignore
      }
      this.sourceNode = null;
    }
    for (const seg of this.segments) {
      seg.source.onended = null;
      try {
        seg.source.stop();
      } catch {
        // ignore
      }
      try {
        seg.source.disconnect();
      } catch {
        // ignore
      }
    }
    this.segments = [];
    this.completedSecByItem.clear();
    this.truncatedItems.clear();
    this.lastPlayedItemId = null;
    this.lastDefaultInputSig = null;
    this.nextPlayTime = 0;

    if (this.inputCtx) {
      const ctx = this.inputCtx;
      this.inputCtx = null;
      void ctx.close().catch(() => {});
    }
    if (this.outputCtx) {
      const ctx = this.outputCtx;
      this.outputCtx = null;
      void ctx.close().catch(() => {});
    }
    this.onDeviceError = null;
  }
}

export interface DuplexSessionSnapshot {
  id: string;
  state: string;
  mode: string;
  transport?: string;
  drive_consent?: boolean;
  realtime_model?: string | null;
  /** The voice connection has failed for good: the session hears nothing more. */
  reconnectable?: boolean;
  audio?: {
    input_rate?: number;
    output_rate?: number;
  };
}

export interface WebSocketLike {
  readyState: number;
  binaryType: string;
  onopen: ((ev?: unknown) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  onerror: ((ev?: unknown) => void) | null;
  onclose: ((ev?: unknown) => void) | null;
  send(data: string | ArrayBuffer): void;
  close(): void;
}

export interface DuplexVoiceControllerDeps {
  audioDeps?: DuplexAudioDeps;
  createWebSocket?: (url: string) => WebSocketLike;
  stopSession: (sessionId: string) => Promise<void>;
  startRealtimeSession: (opts: {
    mode: string;
    driveConsent: boolean;
    realtimeModel: string;
  }) => Promise<DuplexSessionSnapshot>;
}

export interface DuplexVoiceStartArgs {
  currentSnapshot: DuplexSessionSnapshot | null;
  realtimeModel: string;
  wsUrlForSession: (sessionId: string) => string;
  onLevel: (level: number) => void;
  onSession: (snapshot: DuplexSessionSnapshot) => void;
  onError?: (reason: string) => void;
  onClose?: () => void;
}

const WS_OPEN = 1;
/** One language: liveVoiceErrorText (live-control-text.ts) compares it and says it in both. */
export const VOICE_ENDED = "Realtime voice connection error.";

/**
 * Orchestrates the exact D4 mic-click order:
 * 1. Request microphone permission first (no session churn or WS on denial).
 * 2. If the current session is not realtime (or uses a different realtime model, or has lost its voice connection),
 *    stop it and start a new `transport: "realtime"` session keeping the same mode.
 * 3. Connect `/ws/live-control/{id}` (handling ONLY audio + `realtime.barge_in`
 *    so SSE stays the single source of truth for state & steps).
 * 4. Start DuplexAudio at the snapshot's `audio.input_rate` / `audio.output_rate`.
 */
export class DuplexVoiceController {
  private readonly deps: DuplexVoiceControllerDeps;
  private audio: DuplexAudio | null = null;
  private ws: WebSocketLike | null = null;
  private _active = false;
  private startGen = 0;

  constructor(deps: DuplexVoiceControllerDeps) {
    this.deps = deps;
  }

  get active(): boolean {
    return this._active;
  }

  private getMediaDevices(): MediaDevicesLike {
    const md =
      this.deps.audioDeps?.mediaDevices ?? (typeof navigator !== "undefined" ? navigator.mediaDevices : undefined);
    if (!md || typeof md.getUserMedia !== "function") {
      throw new Error("Microphone capture is not supported in this browser.");
    }
    return md;
  }

  async start(args: DuplexVoiceStartArgs): Promise<DuplexSessionSnapshot> {
    this.stop();
    const gen = this.startGen;
    const assertNotCancelled = () => {
      if (gen !== this.startGen) {
        throw new Error("Voice startup cancelled.");
      }
    };
    const initialInputRate = args.realtimeModel.toLowerCase().includes("gemini") ? 16000 : 24000;
    // Step 1: Acquire microphone permission BEFORE stopping/creating any session or opening WS.
    const stream = await this.getMediaDevices().getUserMedia(buildMicConstraints(initialInputRate));

    let ws: WebSocketLike | null = null;
    const audio = new DuplexAudio(this.deps.audioDeps);
    try {
      assertNotCancelled();
      // Step 2: Ensure a realtime session with the requested model and unchanged mode.
      const existing = args.currentSnapshot;
      const needsUpgrade =
        !existing ||
        existing.state === "stopped" ||
        existing.transport !== "realtime" ||
        (Boolean(args.realtimeModel) && Boolean(existing.realtime_model) && existing.realtime_model !== args.realtimeModel);

      let snap: DuplexSessionSnapshot;
      if (needsUpgrade || !existing) {
        const mode = existing?.mode || "dry-run";
        const driveConsent = Boolean(existing?.drive_consent);
        if (existing && existing.state !== "stopped") {
          await this.deps.stopSession(existing.id);
          assertNotCancelled();
        }
        snap = await this.deps.startRealtimeSession({
          mode,
          driveConsent,
          realtimeModel: args.realtimeModel,
        });
        assertNotCancelled();
        args.onSession(snap);
      } else {
        snap = existing;
      }

      const inputRate = snap.audio?.input_rate && snap.audio.input_rate > 0 ? snap.audio.input_rate : initialInputRate;
      const outputRate = snap.audio?.output_rate && snap.audio.output_rate > 0 ? snap.audio.output_rate : 24000;

      // Step 3: Connect `/ws/live-control/{id}` (audio + barge-in only).
      const wsUrl = args.wsUrlForSession(snap.id);
      const createWs =
        this.deps.createWebSocket ??
        ((url: string) => new WebSocket(url) as unknown as WebSocketLike);
      ws = createWs(wsUrl);
      ws.binaryType = "arraybuffer";

      await new Promise<void>((resolve, reject) => {
        if (!ws) {
          reject(new Error("WebSocket unavailable."));
          return;
        }
        let settled = false;
        const done = (err?: Error) => {
          if (settled) return;
          settled = true;
          if (err) reject(err);
          else resolve();
        };
        ws.onopen = () => done();
        ws.onerror = () => done(new Error("Realtime audio WebSocket connection failed."));
        ws.onclose = () => done(new Error("Realtime audio WebSocket closed before connecting."));
      });
      assertNotCancelled();

      ws.onmessage = (ev) => {
        if (typeof ev.data !== "string") return;
        let msg: Record<string, unknown>;
        try {
          msg = JSON.parse(ev.data) as Record<string, unknown>;
        } catch {
          return;
        }
        const kind = msg.type;
        if (kind === "audio") {
          const b64 = typeof msg.pcm16_b64 === "string" ? msg.pcm16_b64 : "";
          const itemId = typeof msg.item_id === "string" ? msg.item_id : "";
          if (b64) {
            audio.play(itemId, decodePcm16Base64(b64));
          }
          return;
        }
        if (kind === "realtime.barge_in") {
          const flushed = audio.flush();
          if (flushed && ws && ws.readyState === WS_OPEN) {
            ws.send(
              JSON.stringify({
                type: "played",
                item_id: flushed.itemId,
                ms: flushed.playedMs,
              }),
            );
          }
          return;
        }
        if (kind === "error" && typeof msg.error === "string") {
          args.onError?.(msg.error);
        }
        // State & step events are handled exclusively by the existing SSE stream.
      };

      ws.onerror = () => {
        if (!this._active) return;
        this.stop();
        args.onError?.(VOICE_ENDED);
        args.onClose?.();
      };
      ws.onclose = () => {
        if (!this._active) return;
        this.stop();
        args.onClose?.();
      };

      // Step 4: Start capture & playback at snapshot rates, reusing the acquired stream.
      await audio.start({
        inputRate,
        outputRate,
        stream,
        onChunk: (pcm) => {
          if (ws && ws.readyState === WS_OPEN) {
            // What someone dictates is not for the session: it hears silence.
            ws.send(dictating() ? new ArrayBuffer(pcm.byteLength) : pcm);
          }
        },
        onLevel: args.onLevel,
        onDeviceError: (reason) => {
          this.stop();
          args.onError?.(reason);
          args.onClose?.();
        },
      });
      assertNotCancelled();

      this.ws = ws;
      this.audio = audio;
      this._active = true;
      return snap;
    } catch (err) {
      audio.stop();
      for (const track of stream.getTracks()) {
        try {
          track.stop();
        } catch {
          // ignore
        }
      }
      if (ws) {
        ws.onopen = ws.onmessage = ws.onerror = ws.onclose = null;
        try {
          ws.close();
        } catch {
          // ignore
        }
      }
      throw err;
    }
  }

  stop(): void {
    this.startGen += 1;
    this._active = false;
    if (this.audio) {
      this.audio.stop();
      this.audio = null;
    }
    if (this.ws) {
      const ws = this.ws;
      this.ws = null;
      ws.onopen = ws.onmessage = ws.onerror = ws.onclose = null;
      try {
        ws.close();
      } catch {
        // ignore
      }
    }
  }
}
