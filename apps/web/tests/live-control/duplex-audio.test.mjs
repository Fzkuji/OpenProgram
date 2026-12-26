import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, test } from "node:test";
import vm from "node:vm";

import {
  DuplexAudio,
  DuplexVoiceController,
  decodePcm16Base64,
  shouldStopMicOnSessionStopped,
} from "../../lib/live-control/duplex-audio.ts";

function makePcm16(sampleCount, value = 1000) {
  const arr = new Int16Array(sampleCount);
  arr.fill(value);
  return arr.buffer;
}

function makeFakeAudioEnv({ getUserMediaImpl, onWorkletModule, enumerateDevicesImpl } = {}) {
  const contexts = [];
  const streams = [];
  const deviceListeners = new Map();
  let gumCalls = 0;

  class FakeTrack {
    constructor(label = "Default Mic") {
      this.label = label;
      this.readyState = "live";
      this.stopped = false;
      this._listeners = new Map();
    }
    addEventListener(type, fn) {
      if (!this._listeners.has(type)) this._listeners.set(type, new Set());
      this._listeners.get(type).add(fn);
    }
    removeEventListener(type, fn) {
      this._listeners.get(type)?.delete(fn);
    }
    stop() {
      this.stopped = true;
      this.readyState = "ended";
    }
    emitEnded() {
      this.readyState = "ended";
      for (const fn of [...(this._listeners.get("ended") ?? [])]) fn();
    }
  }

  class FakeStream {
    constructor(label) {
      this.track = new FakeTrack(label);
    }
    getTracks() {
      return [this.track];
    }
    getAudioTracks() {
      return [this.track];
    }
  }

  class FakeBufferSource {
    constructor(ctx) {
      this.ctx = ctx;
      this.buffer = null;
      this.onended = null;
      this.startedAt = null;
      this.stopped = false;
      this.disconnected = false;
      this.connectedTo = null;
    }
    connect(dest) {
      this.connectedTo = dest;
    }
    start(when = 0) {
      this.startedAt = when;
      this.ctx.sources.push(this);
    }
    stop() {
      this.stopped = true;
    }
    disconnect() {
      this.disconnected = true;
    }
  }

  class FakeWorkletNode {
    constructor(ctx, name, options) {
      this.ctx = ctx;
      this.name = name;
      this.options = options;
      this.disconnected = false;
      this.port = { onmessage: null, postMessage() {} };
      ctx.workletNodes.push(this);
    }
    disconnect() {
      this.disconnected = true;
    }
  }

  class FakeAudioContext {
    constructor(options = {}) {
      this.sampleRate = options.sampleRate ?? 48000;
      this.currentTime = 0;
      this.state = "running";
      this.closed = false;
      this.destination = { kind: "destination" };
      this.modules = [];
      this.sources = [];
      this.workletNodes = [];
      this.mediaSources = [];
      this.audioWorklet = {
        addModule: async (url) => {
          this.modules.push(url);
          if (onWorkletModule) onWorkletModule(url);
        },
      };
      contexts.push(this);
    }
    async resume() {
      this.state = "running";
    }
    async close() {
      this.closed = true;
      this.state = "closed";
    }
    createMediaStreamSource(stream) {
      const node = {
        stream,
        connected: [],
        disconnected: false,
        connect(target) {
          this.connected.push(target);
        },
        disconnect() {
          this.disconnected = true;
        },
      };
      this.mediaSources.push(node);
      return node;
    }
    createBuffer(channels, length, sampleRate) {
      const data = new Float32Array(length);
      return {
        numberOfChannels: channels,
        length,
        sampleRate,
        duration: length / sampleRate,
        getChannelData() {
          return data;
        },
      };
    }
    createBufferSource() {
      return new FakeBufferSource(this);
    }
  }

  const mediaDevices = {
    async getUserMedia(constraints) {
      gumCalls += 1;
      if (getUserMediaImpl) return getUserMediaImpl(constraints, gumCalls, FakeStream);
      const stream = new FakeStream(`Mic #${gumCalls}`);
      streams.push(stream);
      return stream;
    },
    addEventListener(type, fn) {
      if (!deviceListeners.has(type)) deviceListeners.set(type, new Set());
      deviceListeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      deviceListeners.get(type)?.delete(fn);
    },
    emitDeviceChange() {
      for (const fn of [...(deviceListeners.get("devicechange") ?? [])]) fn();
    },
    ...(enumerateDevicesImpl ? { enumerateDevices: enumerateDevicesImpl } : {}),
  };

  return {
    deps: {
      AudioContext: FakeAudioContext,
      AudioWorkletNode: FakeWorkletNode,
      mediaDevices,
    },
    contexts,
    streams,
    mediaDevices,
    getGumCalls: () => gumCalls,
  };
}

