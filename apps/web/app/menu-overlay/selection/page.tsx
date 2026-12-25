"use client";

/**
 * The toolbar beside text selected in any program (apps/desktop/main/windows/selection-toolbar.js).
 *
 * First a row of buttons. "Translate" and "Explain" ask the last used model and
 * show its answer here; "Rewrite" and "Ask" hand the text to the dictation box
 * and to Quick Entry. The page tells the main process how large it is, which
 * places the window beside the selection and shows it.
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Check, Copy, MoreHorizontal, RotateCw, X } from "lucide-react";

import { SolarIcon, type SolarIconName } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { POPOVER_SURFACE } from "@/components/ui/menu/menu-styles";
import { Spinner } from "@/components/ui/spinner";
import { desktopBridge, type SelectionRun } from "@/lib/desktop/bridge/bridge-api";
import { translationLanguages } from "@/lib/desktop/selection-languages";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { cn } from "@/lib/utils";
import { insertReason, modelFailure } from "../_lib/insert-reasons";

/** The longest text the Worker takes (MAX_REWRITE_CHARS in routes/dictation.py). */
const LONGEST = 20_000;

type Kind = "translate" | "explain";

function Action({ glyph, label, focused = false, onClick }: { glyph: SolarIconName; label: string; focused?: boolean; onClick: () => void }) {
  return (
    <Button type="button" variant="ghost" size="sm" autoFocus={focused} onClick={onClick}>
      <SolarIcon name={glyph} size={14} aria-hidden="true" />
      {label}
    </Button>
  );
}

