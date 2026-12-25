"use client";

import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { MessageSquarePlus } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { useEffectEvent } from "@/lib/hooks/use-effect-event";
import { useDocumentChat } from "@/lib/chat/resources/target-chat";
import type { PickedPlace } from "@/lib/documents/document-places";
import { Button } from "@/components/ui/button";
import { Popover, PopoverAnchor, PopoverContent, PopoverTitle } from "@/components/ui/popover";
import { Textarea } from "@/components/ui/textarea";
import styles from "./document-places.module.css";

/** How the previews of a document ask a conversation for a change; the document's window makes it. */
export interface DocumentRequests {
  /** The conversation the document was opened from; it gets the request while it is open. */
  openedFrom?: string;
  /** The text typed so far; the previews are made anew when the document changes. */
  typed: { read(): string; keep(value: string): void };
  /** "" once the conversation has the request, else why it has not. */
  ask(place: PickedPlace, request: string, how: "send" | "add"): Promise<string>;
}

const GAP = 6;
const OFFER_HEIGHT = 36;

/** What is offered for the picked place: a button beside it, and from there the field for the request. The text
 *  typed stays while another place is picked. */
export function PlaceRequest({ at, anchor, bounds, writing, onWriting, onDone, range, onClosed, elsewhere, requests }: {
  at: PickedPlace | null;
  /** Where the place is on the screen now. */
  anchor: () => DOMRect | null;
  /** The scrolled area it lies in; the button goes away with the place. */
  bounds: () => DOMRect | null;
  writing: boolean;
  onWriting: (writing: boolean) => void;
  /** The conversation has the request. */
  onDone: () => void;
  /** On a touch screen, which has no Shift+click: takes everything up to the place that is tapped next. */
  range?: { waiting: boolean; start: () => void };
  /** The field was closed and nothing else took the focus. */
  onClosed?: () => void;
  /** Leaves this place for another one. */
  elsewhere?: () => void;
  requests: DocumentRequests;
}) {
  const { text } = useTranslation();
  const [request, setRequest] = useState(() => requests.typed.read());
  const write = (value: string) => { requests.typed.keep(value); setRequest(value); };
  const [busy, setBusy] = useState(false);
  const chat = useDocumentChat(requests.openedFrom);
  const [problem, setProblem] = useState("");
  const [spot, setSpot] = useState<{ left: number; top: number } | null>(null);
  const offered = Boolean(at) && !writing;
  const place = useEffectEvent(() => {
    const [rect, area] = [anchor(), bounds()];
    if (!rect || !area || rect.bottom < area.top || rect.top > area.bottom) return setSpot(null);
    const above = rect.top - OFFER_HEIGHT - GAP;
    setSpot({
      left: Math.max(area.left + GAP, Math.min(rect.left, area.right - 200)),
      top: above >= area.top ? above : Math.min(rect.bottom + GAP, area.bottom - OFFER_HEIGHT - GAP),
    });
  });
  useEffect(() => {
    if (!offered) return;
    const frame = requestAnimationFrame(place);
    window.addEventListener("scroll", place, true);
    window.addEventListener("resize", place);
    return () => { cancelAnimationFrame(frame); window.removeEventListener("scroll", place, true); window.removeEventListener("resize", place); };
  }, [offered, at]);
  const virtual = useMemo(() => ({ current: { getBoundingClientRect: () => anchor() ?? new DOMRect() } }), [anchor]);

  async function submit(how: "send" | "add") {
    if (!at || !request.trim() || busy) return;
    setBusy(true);
    const failed = await requests.ask(at, request, how).catch((failure: unknown) => failure instanceof Error ? failure.message : String(failure));
    setBusy(false);
    setProblem(failed);
    if (!failed) { write(""); onDone(); }
  }

  if (!at) return null;
  return <>
    {offered && spot ? createPortal(
      <div className={styles.offer} style={spot} onPointerDown={(event) => event.preventDefault()}>
        <Button type="button" variant="ghost" size="sm" onClick={() => onWriting(true)}>
          <MessageSquarePlus size={14} aria-hidden="true" />{text("Ask for a change", "请求修改")}
        </Button>
        {!range ? null : range.waiting ? <span role="status" className="flex items-center px-2 text-fs-xs text-(--text-muted)">{text("Tap the last one", "请点按最后一处")}</span>
          : <Button type="button" variant="ghost" size="sm" onClick={range.start}>{text("Select a range", "选择一段")}</Button>}
      </div>, document.body) : null}
    <Popover open={writing} onOpenChange={onWriting}>
      <PopoverAnchor virtualRef={virtual} />
      <PopoverContent align="start" collisionPadding={12} hideWhenDetached={false} className="w-80 max-w-[calc(100vw-24px)]"
        onCloseAutoFocus={(event) => { event.preventDefault(); if (document.activeElement === document.body) onClosed?.(); }} aria-label={text("Ask for a change", "请求修改")}>
        <PopoverTitle>{text(at.label[0], at.label[1])}</PopoverTitle>
        {(at.selection ?? at.words).trim() ? <blockquote className={styles.words}>{at.selection ?? at.words}</blockquote> : null}
        <Textarea
          value={request}
          aria-label={text("What should change?", "要改什么？")}
          placeholder={text("What should change?", "要改什么？")}
          className="max-h-48"
          onChange={(event) => { write(event.target.value); setProblem(""); }}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
            event.preventDefault();
            void submit(chat ? "send" : "add");
          }}
        />
        {problem ? <p role="alert" className="m-0 text-fs-xs text-(--error-document)">{problem}</p> : null}
        <p className="m-0 text-fs-xs text-(--text-muted)">{chat
          ? chat.title ? text(`Goes to “${chat.title}”.`, `发送到“${chat.title}”。`) : text("Goes to the open conversation.", "发送到当前打开的对话。")
          : text("No conversation is open. The request opens in a new one, ready to send.", "没有打开的对话。请求会放进一个新对话，等你发送。")}</p>
        <div className="flex flex-wrap justify-end gap-2">
          {elsewhere ? <Button type="button" variant="ghost" size="sm" className="mr-auto" onClick={elsewhere}>{text("Another place", "选择其他位置")}</Button> : null}
          {chat ? <Button type="button" variant="elevated" size="sm" disabled={busy || !request.trim()} onClick={() => void submit("add")}
            data-tip={text("Collect several changes in the message box, then send them together", "先把多处修改放进输入框，再一起发送")}>
            {text("Add to message", "加入消息")}</Button> : null}
          <Button type="button" size="sm" disabled={busy || !request.trim()} onClick={() => void submit(chat ? "send" : "add")}>
            {chat ? text("Send", "发送") : text("Open in a new chat", "在新对话中打开")}</Button>
        </div>
      </PopoverContent>
    </Popover>
  </>;
}
