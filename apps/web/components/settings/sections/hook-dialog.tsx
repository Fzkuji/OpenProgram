"use client";

/** One hook, added or edited: when it runs, for which tools, and what it runs. */
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { useTranslation } from "@/lib/i18n";
import { HOOK_EVENTS, hookEvent, hookKind, type HookEntry, type HookKind } from "@/lib/settings/hooks";

/** What each kind of hook keeps of its text; the other two go when the kind changes. */
const TEXT_FIELD = { command: "command", http: "url", prompt: "prompt", agent: "prompt" } as const satisfies Record<HookKind, string>;
const DEFAULT_SECONDS = 60;

export interface HookPlace { event: string; entry: HookEntry }

export function HookDialog({ hook, onSave, onClose }: {
  /** The hook to edit, null for a new one. */
  hook: HookPlace | null;
  /** Saves it and answers with why it could not be, "" when it is saved. */
  onSave: (hook: HookPlace) => Promise<string>;
  onClose: () => void;
}) {
  const { text } = useTranslation();
  const [event, setEvent] = useState(hook?.event ?? "tool.before");
  const [entry, setEntry] = useState<HookEntry>(hook?.entry ?? { command: "" });
  const [seconds, setSeconds] = useState(String(hook?.entry.timeout ?? ""));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const kind = hookKind(entry);
  const field = TEXT_FIELD[kind];
  const about = hookEvent(event);
  const written = (entry[field] ?? "").trim();
  const set = (part: Partial<HookEntry>) => setEntry((now) => ({ ...now, ...part }));
  // An event another program or an application added is kept as it is.
  const listed = HOOK_EVENTS.some(({ id }) => id === event);
  const events = listed ? HOOK_EVENTS : [...HOOK_EVENTS, about];
  // Nothing reads an answer there, so a rule would never be asked for.
  const unread = listed && !about.answers;
  const idleRule = unread && kind === "prompt";
  // An event of a call the permission rule in `if` can name.
  const conditional = Boolean(about.tool && about.answers);
  const wrongSeconds = seconds.trim() !== "" && !/^[1-9]\d*$/.test(seconds.trim());
  const cursor = Boolean(entry.cursor_event);

  async function save() {
    const clean: HookEntry = { ...entry, [field]: written };
    for (const other of ["command", "url", "prompt"] as const) if (other !== field) delete clean[other];
    if (kind === "command") delete clean.type; else clean.type = kind;
    if (kind !== "command") for (const key of ["args", "shell", "cwd"] as const) delete clean[key];
    if (kind === "prompt") delete clean.async;
    if (kind !== "http") delete clean.headers;
    if (kind !== "agent") for (const key of ["max_turns", "model"] as const) delete clean[key];
    if (seconds.trim()) clean.timeout = Number(seconds); else delete clean.timeout;
    if (listed && !conditional && !cursor) delete clean.if;
    for (const key of ["matcher", "if", "cwd"] as const) if (!String(clean[key] ?? "").trim()) delete clean[key];
    if (about.stopsNothing || unread) delete clean.fail_closed;
    for (const key of ["async", "fail_closed"] as const) if (!clean[key]) delete clean[key];
    setSaving(true);
    const why = await onSave({ event, entry: clean });
    setSaving(false);
    if (why) setError(why); else onClose();
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[560px]">
        <DialogHeader>
          <DialogTitle>{hook ? text("Edit hook", "编辑 hook") : text("Add hook", "添加 hook")}</DialogTitle>
          <DialogDescription>
            {text(
              "It gets the event as JSON on its standard input. A command that ends with code 2 refuses the action, and what it writes to standard error is the reason.",
              "它从标准输入得到 JSON 格式的事件。命令以退出码 2 结束时拒绝该操作，写到标准错误的内容作为理由。",
            )}
          </DialogDescription>
        </DialogHeader>
        <form
          id="hook-form"
          className="flex min-h-0 flex-col gap-4 overflow-y-auto px-1 py-1"
          onSubmit={(e) => { e.preventDefault(); if (written && !wrongSeconds && !idleRule && !saving) void save(); }}
        >
          <div className="flex flex-col gap-2">
            <Label>{text("Runs", "运行时机")}</Label>
            {cursor ? (
              <p className="text-fs-base text-text-muted">
                {text(`${entry.cursor_event}, as in Cursor`, `${entry.cursor_event}，与 Cursor 中相同`)}
              </p>
            ) : (
              <SimpleSelect
                label={text("Runs", "运行时机")}
                value={event}
                onValueChange={setEvent}
                options={events.map((one) => ({
                  value: one.id, label: one.claude ? `${text(one.en, one.zh)} (${one.claude})` : text(one.en, one.zh),
                }))}
              />
            )}
          </div>
          <div className="flex flex-col gap-2">
            <Label>{text("What it is", "类型")}</Label>
            <SimpleSelect
              label={text("What it is", "类型")}
              value={kind}
              onValueChange={(value) => set({ type: value as HookEntry["type"], [TEXT_FIELD[value as typeof kind]]: written })}
              options={[
                { value: "command", label: text("A command on this computer", "这台电脑上的命令") },
                ...(cursor ? [] : [{ value: "http", label: text("A web address the event is sent to", "接收事件的网址") }]),
                ...(about.answers || kind === "prompt" ? [{ value: "prompt", label: text("A rule a model decides by", "由模型判断的规则") }] : []),
                ...(cursor ? [] : [{ value: "agent", label: text("A check by a sub-agent that only reads", "由只读子 Agent 执行的检查") }]),
              ]}
            />
            {idleRule ? (
              <p role="alert" className="text-fs-xs text-destructive">
                {text(
                  "Nothing can be refused at this event, so a rule would not be checked. Choose another event, or a command or web address.",
                  "这个时机不能拒绝任何操作，规则不会被检查。请选择其他时机，或改用命令或网址。",
                )}
              </p>
            ) : null}
          </div>
          <div className="flex flex-col gap-2">
            <Label htmlFor="hook-text">
              {kind === "command" ? text("Command", "命令") : kind === "http" ? text("Address", "网址")
                : kind === "prompt" ? text("Rule", "规则") : text("What it checks", "检查内容")}
            </Label>
            <Textarea
              id="hook-text"
              autoFocus
              spellCheck={field === "prompt"}
              className={field === "prompt" ? "min-h-20" : "min-h-14 font-mono"}
              value={entry[field] ?? ""}
              onChange={(e) => set({ [field]: e.target.value })}
            />
            {entry.args?.length ? (
              <p className="text-fs-xs text-text-muted">
                {text(`Its arguments: ${entry.args.join(" ")}`, `参数：${entry.args.join(" ")}`)}
              </p>
            ) : null}
          </div>
          {about.tool || about.files || entry.matcher ? (
            <div className="flex flex-col gap-2">
              <Label htmlFor="hook-matcher">
                {about.tool ? text("Tools (empty: every tool)", "工具（留空表示所有工具）")
                  : about.files ? text("File names (empty: every file)", "文件名（留空表示所有文件）")
                    : text("Only for (empty: always)", "仅用于（留空表示始终）")}
              </Label>
              <Input type="text" id="hook-matcher" className="font-mono" spellCheck={false}
                placeholder={about.tool ? "Bash|Edit" : about.files ? "package.json" : undefined}
                value={entry.matcher ?? ""} onChange={(e) => set({ matcher: e.target.value })} />
            </div>
          ) : null}
          {conditional && !cursor ? (
            <div className="flex flex-col gap-2">
              <Label htmlFor="hook-if">{text("Only for calls like (a permission rule)", "仅用于这类调用（权限规则）")}</Label>
              {/* one language: an example to type */}
              <Input type="text" id="hook-if" className="font-mono" spellCheck={false} placeholder="Bash(git *)"
                value={entry.if ?? ""} onChange={(e) => set({ if: e.target.value })} />
            </div>
          ) : null}
          {kind === "command" && !entry.args ? (
            <div className="flex flex-col gap-2">
              <Label>{text("Written for", "命令语言")}</Label>
              <SimpleSelect
                label={text("Written for", "命令语言")}
                value={entry.shell ?? "bash"}
                onValueChange={(value) => set({ shell: value as HookEntry["shell"] })}
                options={[{ value: "bash", label: "bash" }, { value: "powershell", label: "PowerShell" }]}
              />
            </div>
          ) : null}
          <div className="flex flex-col gap-2">
            <Label htmlFor="hook-seconds">{text("Time limit in seconds", "时间上限（秒）")}</Label>
            <Input type="text" id="hook-seconds" inputMode="numeric" placeholder={String(DEFAULT_SECONDS)} aria-invalid={wrongSeconds}
              value={seconds} onChange={(e) => setSeconds(e.target.value)} />
            {wrongSeconds ? (
              <p role="alert" className="text-fs-xs text-destructive">{text("Enter a whole number of seconds.", "请输入整数秒数。")}</p>
            ) : null}
          </div>
          {about.answers && !about.stopsNothing ? (
            <label className="flex items-center justify-between gap-3 text-fs-base text-text-primary">
              {text("Refuse when it cannot run, fails or takes too long", "无法运行、出错或超时时拒绝")}
              <Switch checked={entry.fail_closed === true} onCheckedChange={(on) => set({ fail_closed: on })} />
            </label>
          ) : null}
          {error ? <p role="alert" className="text-fs-xs text-destructive">{error}</p> : null}
        </form>
        <DialogFooter>
          <Button variant="ghost" onClick={onClose}>{text("Cancel", "取消")}</Button>
          <Button type="submit" form="hook-form" disabled={!written || wrongSeconds || idleRule || saving}>
            {saving ? text("Saving…", "正在保存…") : text("Save", "保存")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
