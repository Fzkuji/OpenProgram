import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";

const appliedChanges = [];
let mockRows = {};

installLoader({
  stubs: {
    "@/lib/execution-stream":
      "export const applyExecutionStreamFromChat = () => {}; export const useExecutionStreamStore = { getState: () => ({ setSnapshotRequester: () => {} }) };",
    "@/lib/session-store":
      'export const useSessionStore = { getState: () => ({ rowsByView: globalThis.__wsRows ?? {}, runningTasks: {}, composerSettingsBySession: {}, applyLocalChange: (sid, change) => globalThis.__wsApplied.push({ sid, change }), setCurrentConv: () => {} }) }; export const selectRow = (sid, id) => s => s.rowsByView[sid]?.[id];',
    "@/lib/tabs/center-tabs-store":
      "export const chatAckIsActive = () => false; export const useCenterTabs = { getState: () => ({ markSessionReady: () => {}, markSessionSent: () => {} }) };",
    "@/lib/agents/settle-agent-invocation": "export const settleAgentInvocation = () => {};",
    "@/lib/chat/context-breakdown-cache": "export const adoptDraftContextBreakdown = () => {};",
    "@/lib/chat/send/pending-user-text":
      'export const acknowledgePendingUserText = () => {}; export const clearPendingUserText = () => {}; export const clearPendingFirstAck = () => {}; export const getPendingUserTimestamp = () => 1234; export const getPendingUserMessageId = () => globalThis.__pendingMsgId; export const getPendingUserRequestId = () => "req_1"; export const hasPendingUserText = () => globalThis.__pendingText !== undefined; export const getPendingUserText = () => globalThis.__pendingText; export const pendingUserHasAttachments = () => false; export const rejectPendingUserText = () => {};',
    "@/lib/chat/send/chat-admission": "export const hasObservedExecution = () => false;",
    "@/lib/chat/run/pending-stop": "export const finishStoppedSend = () => false;",
    "@/lib/chat/send/send-queue": "export const admitSendBranch = () => {}; export const observeBusyRefusal = () => {}; export const requeueRejected = () => {};",
    "./unacked-sends":
      "export const conflictsWithPendingAck = () => false; export const frameNamesPendingSend = () => Boolean(globalThis.__ackOurs); export const rejectUnadmittedSend = () => {};",
    "./text-frames.ts": "export const appendCredentialNotice = () => {}; export const clearPendingTextRepairs = () => {}; export const patchHeldRow = () => {}; export const placeCitations = () => {}; export const queueTextFrame = () => {};",
  },
});

globalThis.__wsApplied = appliedChanges;
globalThis.__wsRows = mockRows;
globalThis.__pendingText = undefined;
globalThis.__pendingMsgId = undefined;
globalThis.__ackOurs = false;

const { applyChatWsMessage } = await import("../../../lib/net/ws/chat-stream.ts");
const { applyTranscriptChanges, withFrameOnlyFields } = await import(
  "../../../lib/chat/transcript/model/apply-transcript-update.ts"
);

test("applyChatWsMessage handles audio_transcription_updated monotonically", () => {
  appliedChanges.length = 0;
  globalThis.__wsRows = {
    S1: {
      M1: {
        id: "M1",
        role: "user",
        rowKind: "user",
        content: "",
        audioAttachments: [
          {
            attachmentId: "att_1",
            path: "/tmp/S1/files/voice.m4a",
            filename: "voice.m4a",
            transcription: { status: "transcribing", progress: 0.3, updatedAt: 100 },
          },
        ],
      },
    },
  };

  applyChatWsMessage({
    type: "chat_response",
    data: {
      type: "audio_transcription_updated",
      session_id: "S1",
      msg_id: "M1",
      attachment_id: "att_1",
      attachment: {
        attachmentId: "att_1",
        path: "/tmp/S1/files/voice.m4a",
        filename: "voice.m4a",
        transcription: { status: "completed", text: "Hello world", progress: 1, updatedAt: 105 },
      },
    },
  });

  assert.equal(appliedChanges.length, 1);
  assert.equal(appliedChanges[0].change.fields.audioAttachments[0].transcription.status, "completed");
  assert.equal(appliedChanges[0].change.fields.audioAttachments[0].transcription.text, "Hello world");

  // Out-of-order stale frame (updatedAt 100 < 105) must NOT regress completed status.
  globalThis.__wsRows.S1.M1.audioAttachments = appliedChanges[0].change.fields.audioAttachments;
  applyChatWsMessage({
    type: "chat_response",
    data: {
      type: "audio_transcription_updated",
      session_id: "S1",
      msg_id: "M1",
      attachment_id: "att_1",
      attachment: {
        attachmentId: "att_1",
        path: "/tmp/S1/files/voice.m4a",
        filename: "voice.m4a",
        transcription: { status: "transcribing", text: "", progress: 0.5, updatedAt: 100 },
      },
    },
  });
  assert.equal(appliedChanges.at(-1).change.fields.audioAttachments[0].transcription.status, "completed");
  assert.equal(appliedChanges.at(-1).change.fields.audioAttachments[0].transcription.text, "Hello world");
});

