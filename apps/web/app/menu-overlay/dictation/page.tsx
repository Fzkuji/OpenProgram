"use client";

/**
 * The dictation box over other programs (apps/desktop/main/windows/dictation.js).
 *
 * "dictate" is a bar that records and shows the words as they are
 * transcribed; it never has the keyboard. "rewrite" shows the selected text
 * and a field for the request, spoken or typed, and has the model rewrite
 * the text. Recording and transcription are the composer's
 * (useVoiceInput). The finished text goes to the main process, which has it
 * written at the cursor, or copies it and answers why.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { Check, Mic, X } from "lucide-react";

import { useVoiceInput } from "@/components/chat/composer/voice/use-voice-input";
import { VoiceStrip } from "@/components/chat/composer/voice/voice-controls";
import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { POPOVER_SURFACE } from "@/components/ui/menu/menu-styles";
import { Textarea } from "@/components/ui/textarea";
import { desktopBridge, type DictationRun } from "@/lib/desktop/bridge/bridge-api";
import { TOAST_EVENT, type ToastDetail } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { isMacPlatform } from "@/lib/shortcut-keys";
import { cn } from "@/lib/utils";

/** A recording nobody ends stops by itself, and its text is written. */
const LONGEST_MS = 10 * 60_000;

type Text = (en: string, zh: string) => string;

/** Why nothing can be done, or why the text is on the clipboard instead of at the cursor. */
function reasonText(reason: string, text: Text): string {
  const paste = isMacPlatform() ? "⌘V" : "Ctrl+V";
  const copied = text(`Copied. Press ${paste} to paste.`, `已复制，按 ${paste} 粘贴。`);
  switch (reason) {
    case "copied":
    case "unsupported":
      return copied;
    case "password":
      return text("This is a password field. Nothing is typed there.", "这是密码框，不会在这里输入。");
    case "elevated":
      return text("This program runs as administrator. Nothing can be typed there.", "这个程序以管理员身份运行，无法在这里输入。");
    case "no-selection":
      return text("Select or copy some text first.", "请先选中或复制一段文字。");
    case "too-long":
      return text("The text is longer than 20,000 characters.", "这段文字超过 20,000 个字符。");
    case "selection-changed":
      return `${text("The selection changed.", "选中的内容变了。")} ${copied}`;
    default:
      return `${text("Nothing takes text here.", "这里不能输入文字。")} ${copied}`;
  }
}

/** The surface both forms share: centred in the room the window leaves for the shadow, and draggable. */
const SURFACE = cn(POPOVER_SURFACE, "select-none text-fs-sm [-webkit-app-region:drag]");
const NO_DRAG = "[-webkit-app-region:no-drag]";
/** VoiceStrip places itself by the composer's tokens; here it fills the room it is given. */
const STRIP_ROOM = "relative h-[28px] w-[98px] shrink-0 [--composer-action-gap:-28px] [--composer-action-inset:0px] [--composer-action-size:28px] [--composer-action-top:0px]";

