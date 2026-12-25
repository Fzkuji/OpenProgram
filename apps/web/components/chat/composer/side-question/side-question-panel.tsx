"use client";

/** The card above the input box with the side questions of a conversation and
 *  their answers (lib/chat/side-question.ts), and a field to ask one. */
import { useEffect, useRef } from "react";
import { RotateCcw, Trash2, X } from "lucide-react";

import { MarkdownText } from "@/components/chat/messages/bubbles/markdown-text";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { Spinner } from "@/components/ui/spinner";
import { Textarea } from "@/components/ui/textarea";
import { askSideQuestion, askSideQuestionAgain, stopSideQuestion } from "@/lib/chat/side-question";
import {
  clearSideQuestions, setSideQuestionDraft, setSideQuestionsOpen, useSideQuestions, type SideQuestion,
} from "@/lib/chat/side-question-state";
import { useTranslation } from "@/lib/i18n";
import styles from "./side-question.module.css";

const NONE: SideQuestion[] = [];

export function SideQuestionPanel({ sessionId }: { sessionId: string }) {
  const { text } = useTranslation();
  const asked = useSideQuestions((s) => s.asked[sessionId] ?? NONE);
  const draft = useSideQuestions((s) => s.drafts[sessionId] ?? "");
  const setDraft = (value: string) => setSideQuestionDraft(sessionId, value);
  const list = useRef<HTMLDivElement>(null);
  const field = useRef<HTMLTextAreaElement>(null);
  const waited = asked.find((item) => !item.answer && !item.error);
  const waiting = !!waited;

  useEffect(() => { field.current?.focus(); }, []);
  useEffect(() => { list.current?.scrollTo({ top: list.current.scrollHeight }); }, [asked]);

  const close = () => {
    setSideQuestionsOpen(sessionId, false);
    document.querySelector<HTMLElement>(`[data-composer-session="${CSS.escape(sessionId)}"] textarea`)?.focus();
  };
  const ask = () => {
    if (waiting) return;
    if (askSideQuestion(sessionId, draft)) setDraft("");
  };

  return (
    <section className={styles.card} aria-label={text("Side question", "旁支提问")} data-side-question="">
      <header className="flex h-9 items-center gap-1.5 pl-3.5 pr-2">
        <span className={styles.title}>{text("Side question", "旁支提问")}</span>
        <span className={styles.sub}>
          {text("Not part of the conversation. The running task does not see it.", "不写入对话，正在运行的任务看不到。")}
        </span>
        {asked.length && !waiting ? (
          <Button variant="ghost" size="icon-xs" aria-label={text("Clear side questions", "清空旁支提问")} onClick={() => clearSideQuestions(sessionId)}>
            <Trash2 aria-hidden="true" />
          </Button>
        ) : null}
        <Button variant="ghost" size="icon-xs" aria-label={text("Close", "关闭")} onClick={close}>
          <X aria-hidden="true" />
        </Button>
      </header>
      {asked.length ? (
        <div className={styles.list} ref={list} role="log" aria-live="polite">
          {asked.map((item) => (
            <div key={item.id} className={`${styles.item} px-3.5 py-2.5`}>
              <p className={styles.question}>{item.question}</p>
              {item.answer ? (
                <>
                  <div className="mt-1.5 flex items-start gap-2 [&>:first-child]:min-w-0 [&>:first-child]:flex-1">
                    <MarkdownText text={item.answer} />
                    <CopyButton value={item.answer} label={text("Copy the answer", "复制回答")} />
                  </div>
                  {item.model ? (
                    <p className="mt-1 text-fs-xs text-text-muted" data-tip={item.model}>
                      {item.model.slice(item.model.indexOf("/") + 1)}
                    </p>
                  ) : null}
                </>
              ) : item.error ? (
                <div className="mt-1.5 flex items-start gap-2">
                  <p className={`${styles.error} min-w-0 flex-1`} role="alert">{item.error}</p>
                  {waiting ? null : (
                    <Button variant="ghost" size="xs" onClick={() => { askSideQuestionAgain(sessionId, item.id); field.current?.focus(); }}>
                      <RotateCcw aria-hidden="true" />
                      {text("Ask again", "重新提问")}
                    </Button>
                  )}
                </div>
              ) : (
                <p className={styles.waiting}><Spinner />{text("Answering…", "正在回答…")}</p>
              )}
            </div>
          ))}
        </div>
      ) : null}
      <div className={styles.ask}>
        <Textarea
          ref={field}
          rows={1}
          className="max-h-32 min-h-0"
          value={draft}
          aria-label={text("Side question", "旁支提问")}
          placeholder={asked.length
            ? text("Ask a follow-up…", "继续追问…")
            : text("Ask about this conversation…", "就这个对话提问…")}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === "Escape") {
              // Esc in the input box stops the turn; here it only closes the card.
              event.preventDefault();
              event.stopPropagation();
              close();
            } else if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              event.stopPropagation();
              ask();
            }
          }}
        />
        {waited ? (
          <Button size="sm" variant="elevated" onClick={() => { stopSideQuestion(sessionId, waited.id); field.current?.focus(); }}>
            {text("Stop", "停止")}
          </Button>
        ) : (
          <Button size="sm" disabled={!draft.trim()} onClick={ask}>{text("Ask", "提问")}</Button>
        )}
      </div>
    </section>
  );
}
