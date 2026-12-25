"use client";

/**
 * What differs between this computer and a paired one, and what becomes of
 * each item, before anything is written. The person ticks the kinds to
 * share, chooses where both have a different one, and can keep any item
 * different. "Make them the same" carries it out and leaves it on.
 */
import { useEffect, useState } from "react";
import { ArrowLeft, ArrowRight, ChevronRight } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { SimpleSelect } from "@/components/ui/select";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import {
  compareSetup, failureWords, itemDifference, ITEM_KINDS, kindWords, noticeWords, reasonWords, sameSetup,
  type CompareRow, type Comparison, type ItemChoice, type ItemKind, type OwnComputer,
} from "@/lib/own-computers/own-computers";
import { cn } from "@/lib/utils";

export function SameSetupDialog({ computer, onClose }: { computer: OwnComputer; onClose: () => void }) {
  const { text } = useTranslation();
  const [kinds, setKinds] = useState<ItemKind[]>(computer.kinds);
  const [found, setFound] = useState<Comparison | null>(null);
  const [failure, setFailure] = useState("");
  const [choices, setChoices] = useState<Record<string, ItemChoice>>({});
  const [busy, setBusy] = useState(false);
  const [round, setRound] = useState(0);
  const name = computer.name;
  const asked = kinds.join(" ");

  const question = [computer.id, asked, round].join("\n");
  const [drawnQuestion, setDrawnQuestion] = useState(question);
  if (drawnQuestion !== question) {
    setDrawnQuestion(question);
    setFound(null);
    setFailure("");
  }
  useEffect(() => {
    let current = true;
    if (!asked) return;
    compareSetup(computer.id, asked.split(" ") as ItemKind[])
      .then((answer) => { if (current) setFound(answer); })
      .catch((error: unknown) => { if (current) setFailure(failureWords(error, name, text)); });
    return () => { current = false; };
    // Asked again when the kinds change or somebody presses Try again; a change of language needs no new answer.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [question]);

  const rows = found?.rows ?? [];
  const goes = rows.filter((row) => row.action !== "stay");
  const stays = rows.filter((row) => row.action === "stay");
  const open = goes.filter((row) => row.action === "choose" && !choices[row.id]).length;

  async function carryOut() {
    setBusy(true);
    try {
      const done = await sameSetup(computer.id, { kinds, choices, on: true });
      const changed = (done.sent ?? 0) + (done.fetched ?? 0);
      showToast(done.refused?.length
        ? text(`${changed} updated. ${done.refused.length} could not be written.`, `已更新 ${changed} 项，${done.refused.length} 项无法写入。`)
        : text(`This computer and ${name} have the same setup`, `这台电脑与 ${name} 的配置已相同`), done.refused?.length ? { tone: "warn" } : {});
      onClose();
    } catch (error) {
      setFailure(failureWords(error, name, text));
      setBusy(false);
    }
  }

  return (
    <Dialog open onOpenChange={(next) => { if (!next && !busy) onClose(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[640px]">
        <DialogHeader>
          <DialogTitle>{text(`Same setup as ${name}`, `与 ${name} 使用相同配置`)}</DialogTitle>
          <DialogDescription>
            {text("Nothing is changed until you agree. Every change can be undone in Devices.", "你同意之前不会有任何改动。每次改动都可以在“设备”中撤销。")}
          </DialogDescription>
        </DialogHeader>

        <fieldset className="flex flex-wrap gap-x-5 gap-y-2" disabled={busy}>
          <legend className="sr-only">{text("What is shared", "共享哪些内容")}</legend>
          {ITEM_KINDS.map((kind) => (
            <label key={kind} className="flex items-center gap-2 text-fs-base text-text-primary">
              <Checkbox
                checked={kinds.includes(kind)}
                onCheckedChange={(on) => setKinds((now) => ITEM_KINDS.filter((each) => (each === kind ? on === true : now.includes(each))))}
              />
              {kindWords(kind, text)}
            </label>
          ))}
        </fieldset>

        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto pr-1">
          {!asked ? <p className="py-4 text-fs-base text-text-muted">{text("Choose what to share.", "请选择要共享的内容。")}</p> : null}
          {failure ? (
            <div className="flex flex-wrap items-center justify-between gap-3 py-2">
              <p role="alert" className="min-w-0 flex-1 text-fs-base text-destructive">{failure}</p>
              <Button variant="elevated" disabled={busy} onClick={() => setRound((n) => n + 1)}>{text("Try again", "重试")}</Button>
            </div>
          ) : null}
          {asked && !found && !failure ? <DelayedLoading delayMs={180} rows={4} /> : null}
          {found?.notices.map((notice) => (
            <p key={notice} className="text-fs-base text-text-muted">{noticeWords(notice, name, text)}</p>
          ))}
          {found && !goes.length ? (
            <p className="py-2 text-fs-base text-text-muted">
              {text(`Nothing has to change. ${found.same} items are the same.`, `没有需要改动的内容。${found.same} 项相同。`)}
            </p>
          ) : null}
          {ITEM_KINDS.map((kind) => {
            const own = goes.filter((row) => row.kind === kind);
            return own.length ? (
              <section key={kind} className="flex flex-col gap-1">
                <h4 className="text-fs-sm font-medium text-text-muted">{kindWords(kind, text)}</h4>
                {own.map((row) => (
                  <DifferenceRow key={row.id} row={row} computer={computer} disabled={busy} choice={choices[row.id]}
                    onChoice={(choice) => setChoices((now) => {
                      const next = { ...now };
                      if (choice) next[row.id] = choice; else delete next[row.id];
                      return next;
                    })} />
                ))}
              </section>
            ) : null;
          })}
          {stays.length ? (
            <section className="flex flex-col gap-1">
              <h4 className="text-fs-sm font-medium text-text-muted">{text("Stays different", "保持不同")}</h4>
              {stays.map((row) => (
                <DifferenceRow key={row.id} row={row} computer={computer} disabled={busy} choice={choices[row.id]}
                  onChoice={(choice) => setChoices((now) => {
                    const next = { ...now };
                    if (choice) next[row.id] = choice; else delete next[row.id];
                    return next;
                  })} />
              ))}
            </section>
          ) : null}
        </div>

        <DialogFooter>
          {open ? (
            <span className="mr-auto self-center text-fs-sm text-text-muted">
              {text(`${open} without a choice ${open === 1 ? "waits" : "wait"}`, `${open} 项未选择，将等待处理`)}
            </span>
          ) : null}
          <Button variant="ghost" disabled={busy} onClick={onClose}>{text("Cancel", "取消")}</Button>
          <Button disabled={busy || !found} onClick={() => void carryOut()}>
            {busy ? text("Working…", "正在处理…") : computer.on ? text("Make them the same", "使两台相同") : text("Turn on", "开启")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** One item: what becomes of it, the choice, and both texts when it is opened. */
function DifferenceRow({ row, computer, choice, onChoice, disabled }: {
  row: CompareRow; computer: OwnComputer; choice?: ItemChoice; onChoice: (choice: ItemChoice | "") => void; disabled: boolean;
}) {
  const { text, locale } = useTranslation();
  const [open, setOpen] = useState(false);
  const [both, setBoth] = useState<{ here: string; there: string } | null>(null);
  const [failure, setFailure] = useState("");
  const name = computer.name;
  const label = (locale === "zh" && row.label_zh) || row.label;
  const removes = row.action === "send" ? !row.on_here : row.action === "fetch" ? !row.on_there : false;
  const what = row.action === "stay" ? reasonWords(row.reason, row.message, name, text)
    : row.action === "choose" ? text("Different on both", "两台不同")
    : row.action === "send"
      ? removes ? text(`Removed on ${name}`, `从 ${name} 上移除`) : text(`Goes to ${name}`, `发送到 ${name}`)
      : removes ? text("Removed here", "从这台电脑移除") : text("Comes here", "接收到这台电脑");
  const apart = row.reason === "apart";
  const options = row.action === "choose" || apart
    ? [
      { value: "", label: apart ? text("Keep different", "保持不同") : text("Choose…", "请选择…") },
      ...(row.on_here || apart ? [{ value: "here", label: row.on_here ? text("This computer's", "使用这台电脑的") : text(`Remove on ${name}`, `从 ${name} 移除`) }] : []),
      ...(row.on_there || apart ? [{ value: "there", label: row.on_there ? text(`${name}'s`, `使用 ${name} 的`) : text("Remove here", "从这台电脑移除") }] : []),
      ...(apart ? [] : [{ value: "apart", label: text("Keep different", "保持不同") }]),
    ]
    : [{ value: "", label: text("Same on both", "两台相同") }, { value: "apart", label: text("Keep different", "保持不同") }];

  function toggle() {
    setOpen(!open);
    if (!open && !both) {
      setFailure("");
      itemDifference(computer.id, row.id).then(setBoth).catch((error: unknown) => setFailure(failureWords(error, name, text)));
    }
  }

  return (
    <div className="flex flex-col border-b border-border py-2 last:border-b-0">
      <div className="flex min-w-0 items-center gap-2">
        <Button variant="ghost" size="icon-sm" aria-expanded={open} aria-label={text(`Compare ${label}`, `比较 ${label}`)} onClick={toggle}>
          <ChevronRight className={cn("size-4 op-disclosure-chev", open && "rotate-90")} aria-hidden="true" />
        </Button>
        <div className="flex min-w-0 flex-1 flex-col">
          <span className="truncate text-fs-base text-text-primary">{label}</span>
          <span className={cn("flex items-center gap-1 text-fs-sm", removes ? "text-destructive" : "text-text-muted")}>
            {row.action === "send" ? <ArrowRight className="size-3 shrink-0" aria-hidden="true" /> : null}
            {row.action === "fetch" ? <ArrowLeft className="size-3 shrink-0" aria-hidden="true" /> : null}
            <span className="min-w-0 [overflow-wrap:anywhere]">
              {what}
              {row.secrets.length ? text(` · without ${row.secrets.join(", ")}`, ` · 不含 ${row.secrets.join("、")}`) : ""}
            </span>
          </span>
        </div>
        {row.action !== "stay" || apart ? (
          <SimpleSelect size="sm" className="w-auto shrink-0" disabled={disabled} value={choice ?? ""} onValueChange={(value) => onChoice(value as ItemChoice | "")}
            aria-label={text(`What becomes of ${label}`, `${label} 如何处理`)} options={options} />
        ) : null}
      </div>
      <MotionDrawer open={open}>
        <div className="grid gap-3 py-2 sm:grid-cols-2">
          {failure ? <p role="alert" className="text-fs-sm text-destructive">{failure}</p> : (
            <>
              <Side title={text("This computer", "这台电脑")} content={both ? both.here : undefined} />
              <Side title={name} content={both ? both.there || (row.kind === "keys" ? row.there : "") : undefined} />
            </>
          )}
        </div>
      </MotionDrawer>
    </div>
  );
}

function Side({ title, content }: { title: string; content?: string }) {
  const { text } = useTranslation();
  return (
    <div className="flex min-w-0 flex-col gap-1">
      <span className="text-fs-sm font-medium text-text-muted">{title}</span>
      <pre className="max-h-48 overflow-auto rounded-md bg-bg-tertiary p-2 font-mono text-fs-xs whitespace-pre-wrap text-text-primary [overflow-wrap:anywhere]">
        {content === undefined ? text("Loading…", "正在读取…") : content || text("Not there", "没有")}
      </pre>
    </div>
  );
}