function DictationBox({ run }: { run: DictationRun }) {
  const { text } = useTranslation();
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  // What the box ends on (the text was copied, or it cannot start); an error leaves the rewrite form open.
  const [ending, setEnding] = useState<string>(run.refused);
  const [error, setError] = useState("");
  const fieldRef = useRef<HTMLTextAreaElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const rewriting = run.mode === "rewrite";
  const voice = useVoiceInput({
    textareaRef: fieldRef, input, setInput, wrapperRef: boxRef, owner: String(run.id),
  });
  const { start, stop, finishAndSend, state, sendReady } = voice;

  // useVoiceInput reports what went wrong as a toast; this window shows it in the box.
  useEffect(() => {
    const onToast = (event: Event) => setError((event as CustomEvent<ToastDetail>).detail.message);
    window.addEventListener(TOAST_EVENT, onToast);
    return () => window.removeEventListener(TOAST_EVENT, onToast);
  }, []);

  const startRef = useRef(start);
  useEffect(() => { startRef.current = start; });
  useEffect(() => {
    if (run.refused) return;
    const timer = setTimeout(() => void startRef.current(), 0);
    return () => clearTimeout(timer);
  }, [run]);

  const write = useCallback(async (value: string) => {
    const reason = await desktopBridge()?.dictation?.insert({ id: run.id, text: value });
    if (reason) setEnding(reason);
  }, [run.id]);

  const submit = useCallback(async () => {
    if (busy || ending) return;
    if (!rewriting) {
      setBusy(true);
      await write(input.trim());
      return;
    }
    const request = input.trim();
    if (!request) {
      fieldRef.current?.focus();
      return;
    }
    setBusy(true);
    setError("");
    try {
      const reply = await jsonFetch<{ text: string }>("/api/dictation/rewrite", {
        method: "POST",
        body: JSON.stringify({ text: run.selection, request }),
      });
      await write(reply.text);
    } catch (reason) {
      // The request stays in the field to try again.
      setError(reason instanceof Error ? reason.message : String(reason));
      setBusy(false);
    }
  }, [busy, ending, input, rewriting, run.selection, write]);

  // The recorder signals once every phrase is transcribed; a failed phrase or a microphone that did not
  // open ends in `idle` without the signal.
  const submitRef = useRef(submit);
  useEffect(() => { submitRef.current = submit; });
  const spokenBefore = useRef(false);
  const lastSignal = useRef(0);
  const said = input.trim() !== "";
  useEffect(() => {
    if (state !== "idle") {
      spokenBefore.current = true;
      return;
    }
    if (!spokenBefore.current) return;
    spokenBefore.current = false;
    const signalled = sendReady !== null && sendReady.seq !== lastSignal.current;
    if (sendReady) lastSignal.current = sendReady.seq;
    if (signalled || (!rewriting && said)) void submitRef.current();
    else if (!rewriting) desktopBridge()?.dictation?.failed(run.id);
  }, [rewriting, run.id, said, sendReady, state]);

  const finish = useCallback(() => {
    if (state === "idle") void submitRef.current();
    else finishAndSend();
  }, [finishAndSend, state]);
  const finishRef = useRef(finish);
  useEffect(() => { finishRef.current = finish; });
  useEffect(() => desktopBridge()?.dictation?.onFinish(() => finishRef.current()), []);
  useEffect(() => {
    if (state !== "recording") return;
    const timer = setTimeout(() => finishRef.current(), LONGEST_MS);
    return () => clearTimeout(timer);
  }, [state]);

  const close = () => desktopBridge()?.dictation?.close();
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.isComposing) return;
      event.preventDefault();
      desktopBridge()?.dictation?.close();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, []);

  const recording = state === "recording";
  const status = ending
    ? reasonText(ending, text)
    : error
      || (busy
        ? rewriting ? text("Rewriting…", "正在改写…") : text("Writing…", "正在输入…")
        : state === "finishing"
          ? text("Transcribing…", "正在转写…")
          : state === "starting"
            ? text("Opening the microphone…", "正在打开麦克风…")
            : "");
  const trouble = Boolean(ending ? run.refused : error);
  const closeButton = (
    <Button type="button" variant="ghost" size="icon-sm" className={cn(NO_DRAG, "shrink-0 rounded-full text-text-muted")}
      aria-label={text("Close", "关闭")} onClick={close}>
      <X aria-hidden="true" />
    </Button>
  );
  const strip = recording ? <div className={STRIP_ROOM}><VoiceStrip state={state} levels={voice.levels} /></div> : null;

  if (!rewriting || ending) {
    const words = input.trim();
    const listening = run.app
      ? text(`Listening. The text goes to ${run.app}.`, `正在听，文字将写入 ${run.app}。`)
      : text("Listening", "正在听");
    return (
      <div className={cn(SURFACE, "flex min-h-[44px] w-[340px] items-center gap-[6px] py-[6px] pr-[6px] pl-[14px]", status ? "rounded-xl" : "rounded-full")} data-dictation={run.mode}>
        <span
          className={cn("min-w-0 flex-1", status ? "line-clamp-4 text-fs-xs" : "truncate", trouble ? "text-destructive" : status || !words ? "text-text-muted" : "text-text-primary")}
          role={trouble ? "alert" : "status"}
          data-tip={status || words || listening}
        >
          {/* The newest words stay in view. */}
          {status || (words.length > 24 ? `…${words.slice(-24)}` : words) || listening}
        </span>
        {ending ? null : strip}
        {recording && !ending ? (
          <Button type="button" size="icon-sm" className={cn(NO_DRAG, "shrink-0 rounded-full")}
            aria-label={text("Finish and write the text", "结束并写入文字")} onClick={finish}>
            <Check aria-hidden="true" />
          </Button>
        ) : null}
        {closeButton}
      </div>
    );
  }

  return (
    <div ref={boxRef} className={cn(SURFACE, "flex h-[132px] w-[460px] flex-col gap-[4px] rounded-xl p-[12px]")} data-dictation="rewrite">
      <div className="flex h-[28px] items-center gap-[6px] text-text-muted">
        <SolarIcon name="text-selection" size={14} className="shrink-0" />
        <span className="min-w-0 flex-1 truncate" data-tip={run.selection.trim().slice(0, 300)}>
          {run.copied ? text("Copied text: ", "已复制的文字：") : null}{run.selection.trim()}
        </span>
        {closeButton}
      </div>
      <Textarea
        ref={fieldRef}
        autoFocus
        rows={1}
        value={input}
        disabled={busy}
        className={cn(NO_DRAG, "h-[48px] min-h-[48px] resize-none select-text")}
        placeholder={text("Say or type what to change", "说出或输入要怎样修改")}
        aria-label={text("What to change", "修改要求")}
        onChange={(event) => {
          // Typing takes over from the microphone; what was said stays.
          if (state === "recording" || state === "starting") stop();
          setInput(event.target.value);
        }}
        onKeyDown={(event) => {
          if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
          event.preventDefault();
          finish();
        }}
      />
      <div className="flex h-[28px] items-center gap-[6px]">
        <Button type="button" variant="ghost" size="icon-sm" disabled={busy || state === "finishing"}
          className={cn(NO_DRAG, "shrink-0", recording && "text-(--recording-red)")}
          aria-pressed={recording}
          aria-label={recording ? text("Stop voice input", "停止语音输入") : text("Voice input", "语音输入")}
          onClick={() => { if (state === "idle") { setError(""); void start(); } else stop(); }}>
          <Mic aria-hidden="true" />
        </Button>
        {strip}
        <span className={cn("min-w-0 flex-1 truncate", error ? "text-destructive" : "text-text-muted")}
          role={error ? "alert" : "status"} data-tip={status || undefined}>
          {status}
        </span>
        <Button type="button" size="sm" className={cn(NO_DRAG, "shrink-0")} disabled={busy || (state === "idle" && !said)} onClick={finish}>
          {text("Rewrite", "改写")}
        </Button>
      </div>
    </div>
  );
}

export default function DictationPage() {
  const [run, setRun] = useState<DictationRun | null>(null);

  useEffect(() => {
    document.documentElement.style.background = "transparent";
    document.body.style.background = "transparent";
    const bridge = desktopBridge()?.dictation;
    if (!bridge) return;
    let live = true;
    const unsubscribe = bridge.onRun((next) => { live = false; setRun(next); });
    // The first run opens before this page listens.
    void bridge.current().then((current) => { if (live && current) setRun(current); });
    return () => { live = false; unsubscribe(); };
  }, []);

  return (
    <div className="fixed inset-0 grid place-items-center">
      {run ? <DictationBox key={run.id} run={run} /> : null}
    </div>
  );
}