describe("DuplexAudio playback, flush, and capture", () => {
  test("flush() returns only actually played ms (excluding queued audio) and drops late chunks for truncated item", async () => {
    const env = makeFakeAudioEnv();
    const duplex = new DuplexAudio(env.deps);
    const chunks = [];
    const levels = [];

    await duplex.start({
      inputRate: 16000,
      outputRate: 24000,
      onChunk: (buf) => chunks.push(buf),
      onLevel: (lv) => levels.push(lv),
    });

    assert.equal(env.contexts.length, 2);
    const [inputCtx, outputCtx] = env.contexts;
    assert.equal(inputCtx.sampleRate, 16000);
    assert.equal(outputCtx.sampleRate, 24000);
    assert.deepEqual(inputCtx.modules, ["/audio/pcm-capture.worklet.js"]);

    // Queue three 200ms chunks (4800 samples @ 24kHz each) for item_1: [0.0..0.2], [0.2..0.4], [0.4..0.6]
    outputCtx.currentTime = 0.0;
    duplex.play("item_1", makePcm16(4800));
    duplex.play("item_1", makePcm16(4800));
    duplex.play("item_1", makePcm16(4800));
    assert.equal(outputCtx.sources.length, 3);

    // First chunk finishes naturally at t=0.20, then barge-in hits at t=0.25 (50ms into chunk 2; chunk 3 is queued).
    outputCtx.currentTime = 0.2;
    outputCtx.sources[0].onended?.();
    outputCtx.currentTime = 0.25;

    const flushed = duplex.flush();
    assert.deepEqual(flushed, { itemId: "item_1", playedMs: 250 });
    assert.equal(outputCtx.sources[1].stopped, true);
    assert.equal(outputCtx.sources[2].stopped, true);

    // Late chunks for truncated item_1 are silently dropped!
    duplex.play("item_1", makePcm16(4800));
    assert.equal(outputCtx.sources.length, 3);

    // Flush when nothing is active returns null.
    assert.equal(duplex.flush(), null);

    // New item_2 plays normally.
    outputCtx.currentTime = 1.0;
    duplex.play("item_2", makePcm16(2400)); // 100ms
    assert.equal(outputCtx.sources.length, 4);
    outputCtx.currentTime = 1.04;
    assert.deepEqual(duplex.flush(), { itemId: "item_2", playedMs: 40 });

    // Worklet messages reach onChunk & onLevel.
    const pcm = makePcm16(640);
    inputCtx.workletNodes[0].port.onmessage?.({ data: { pcm, level: 0.22 } });
    assert.equal(chunks.length, 1);
    assert.equal(chunks[0].byteLength, 1280);
    assert.deepEqual(levels, [0.22]);

    duplex.stop();
    assert.equal(env.streams[0].track.stopped, true);
    assert.equal(inputCtx.closed, true);
    assert.equal(outputCtx.closed, true);
  });

  test("device disconnect reopens once with new default mic; failed retry stops mic and reports error", async () => {
    const errors = [];
    const openedStreams = [];
    let shouldFailSecond = false;
    const env = makeFakeAudioEnv({
      getUserMediaImpl: async (constraints, callNum, FakeStream) => {
        assert.equal(constraints.audio.echoCancellation, true);
        assert.equal(constraints.audio.noiseSuppression, true);
        if (callNum >= 2 && shouldFailSecond) {
          throw new Error("device unplugged");
        }
        const s = new FakeStream(`Mic #${callNum}`);
        openedStreams.push(s);
        return s;
      },
    });

    const duplex = new DuplexAudio(env.deps);
    await duplex.start({
      inputRate: 24000,
      outputRate: 24000,
      onChunk: () => {},
      onLevel: () => {},
      onDeviceError: (reason) => errors.push(reason),
    });
    assert.equal(env.getGumCalls(), 1);

    // First disconnect succeeds by reopening with new default mic once.
    openedStreams[0].track.emitEnded();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(env.getGumCalls(), 2);
    assert.deepEqual(errors, []);

    // Second disconnect where retry fails closes mic and notifies onDeviceError.
    shouldFailSecond = true;
    openedStreams[1].track.emitEnded();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(env.getGumCalls(), 3);
    assert.equal(errors.length, 1);
    assert.match(errors[0], /device unplugged|microphone|input device/i);
  });

  test("pcm-capture.worklet.js emits exact 40ms PCM16 chunks at 24kHz and 16kHz", () => {
    const src = readFileSync(
      new URL("../../public/audio/pcm-capture.worklet.js", import.meta.url),
      "utf8",
    );
    for (const rate of [24000, 16000]) {
      let ProcessorClass = null;
      const sandbox = {
        sampleRate: rate,
        AudioWorkletProcessor: class {
          constructor() {
            this.port = {
              posted: [],
              postMessage(msg, transfer) {
                this.posted.push({ msg, transfer });
              },
            };
          }
        },
        registerProcessor(name, cls) {
          assert.equal(name, "pcm-capture-processor");
          ProcessorClass = cls;
        },
        Int16Array,
        Float32Array,
        Math,
      };
      vm.runInNewContext(src, sandbox);
      assert.ok(ProcessorClass, "worklet must register pcm-capture-processor");

      const proc = new ProcessorClass({ processorOptions: { sampleRate: rate } });
      const expectedSamples = Math.round(rate * 0.04); // 960 @ 24kHz, 640 @ 16kHz
      // Feed 128-sample Web Audio render quanta until just past 1 full 40ms chunk.
      const quantum = new Float32Array(128).fill(0.5);
      const quantaNeeded = Math.ceil(expectedSamples / 128);
      for (let i = 0; i < quantaNeeded; i += 1) {
        assert.equal(proc.process([[quantum]], [], {}), true);
      }
      assert.equal(proc.port.posted.length, 1);
      const { msg, transfer } = proc.port.posted[0];
      assert.equal(msg.pcm.byteLength, expectedSamples * 2);
      assert.equal(transfer.length, 1);
      assert.equal(transfer[0], msg.pcm);
      assert.ok(msg.level > 0.45 && msg.level < 0.55);
    }
  });
});