test("handleAck promotes audio-only message even when client pending text is empty", () => {
  appliedChanges.length = 0;
  globalThis.__pendingText = "";
  globalThis.__pendingMsgId = "local_pending_1";
  globalThis.__ackOurs = true;
  globalThis.__wsRows = {
    S1: {
      local_pending_1: {
        id: "local_pending_1",
        role: "user",
        rowKind: "user",
        content: "",
        status: "pending",
      },
    },
  };

  applyChatWsMessage({
    type: "chat_ack",
    data: {
      session_id: "S1",
      msg_id: "srv_m1",
      client_request_id: "req_1",
      text: '[attachment: voice.m4a (m4a, 12 KB) @json "/tmp/S1/files/voice.m4a"]\n\n(see attachment)',
      audioAttachments: [
        {
          attachmentId: "att_empty_1",
          path: "/tmp/S1/files/voice.m4a",
          filename: "voice.m4a",
          kind: "voice",
          transcription: { status: "pending", updatedAt: 100 },
        },
      ],
    },
  });

  assert.equal(appliedChanges.length, 1);
  assert.equal(appliedChanges[0].change.kind, "local_replace");
  assert.equal(appliedChanges[0].change.rowId, "local_pending_1");
  assert.equal(appliedChanges[0].change.row.id, "srv_m1");
  assert.equal(appliedChanges[0].change.row.audioAttachments?.length, 1);
  assert.equal(appliedChanges[0].change.row.audioAttachments[0].attachmentId, "att_empty_1");

  globalThis.__pendingText = undefined;
  globalThis.__pendingMsgId = undefined;
  globalThis.__ackOurs = false;
});

test("withFrameOnlyFields and applyTranscriptChanges keep fresher audioAttachments across stale row_upsert and advance on newer retry", () => {
  const heldCompleted = {
    id: "M1",
    role: "user",
    rowKind: "user",
    content: "hi",
    audioAttachments: [{
      attachmentId: "att_1",
      transcription: { status: "completed", text: "Live finished", updatedAt: 105 },
    }],
  };

  // 1. Stale server snapshot with pending status (updatedAt: 100) must NOT regress held completed (105).
  const staleServerRow = {
    id: "M1",
    role: "user",
    rowKind: "user",
    content: "hi",
    audioAttachments: [{
      attachmentId: "att_1",
      transcription: { status: "pending", text: "", updatedAt: 100 },
    }],
  };
  const mergedStale = withFrameOnlyFields(staleServerRow, heldCompleted);
  assert.equal(mergedStale.audioAttachments[0].transcription.status, "completed");
  assert.equal(mergedStale.audioAttachments[0].transcription.text, "Live finished");

  // 2. Partial server row without audioAttachments preserves held live state.
  const partialNext = { id: "M1", role: "user", rowKind: "user", content: "hi" };
  const view = { order: ["M1"], rows: { M1: heldCompleted } };
  const res = applyTranscriptChanges(
    view,
    [{ kind: "row_upsert", turnId: "T1", afterRowId: null, row: partialNext }],
    { holdsTurn: () => true, atLatest: true },
  );
  assert.equal(res.rows.M1.audioAttachments[0].transcription.text, "Live finished");

  // 3. Newer retry (transcribing at updatedAt: 150) DOES advance older failed (updatedAt: 100).
  const heldFailed = {
    ...heldCompleted,
    audioAttachments: [{
      attachmentId: "att_1",
      transcription: { status: "failed", errorMessage: "err", updatedAt: 100 },
    }],
  };
  const retryRow = {
    ...partialNext,
    audioAttachments: [{
      attachmentId: "att_1",
      transcription: { status: "transcribing", text: "", updatedAt: 150 },
    }],
  };
  const advanced = withFrameOnlyFields(retryRow, heldFailed);
  assert.equal(advanced.audioAttachments[0].transcription.status, "transcribing");
});
