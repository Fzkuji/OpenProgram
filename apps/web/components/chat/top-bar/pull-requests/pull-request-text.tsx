"use client";

/**
 * What somebody wrote on GitHub or GitLab, and the pull request's own description with
 * the form that changes it. The text is rendered as an untrusted document:
 * raw HTML shows as text, an image is a link to it, and a link opens in the
 * browser, not in the app.
 */
import { useId, useState, type MouseEvent } from "react";

import mdStyles from "@/components/files/preview/markdown-preview.module.css";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { openInBrowser } from "@/lib/desktop/open-in-browser";
import { Markdown } from "@/lib/format-utils/markdown";
import { hostWords } from "@/lib/git/hosts";
import type { PullRequest } from "@/lib/git/pull-requests";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { keptEdits, type KeptEdit } from "./kept-text";
import type { Ask } from "./pull-request-detail";

export function Prose({ source }: { source: string }) {
  function follow(event: MouseEvent) {
    const href = (event.target as Element).closest?.("a[href]")?.getAttribute("href");
    if (!href || href.startsWith("#")) return;
    event.preventDefault();
    if (/^https?:\/\//i.test(href)) openInBrowser(href);
  }
  return (
    <div className={cn(mdStyles.document, mdStyles.compact, "[overflow-wrap:anywhere]")} onClick={follow}>
      <Markdown source={source} escapeRawHtml remoteImages={false} />
    </div>
  );
}

/** The title and the text, to be changed. What was typed stays until it is
 *  saved or given up; a change somebody else made meanwhile is said first. */
export function DescriptionForm({ pull, ask, reread, onDone }: {
  pull: PullRequest;
  ask: Ask;
  reread: () => Promise<void>;
  onDone: () => void;
}) {
  const { text } = useTranslation();
  const { service } = hostWords(pull.host);
  const id = useId();
  const now = { title: pull.title, body: pull.body_source ?? "" };
  const [edit, setEdit] = useState<KeptEdit>(() => keptEdits.get(pull.url) ?? { ...now, before: now });
  const [busy, setBusy] = useState(false);
  const moved = edit.before.title !== now.title || edit.before.body !== now.body;
  const dirty = edit.title !== now.title || edit.body !== now.body;

  function change(part: Partial<KeptEdit>) {
    const next = { ...edit, ...part };
    setEdit(next);
    keptEdits.set(pull.url, next);
  }
  function giveUp() {
    keptEdits.forget(pull.url);
    onDone();
  }
  async function save() {
    if (busy || !dirty || !edit.title.trim()) return;
    setBusy(true);
    if (await ask("git_pull_request_edit", { number: pull.number, title: edit.title, body: edit.body, before: now })) {
      keptEdits.forget(pull.url);
      await reread();
      onDone();
    }
    setBusy(false);
  }

  return (
    <form className="grid gap-[8px]" onSubmit={(event) => { event.preventDefault(); void save(); }}>
      {moved ? (
        <div className="flex flex-wrap items-center gap-[8px] rounded-md border p-[10px]" role="status">
          <span className="min-w-0 flex-1 basis-[220px]">
            {text(`Title or text changed on ${service} after you began. Saving replaces them with yours.`, `你开始编辑后，标题或说明在 ${service} 上有改动。保存会用你的文字替换它们。`)}
          </span>
          <Button type="button" size="sm" variant="elevated" disabled={busy} onClick={() => { keptEdits.forget(pull.url); setEdit({ ...now, before: now }); }}>
            {text("Start from the new text", "改用新的文字")}
          </Button>
        </div>
      ) : null}
      <div className="grid gap-[4px]">
        <Label htmlFor={`${id}-title`}>{text("Title", "标题")}</Label>
        <Input id={`${id}-title`} value={edit.title} maxLength={256} disabled={busy} required onChange={(event) => change({ title: event.target.value })} />
      </div>
      <div className="grid gap-[4px]">
        <Label htmlFor={`${id}-body`}>{text("Description", "说明")}</Label>
        <Textarea
          id={`${id}-body`}
          className="max-h-[40vh] min-h-[140px]"
          value={edit.body}
          disabled={busy}
          onChange={(event) => change({ body: event.target.value })}
          onKeyDown={(event) => {
            if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); void save(); }
          }}
        />
      </div>
      <div className="flex justify-end gap-[8px]">
        <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={giveUp}>{text("Discard", "放弃")}</Button>
        <Button type="submit" size="sm" disabled={busy || !dirty || !edit.title.trim()}>{busy ? text("Saving…", "正在保存…") : text("Save", "保存")}</Button>
      </div>
    </form>
  );
}