function SelectionToolbar({ run }: { run: SelectionRun }) {
  const { text, locale } = useTranslation();
  const bridge = desktopBridge()?.selectionToolbar;
  const [kind, setKind] = useState<Kind | null>(null);
  const [answer, setAnswer] = useState("");
  const [error, setError] = useState("");
  const [more, setMore] = useState(false);
  const [note, setNote] = useState("");
  const [copied, setCopied] = useState(false);
  const surface = useRef<HTMLDivElement>(null);
  const asking = useRef<AbortController | null>(null);
  const busy = kind !== null && !answer && !error;

  // The window follows what is drawn; the first size shows it.
  useLayoutEffect(() => {
    const node = surface.current;
    if (!node) return;
    // layout-read: a window that is not shown yet draws nothing, so no observer reports its first size.
    const report = () => bridge?.resize(run.id, { width: node.offsetWidth, height: node.offsetHeight });
    report();
    const observer = new ResizeObserver(report);
    observer.observe(node);
    return () => observer.disconnect();
  }, [bridge, run.id]);

  // Closing the toolbar ends the request.
  useEffect(() => () => asking.current?.abort(), []);

  const close = useCallback(() => bridge?.act(run.id, "close"), [bridge, run.id]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        close();
      } else if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
        const buttons = [...(surface.current?.querySelectorAll<HTMLButtonElement>("button:not(:disabled)") ?? [])];
        const at = buttons.indexOf(document.activeElement as HTMLButtonElement);
        const next = buttons[(at + (event.key === "ArrowRight" ? 1 : -1) + buttons.length) % buttons.length];
        if (at < 0 || !next) return;
        event.preventDefault();
        next.focus();
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [close]);

  async function answerWith(next: Kind) {
    asking.current?.abort();
    const controller = new AbortController();
    asking.current = controller;
    setKind(next);
    setAnswer("");
    setNote("");
    setCopied(false);
    setMore(false);
    if (run.selection.length > LONGEST) {
      setError(insertReason("too-long", text));
      bridge?.act(run.id, "answered");
      return;
    }
    setError("");
    bridge?.act(run.id, "answer");
    try {
      const languages = translationLanguages(run.translateTo, locale, navigator.languages ?? []);
      const reply = await jsonFetch<{ text: string }>("/api/selection/answer", {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({
          text: run.selection, kind: next,
          // An explanation is in the interface's language, whatever a translation is written in.
          ...(next === "translate" ? languages : { language: translationLanguages("", locale, []).language }),
        }),
      });
      if (controller.signal.aborted) return;
      setAnswer(reply.text);
    } catch (reason) {
      if (controller.signal.aborted) return;
      setError(modelFailure(reason, text));
    }
    bridge?.act(run.id, "answered");
  }

  async function replace() {
    // The line break at the end of a whole paragraph is selected with it and has to stay.
    const [before] = /^\s*/.exec(run.selection) ?? [""];
    const [after] = /\s*$/.exec(run.selection) ?? [""];
    const reason = await bridge?.replace(run.id, before + answer.trim() + after);
    if (reason) setNote(insertReason(reason, text));
  }

  const icon = (label: string, child: React.ReactNode, onClick: () => void, expanded?: boolean) => (
    <Button type="button" variant="ghost" size="icon-sm" className="shrink-0 text-text-muted" aria-label={label} data-tip={label}
      aria-expanded={expanded} onClick={onClick}>
      {child}
    </Button>
  );
  const closeButton = icon(text("Close", "关闭"), <X aria-hidden="true" />, close);

  if (!kind) {
    return (
      <div ref={surface} role="toolbar" aria-label={text("Selected text", "选中的文字")} data-selection-toolbar=""
        className={cn(POPOVER_SURFACE, "w-max select-none rounded-xl p-[4px] text-fs-sm")}
        onPointerEnter={() => bridge?.hover(true)} onPointerLeave={() => bridge?.hover(false)}>
        <div className="flex items-center gap-[2px]">
          <Action glyph="global" label={text("Translate", "翻译")} focused={run.keyboard} onClick={() => void answerWith("translate")} />
          <Action glyph="lightbulb-bolt" label={text("Explain", "解释")} onClick={() => void answerWith("explain")} />
          <Action glyph="pen" label={text("Rewrite", "改写")} onClick={() => bridge?.act(run.id, "rewrite")} />
          <Action glyph="chat-round-line" label={text("Ask", "提问")} onClick={() => bridge?.act(run.id, "ask")} />
          {icon(text("More", "更多"), <MoreHorizontal aria-hidden="true" />, () => setMore(!more), more)}
          {closeButton}
        </div>
        {more ? (
          <div className="mt-[4px] flex flex-col items-start border-t border-border-light pt-[4px]">
            {run.app ? <Action glyph="eye-closed" label={text(`Do not show in ${run.app}`, `不在 ${run.app} 中显示`)} onClick={() => bridge?.act(run.id, "exclude")} /> : null}
            <Action glyph="close-circle" label={text("Turn the toolbar off", "关闭选中文字工具栏")} onClick={() => bridge?.act(run.id, "disable")} />
            <Action glyph="settings" label={text("Settings", "设置")} onClick={() => bridge?.act(run.id, "settings")} />
          </div>
        ) : null}
      </div>
    );
  }

  const title = kind === "translate" ? text("Translation", "翻译") : text("Explanation", "解释");
  return (
    <div ref={surface} role="dialog" aria-label={title} data-selection-answer={kind}
      className={cn(POPOVER_SURFACE, "flex max-h-[420px] w-[420px] flex-col gap-[6px] rounded-xl p-[12px] text-fs-sm [-webkit-app-region:drag]")}>
      <div className="flex items-center gap-[6px] [&_button]:[-webkit-app-region:no-drag]">
        <span className="shrink-0 font-medium text-text-primary">{title}</span>
        <span className="min-w-0 flex-1 truncate text-text-muted">{run.selection.trim().replace(/\s+/g, " ").slice(0, 200)}</span>
        {closeButton}
      </div>
      <div className="min-h-[40px] flex-1 overflow-y-auto whitespace-pre-wrap break-words select-text text-text-primary [-webkit-app-region:no-drag]"
        aria-live="polite" aria-busy={busy}>
        {busy ? (
          <span className="inline-flex items-center gap-[8px] text-text-muted" role="status">
            <Spinner className="size-[14px]" />
            {kind === "translate" ? text("Translating…", "正在翻译…") : text("Explaining…", "正在解释…")}
          </span>
        ) : error ? <span role="alert" className="text-destructive">{error}</span> : answer}
      </div>
      {note ? <p role="status" className="text-fs-xs text-text-muted">{note}</p> : null}
      {busy ? null : (
        <div className="flex flex-wrap items-center gap-[6px] [&_button]:[-webkit-app-region:no-drag]">
          {answer ? (
            <>
              <Button type="button" variant="elevated" size="sm" onClick={() => { bridge?.copy(answer); setCopied(true); }}>
                {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
                {copied ? text("Copied", "已复制") : text("Copy", "复制")}
              </Button>
              {kind === "translate" ? (
                <Button type="button" variant="elevated" size="sm" onClick={() => void replace()}>{text("Replace the selection", "替换选中的文字")}</Button>
              ) : null}
            </>
          ) : null}
          <Button type="button" variant="ghost" size="sm" onClick={() => void answerWith(kind)}>
            <RotateCw aria-hidden="true" />
            {text("Try again", "重试")}
          </Button>
          <Action glyph="chat-round-line" label={text("Ask", "提问")} onClick={() => bridge?.act(run.id, "ask")} />
        </div>
      )}
    </div>
  );
}

export default function SelectionPage() {
  const [run, setRun] = useState<SelectionRun | null>(null);

  useEffect(() => {
    document.documentElement.style.background = "transparent";
    document.body.style.background = "transparent";
    const bridge = desktopBridge()?.selectionToolbar;
    if (!bridge) return;
    const unsubscribe = bridge.onRun(setRun);
    void bridge.ready();
    return unsubscribe;
  }, []);

  return (
    <div className="fixed inset-0 grid place-items-center">
      {run ? <SelectionToolbar key={run.id} run={run} /> : null}
    </div>
  );
}