describe("DuplexVoiceController permission, session upgrade, and barge-in", () => {
  test("never requests getUserMedia or connects before start() is clicked", () => {
    const env = makeFakeAudioEnv();
    const wsOpened = [];
    const controller = new DuplexVoiceController({
      audioDeps: env.deps,
      createWebSocket: (url) => {
        wsOpened.push(url);
        throw new Error("should not connect");
      },
      stopSession: async () => {
        throw new Error("should not stop");
      },
      startRealtimeSession: async () => {
        throw new Error("should not start");
      },
    });
    assert.equal(controller.active, false);
    assert.equal(env.getGumCalls(), 0);
    assert.deepEqual(wsOpened, []);
  });

  test("denied microphone permission creates no realtime session and opens no WebSocket", async () => {
    const env = makeFakeAudioEnv({
      getUserMediaImpl: async () => {
        const err = new Error("Permission denied");
        err.name = "NotAllowedError";
        throw err;
      },
    });
    let startedSessions = 0;
    let stoppedSessions = 0;
    let wsCreated = 0;

    const controller = new DuplexVoiceController({
      audioDeps: env.deps,
      createWebSocket: () => {
        wsCreated += 1;
        throw new Error("must not open WS");
      },
      stopSession: async () => {
        stoppedSessions += 1;
      },
      startRealtimeSession: async () => {
        startedSessions += 1;
        return { id: "lc_rt", transport: "realtime", mode: "dry-run", audio: { input_rate: 24000, output_rate: 24000 } };
      },
    });

    await assert.rejects(
      () =>
        controller.start({
          currentSnapshot: { id: "lc_old", state: "idle", mode: "background", transport: "cascaded" },
          realtimeModel: "openai/gpt-realtime-2.1",
          wsUrlForSession: (id) => `ws://127.0.0.1:18200/ws/live-control/${id}`,
          onLevel: () => {},
          onSession: () => {},
        }),
      /Permission denied|Microphone/i,
    );
    assert.equal(env.getGumCalls(), 1);
    assert.equal(stoppedSessions, 0);
    assert.equal(startedSessions, 0);
    assert.equal(wsCreated, 0);
  });

  test("upgrades cascaded session keeping mode, streams binary PCM, and replies with played ms on barge_in", async () => {
    const env = makeFakeAudioEnv();
    const events = [];
    const wsSent = [];
    let fakeWs = null;

    class FakeWebSocket {
      static OPEN = 1;
      constructor(url) {
        this.url = url;
        this.readyState = 1;
        this.binaryType = "blob";
        this.closed = false;
        this._handlers = new Map();
        fakeWs = this;
        queueMicrotask(() => this.onopen?.());
      }
      send(data) {
        wsSent.push(data);
      }
      close() {
        this.closed = true;
        this.readyState = 3;
      }
    }

    const controller = new DuplexVoiceController({
      audioDeps: env.deps,
      createWebSocket: (url) => new FakeWebSocket(url),
      stopSession: async (id) => {
        events.push(["stop", id]);
      },
      startRealtimeSession: async (opts) => {
        events.push(["start", opts]);
        return {
          id: "lc_rt_2",
          state: "listening",
          mode: opts.mode,
          transport: "realtime",
          realtime_model: opts.realtimeModel,
          audio: { input_rate: 24000, output_rate: 24000 },
        };
      },
    });

    const receivedSnapshots = [];
    await controller.start({
      currentSnapshot: { id: "lc_casc", state: "idle", mode: "background", drive_consent: false, transport: "cascaded" },
      realtimeModel: "openai/gpt-realtime-2.1",
      wsUrlForSession: (id) => `ws://127.0.0.1:18200/ws/live-control/${id}`,
      onLevel: () => {},
      onSession: (snap) => receivedSnapshots.push(snap),
    });

    assert.deepEqual(events, [
      ["stop", "lc_casc"],
      ["start", { mode: "background", driveConsent: false, realtimeModel: "openai/gpt-realtime-2.1" }],
    ]);
    assert.equal(fakeWs.url, "ws://127.0.0.1:18200/ws/live-control/lc_rt_2");
    assert.equal(receivedSnapshots.length, 1);

    // Incoming audio over WS plays through outputCtx; non-audio snapshot/step events over WS are ignored.
    const outputCtx = env.contexts[1];
    outputCtx.currentTime = 0.0;
    const pcm = makePcm16(4800); // 200ms @ 24kHz
    const b64 = Buffer.from(pcm).toString("base64");
    assert.equal(decodePcm16Base64(b64).byteLength, 9600);

    fakeWs.onmessage?.({ data: JSON.stringify({ type: "audio", item_id: "item_9", pcm16_b64: b64, sample_rate: 24000 }) });
    fakeWs.onmessage?.({ data: JSON.stringify({ type: "audio", item_id: "item_9", pcm16_b64: b64, sample_rate: 24000 }) });
    assert.equal(outputCtx.sources.length, 2);

    // Barge-in at 120ms flushes playback and sends {"type":"played","item_id":"item_9","ms":120}.
    outputCtx.currentTime = 0.12;
    fakeWs.onmessage?.({ data: JSON.stringify({ type: "realtime.barge_in", event: { type: "realtime.barge_in" } }) });
    const playedFrames = wsSent
      .filter((x) => typeof x === "string")
      .map((x) => JSON.parse(x))
      .filter((m) => m.type === "played");
    assert.deepEqual(playedFrames, [{ type: "played", item_id: "item_9", ms: 120 }]);

    // Binary mic chunks from worklet are sent directly over WS.
    const micChunk = makePcm16(960);
    env.contexts[0].workletNodes[0].port.onmessage?.({ data: { pcm: micChunk, level: 0.3 } });
    assert.equal(wsSent.some((x) => x === micChunk), true);

    // Stopping releases mic and closes WS.
    controller.stop();
    assert.equal(fakeWs.closed, true);
    assert.equal(env.streams[0].track.stopped, true);
  });

  test("the microphone reopens the voice of the same session, also when its connection was lost for good", async () => {
    const env = makeFakeAudioEnv();
    const events = [];
    const voice = { mode: "background", transport: "realtime", realtime_model: "openai/v", audio: { input_rate: 24000, output_rate: 24000 } };
    for (const reconnectable of [false, true]) {
      const controller = new DuplexVoiceController({
        audioDeps: env.deps,
        createWebSocket: (url) => {
          events.push(url);
          const ws = { readyState: 1, send() {}, close() {} };
          queueMicrotask(() => ws.onopen?.());
          return ws;
        },
        stopSession: async (id) => { events.push(`stop ${id}`); },
        startRealtimeSession: async () => ({ ...voice, id: "lc_new", state: "listening" }),
      });
      await controller.start({
        // The server connects the voice again; another session would not know the task.
        currentSnapshot: { ...voice, id: "lc_old", state: "listening", reconnectable },
        realtimeModel: "openai/v",
        wsUrlForSession: (id) => id,
        onLevel: () => {},
        onSession: () => {},
      });
      controller.stop();
    }
    assert.deepEqual(events, ["lc_old", "lc_old"]);
  });

  test("devicechange while active track stays live reopens onto new default mic and avoids loops", async () => {
    // Case A: without enumerateDevices, devicechange while track is still live reopens once.
    const envSimple = makeFakeAudioEnv();
    const duplexSimple = new DuplexAudio(envSimple.deps);
    await duplexSimple.start({
      inputRate: 24000,
      outputRate: 24000,
      onChunk: () => {},
      onLevel: () => {},
    });
    assert.equal(envSimple.getGumCalls(), 1);
    assert.equal(envSimple.streams[0].track.readyState, "live");

    envSimple.mediaDevices.emitDeviceChange();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(envSimple.getGumCalls(), 2);
    assert.equal(envSimple.streams[0].track.stopped, true);
    assert.equal(envSimple.streams[1].track.readyState, "live");
    duplexSimple.stop();

    // Case B: with enumerateDevices, unchanged default input does NOT reopen (no infinite loop);
    // changed default input reopens even though active track stayed live.
    let activeDefault = { kind: "audioinput", deviceId: "default", groupId: "builtin-mic", label: "Default - MacBook Mic" };
    const envEnum = makeFakeAudioEnv({
      enumerateDevicesImpl: async () => [activeDefault],
    });
    const duplexEnum = new DuplexAudio(envEnum.deps);
    await duplexEnum.start({
      inputRate: 24000,
      outputRate: 24000,
      onChunk: () => {},
      onLevel: () => {},
    });
    // Allow initial device signature snapshot to resolve.
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(envEnum.getGumCalls(), 1);

    // Spurious devicechange with identical default input -> ignored (no reopen loop).
    envEnum.mediaDevices.emitDeviceChange();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(envEnum.getGumCalls(), 1);

    // OS switches default input to AirPods while old track remains live -> reopens once.
    activeDefault = { kind: "audioinput", deviceId: "default", groupId: "airpods-mic", label: "Default - AirPods" };
    envEnum.mediaDevices.emitDeviceChange();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(envEnum.getGumCalls(), 2);
    assert.equal(envEnum.streams[0].track.stopped, true);

    // Another devicechange without further default change -> still 2 (no loop).
    envEnum.mediaDevices.emitDeviceChange();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(envEnum.getGumCalls(), 2);
    duplexEnum.stop();
  });

  test("flush() during inter-chunk gap (segments empty) still truncates itemId and drops late chunks", async () => {
    const env = makeFakeAudioEnv();
    const duplex = new DuplexAudio(env.deps);
    await duplex.start({
      inputRate: 24000,
      outputRate: 24000,
      onChunk: () => {},
      onLevel: () => {},
    });
    const outputCtx = env.contexts[1];
    outputCtx.currentTime = 0.0;

    // Chunk 1 (200ms) plays and completes before Chunk 2 arrives from network.
    duplex.play("item_gap", makePcm16(4800));
    assert.equal(outputCtx.sources.length, 1);
    outputCtx.currentTime = 0.2;
    outputCtx.sources[0].onended?.();

    // Barge-in hits during inter-chunk silence gap when segments.length === 0.
    const flushed = duplex.flush();
    assert.deepEqual(flushed, { itemId: "item_gap", playedMs: 200 });

    // Late Chunk 2 for item_gap must be dropped rather than playing after barge-in.
    duplex.play("item_gap", makePcm16(4800));
    assert.equal(outputCtx.sources.length, 1);

    // A second flush with nothing active returns null.
    assert.equal(duplex.flush(), null);
    duplex.stop();
  });

  test("SSE session.stopped for replaced session during realtime upgrade does not stopMic or orphan mic/WS", async () => {
    assert.equal(
      shouldStopMicOnSessionStopped({
        eventSessionId: "lc_old",
        activeSessionId: "lc_old",
        replacingSessionId: "lc_old",
        isCurrentSource: true,
      }),
      false,
    );
    assert.equal(
      shouldStopMicOnSessionStopped({
        eventSessionId: "lc_old",
        activeSessionId: "lc_new",
        replacingSessionId: null,
        isCurrentSource: true,
      }),
      false,
    );
    assert.equal(
      shouldStopMicOnSessionStopped({
        eventSessionId: "lc_old",
        activeSessionId: "lc_old",
        replacingSessionId: null,
        isCurrentSource: false,
      }),
      false,
    );
    assert.equal(
      shouldStopMicOnSessionStopped({
        eventSessionId: "lc_active",
        activeSessionId: "lc_active",
        replacingSessionId: null,
        isCurrentSource: true,
      }),
      true,
    );

    // Simulate exact HUD upgrade sequence: stopSession("lc_old") triggers SSE session.stopped
    // while controller.start() is mid-flight before startRealtimeSession resolves.
    const env = makeFakeAudioEnv();
    let fakeWs = null;
    class FakeWebSocket {
      constructor(url) {
        this.url = url;
        this.readyState = 1;
        this.binaryType = "blob";
        this.closed = false;
        fakeWs = this;
        queueMicrotask(() => this.onopen?.());
      }
      send() {}
      close() {
        this.closed = true;
        this.readyState = 3;
      }
    }

    let duplexRef = null;
    let activeSessionId = "lc_old";
    let replacingSessionId = null;
    let currentSse = { id: "lc_old", closed: false };
    let stopMicCalls = 0;
    const stopMic = () => {
      stopMicCalls += 1;
      duplexRef?.stop();
      duplexRef = null;
    };
    const simulateSseStopped = (source, eventSessionId) => {
      if (
        !shouldStopMicOnSessionStopped({
          eventSessionId,
          activeSessionId,
          replacingSessionId,
          isCurrentSource: currentSse === source,
        })
      ) {
        source.closed = true;
        return;
      }
      stopMic();
    };

    const controller = new DuplexVoiceController({
      audioDeps: env.deps,
      createWebSocket: (url) => new FakeWebSocket(url),
      stopSession: async (oldId) => {
        const oldSource = currentSse;
        replacingSessionId = oldId;
        currentSse = null;
        // Late SSE session.stopped frame arrives during stopSession POST!
        simulateSseStopped(oldSource, oldId);
      },
      startRealtimeSession: async ({ mode, realtimeModel }) => ({
        id: "lc_new",
        state: "listening",
        mode,
        transport: "realtime",
        realtime_model: realtimeModel,
        audio: { input_rate: 24000, output_rate: 24000 },
      }),
    });
    duplexRef = controller;

    await controller.start({
      currentSnapshot: { id: "lc_old", state: "idle", mode: "dry-run", transport: "cascaded" },
      realtimeModel: "openai/gpt-realtime-2.1",
      wsUrlForSession: (id) => `ws://127.0.0.1:18200/ws/live-control/${id}`,
      onLevel: () => {},
      onSession: (nextSnap) => {
        activeSessionId = nextSnap.id;
        replacingSessionId = null;
        currentSse = { id: nextSnap.id, closed: false };
      },
    });

    assert.equal(stopMicCalls, 0);
    assert.equal(duplexRef, controller);
    assert.equal(controller.active, true);
    assert.equal(fakeWs.closed, false);

    // Genuine stop on the new active session now stops mic and closes WS cleanly.
    simulateSseStopped(currentSse, "lc_new");
    assert.equal(stopMicCalls, 1);
    assert.equal(duplexRef, null);
    assert.equal(fakeWs.closed, true);
    assert.equal(env.streams[0].track.stopped, true);
  });

  test("calling stop() mid-start() aborts startup and releases mic without opening WebSocket", async () => {
    const env = makeFakeAudioEnv();
    let wsCreated = 0;
    let resolveStartSession;
    const startSessionPromise = new Promise((r) => {
      resolveStartSession = r;
    });

    const controller = new DuplexVoiceController({
      audioDeps: env.deps,
      createWebSocket: () => {
        wsCreated += 1;
        throw new Error("must not open WS after cancel");
      },
      stopSession: async () => {},
      startRealtimeSession: async () => startSessionPromise,
    });

    const pending = controller.start({
      currentSnapshot: { id: "lc_old", state: "idle", mode: "dry-run", transport: "cascaded" },
      realtimeModel: "openai/gpt-realtime-2.1",
      wsUrlForSession: (id) => `ws://127.0.0.1:18200/ws/live-control/${id}`,
      onLevel: () => {},
      onSession: () => {},
    });

    // Wait for getUserMedia to resolve and enter startRealtimeSession.
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(env.streams.length, 1);

    // Cancel while start() is still awaiting startRealtimeSession.
    controller.stop();
    resolveStartSession({
      id: "lc_aborted",
      state: "listening",
      mode: "dry-run",
      transport: "realtime",
      audio: { input_rate: 24000, output_rate: 24000 },
    });

    await assert.rejects(() => pending, /cancelled|aborted/i);
    assert.equal(controller.active, false);
    assert.equal(wsCreated, 0);
    assert.equal(env.streams[0].track.stopped, true);
  });

  test("live-control HUD page guards realtime upgrade SSE race and shows Gemini Unverified + free-tier disclosure", () => {
    const pageSrc = readFileSync(
      new URL("../../app/menu-overlay/live-control/page.tsx", import.meta.url),
      "utf8",
    );
    assert.match(pageSrc, /shouldStopMicOnSessionStopped/);
    assert.match(pageSrc, /replacingSessionIdRef/);
    assert.match(pageSrc, /Unverified/);
    assert.match(pageSrc, /未验证/);
    assert.match(pageSrc, /free tier/i);
    assert.match(pageSrc, /免费额度/);
  });
});
