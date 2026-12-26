"use client";

/** What Live Control is doing, or why it cannot: one line in its strip, or below the conversation while that is shown. */
import { useEffect } from "react";
import { useShallow } from "zustand/react/shallow";

import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { translateText, useTranslation } from "@/lib/i18n";
import { liveControlJobRuns } from "@/lib/live-control/live-control-application";
import { isLiveControlTalking, useLiveControlStore, type LiveControlStoreState } from "@/lib/live-control/live-control-store";
import { liveControlTalk } from "@/lib/live-control/live-control-talk";
import { liveControlJobText, liveControlNoticeText, liveControlPauseText, liveControlRefusal } from "@/lib/live-control/live-control-text";
import { cn } from "@/lib/utils";

import styles from "./live-control-strip.module.css";

/** How long a step that was not sent, and a finished task, stay. */
const NOTICE_MS = 8000;
const FINISHED_MS = 5000;

export interface LiveControlStatus {
  text: string;
  /** Something went wrong, or the task ended with words to read: it is written out, over several lines where it needs them. */
  problem?: boolean;
  /** The conversation a click on it opens. */
  conversation?: string;
  /** The macOS permission a click on it leads to, which only the user can give. */
  permission?: string;
}

/** The conversation in the App's main window, which is hidden while the input box floats, or in this page. */
function showConversation(sessionId: string) {
  const open = desktopBridge()?.liveControl?.openSession;
  if (open) void open(sessionId);
  else void import("@/lib/tabs/navigation/open-session").then(({ openSession }) => openSession(sessionId));
}

/** What was said, short enough to leave room for the answer beside it. */
function quoted(words: string): string {
  return words && `“${words.length > 24 ? `${words.slice(0, 24).trimEnd()}…` : words}”`;
}

/** What it does on its own, beside the task of the conversation. */
function ownDoing(state: LiveControlStoreState): string {
  const { snapshot, micOn, speaking } = state;
  const text = translateText;
  const talk = liveControlTalk(snapshot?.talk);
  // While the conversation is in view, what was said and answered is not repeated.
  const talking = isLiveControlTalking(state);
  const asked = talking ? -1 : talk.lines.findLastIndex((line) => line.role === "user");
  const said = asked < 0 ? "" : quoted(talk.lines[asked].text);
  if (snapshot?.state === "working") return talk.step || text("Working on desktop…", "正在操作桌面…");
  if (talking && talk.stepIsLast) return talk.step;
  if (micOn && speaking) return text("Hearing you…", "正在听你说话…");
  const spoken = talking ? "" : talk.lines.slice(asked + 1).at(-1)?.text;
  const answer = spoken || (micOn ? text("Listening…", "正在聆听…") : talk.step);
  if (said || answer) return [said, answer].filter(Boolean).join(" · ");
  if (snapshot?.mode === "dry-run") {
    return desktopBridge()
      ? text("Ready — shows where to click, operates nothing", "已就绪，只标出位置，不会操作")
      : text("Ready — the OpenProgram App draws the hints; keep it open", "已就绪，提示由 OpenProgram App 绘制，请保持 App 打开");
  }
  return text("Ready — click mic or type", "已就绪，点麦克风或输入指令");
}

function statusOf(state: LiveControlStoreState): LiveControlStatus {
  const { snapshot, active, starting, sending, micConnecting, missingPermission, errorMsg, seenError, seenNotice, seenJob } = state;
  const text = translateText;
  if (missingPermission) {
    return {
      text: `${missingPermission.reason} ${text("Click here to open System Settings.", "点这里打开系统设置。")}`,
      problem: true,
      permission: missingPermission.capability,
    };
  }
  // While an instruction is on its way, the error is one of the instruction before.
  const error = snapshot?.error && snapshot.error !== seenError && !sending ? snapshot.error : "";
  if (errorMsg || error) return { text: errorMsg || liveControlRefusal(error) || error, problem: true };
  const notice = snapshot?.notice;
  if (notice && notice.at !== seenNotice) return { text: liveControlNoticeText(notice), problem: true };
  if (starting) {
    return { text: sending
      ? text(`Connecting… ${quoted(sending)} is sent then`, `正在连接，连上后发送${quoted(sending)}`)
      : text("Connecting…", "正在连接…") };
  }
  if (sending) return { text: text(`Sending ${quoted(sending)}…`, `正在发送${quoted(sending)}…`) };
  if (!snapshot && active) return { text: text("Not started. Type or click the mic to try again", "未启动，输入指令或点麦克风即可重试") };
  if (micConnecting) return { text: text("Connecting the microphone…", "正在连接麦克风…") };
  if (snapshot?.state === "paused") return { text: liveControlPauseText(snapshot.paused_by, isLiveControlTalking(state)) };
  const job = snapshot?.job;
  // Where the conversation is in view, or heard, the question and the reason are there.
  const said = isLiveControlTalking(state) ? "" : job?.text;
  const jobStatus = job && {
    text: liveControlJobText({ ...job, text: said }), conversation: job.conversation, problem: Boolean(said),
  };
  if (jobStatus && liveControlJobRuns(job)) return jobStatus;
  if (state.transcribing) return { text: text("Transcribing speech…", "正在转写语音…") };
  if (snapshot?.state === "connecting") return { text: text("Connecting the voice…", "正在连接语音…") };
  if (jobStatus && job?.id !== seenJob) return jobStatus;
  return { text: ownDoing(state) };
}

export function useLiveControlStatus(): LiveControlStatus {
  useTranslation();
  // The meter changes the store many times a second, and this line rarely.
  const status = useLiveControlStore(useShallow(statusOf));
  const closeNotice = useLiveControlStore((s) => s.closeNotice);
  const closeJob = useLiveControlStore((s) => s.closeJob);
  const notice = useLiveControlStore((s) => s.snapshot?.notice?.at ?? 0);
  const finished = useLiveControlStore(({ snapshot }) =>
    snapshot?.job?.status === "done" || snapshot?.job?.status === "stopped" ? snapshot.job.id : "");

  // Once it has been in view long enough to read. What was not finished stays until the next request.
  useEffect(() => {
    if (!notice) return;
    const timer = setTimeout(closeNotice, NOTICE_MS);
    return () => clearTimeout(timer);
  }, [notice, closeNotice]);
  useEffect(() => {
    if (!finished) return;
    const timer = setTimeout(closeJob, FINISHED_MS);
    return () => clearTimeout(timer);
  }, [finished, closeJob]);

  return status;
}

export function LiveControlStatusLine({ status, className }: { status: LiveControlStatus; className?: string }) {
  const { text } = useTranslation();
  const openSystemSettings = useLiveControlStore((s) => s.openSystemSettings);
  const { conversation, permission, problem } = status;
  // A new text fades in over the place of the one before.
  const words = <span key={status.text} className={styles.words}>{status.text}</span>;
  if (!conversation && !permission) return <span className={className} data-tip={problem ? undefined : status.text}>{words}</span>;
  return (
    <button
      type="button"
      className={cn(styles.press, className)}
      data-tip={problem ? undefined : text(`${status.text} · Open the conversation`, `${status.text} · 打开对话`)}
      onClick={() => (permission ? void openSystemSettings(permission) : showConversation(conversation!))}
    >
      {words}
    </button>
  );
}
