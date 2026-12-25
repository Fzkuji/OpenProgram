"use client";

/**
 * A new pull request of the folder's branch: title, text, base branch and
 * whether it is a draft. It starts with what the branch's commits and the
 * repository's template give (pull_requests.prepare), and what was typed
 * stays when the window closes. Creating pushes the branch first.
 */
import { useEffect, useId, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { hostWords, type GitHost } from "@/lib/git/hosts";
import type { PullRequestDraft } from "@/lib/git/pull-requests";
import { useTranslation } from "@/lib/i18n";

import { keptDrafts, type KeptDraft } from "./kept-text";
import { ProblemCard } from "./problem-card";

/** Why no pull request can be created from here as things are. */
function blocked(draft: PullRequestDraft, service: string, text: (en: string, zh: string) => string): string | null {
  if (!draft.branch) return text("Check out a branch first: this folder is on a single commit.", "请先切换到一个分支：此文件夹当前停在单个提交上。");
  if (!draft.has_remote) return text("This repository has no origin remote.", "此仓库没有 origin 远端。");
  if (!draft.base) return text(`${service} has no other branch this one could go to. Create a feature branch and commit there.`, `${service} 上没有可以合并到的其他分支。请新建功能分支并在其中提交。`);
  if (!draft.commits) return text(`${draft.branch} has no commits that ${draft.base} does not have.`, `${draft.branch} 没有 ${draft.base} 之外的提交。`);
  return null;
}

export function PullRequestForm({ path, machineId, draft, host, reading, onBase, onRetry, onCreate, onOpen, onCommit }: {
  path: string;
  /** The machine `path` is on; not set for this one. */
  machineId?: string;
  draft: PullRequestDraft;
  host?: GitHost | null;
  reading: boolean;
  /** Read what the pull request starts with for another base branch. */
  onBase: (base: string) => void;
  onRetry: () => void;
  /** Resolves to whether it was created. */
  onCreate: (made: KeptDraft) => Promise<boolean>;
  onOpen: (number: number) => void;
  /** Let the agent commit what no commit has yet. */
  onCommit: () => void;
}) {
  const { text } = useTranslation();
  const { service, one, mark, zh, gap } = hostWords(draft.host ?? host);
  const id = useId();
  const key = `${machineId ? `${machineId}\u0000` : ""}${path}\u0000${draft.branch ?? ""}`;
  const [kept] = useState(() => keptDrafts.get(key));
  const [title, setTitle] = useState(kept?.title ?? draft.title);
  const [body, setBody] = useState(kept?.body ?? draft.body);
  const [asDraft, setAsDraft] = useState(kept?.draft ?? false);
  const [busy, setBusy] = useState(false);
  // What the last read offered: a text that is still that is replaced by the next one's.
  const offered = useRef({ title: kept ? null : draft.title, body: kept ? null : draft.body });
  useEffect(() => {
    if (offered.current.title !== null) setTitle(draft.title);
    if (offered.current.body !== null) setBody(draft.body);
  }, [draft.title, draft.body]);

  const wantsBase = useRef(kept?.base ?? null);
  useEffect(() => {
    const base = wantsBase.current;
    wantsBase.current = null;
    if (base && base !== draft.base && draft.bases.includes(base)) onBase(base);
  }, [draft.base, draft.bases, onBase]);

  /** The person wrote something here: only then is there anything to keep. */
  const written = () => offered.current.title === null || offered.current.body === null || asDraft;
  function keep(change: Partial<KeptDraft>) {
    keptDrafts.set(key, { title, body, base: draft.base, draft: asDraft, ...change });
  }

  async function create() {
    if (busy || !title.trim()) return;
    setBusy(true);
    if (await onCreate({ title, body, base: draft.base, draft: asDraft })) keptDrafts.forget(key);
    setBusy(false);
  }

  if (draft.existing) {
    const { number } = draft.existing;
    return (
      <div className="flex flex-wrap items-center gap-[8px] py-[12px]">
        <span className="min-w-0 flex-1">{text(`${draft.branch} already has an open ${one}, ${mark}${number}.`, `${draft.branch} 已有打开的${gap}${zh} ${mark}${number}。`)}</span>
        <Button type="button" onClick={() => onOpen(number)}>{text(`Open ${mark}${number}`, `打开 ${mark}${number}`)}</Button>
      </div>
    );
  }
  // Without gh or a sign-in, or at a service that is not supported, nothing can be created.
  if (draft.has_remote && ["gh_missing", "gh_signed_out", "gl_signed_out", "gl_token_refused", "gl_untrusted", "gl_no_server", "host_unknown", "host_unsupported"].includes(draft.problem?.code ?? "")) {
    return <ProblemCard refusal={draft.problem!} busy={reading} onRetry={onRetry} />;
  }
  const reason = blocked(draft, service, text);
  const commits = draft.commits_more ? `${draft.commits}+` : String(draft.commits);
  return (
    <form className="grid gap-[12px]" onSubmit={(event) => { event.preventDefault(); void create(); }}>
      {draft.problem && draft.has_remote ? <ProblemCard refusal={draft.problem} busy={reading} onRetry={onRetry} /> : null}
      {draft.bases.length ? (
        <div className="flex flex-wrap items-center gap-[8px]">
          <span className="min-w-0 truncate font-mono text-fs-xs" data-tip={draft.branch ?? undefined}>{draft.branch}</span>
          <span className="text-text-muted">{text("into", "合并到")}</span>
          <SimpleSelect
            className="w-[200px]"
            value={draft.base ?? ""}
            onValueChange={(base) => { if (written()) keep({ base }); onBase(base); }}
            disabled={busy || reading}
            aria-label={text("Base branch", "基础分支")}
            options={draft.bases.map((value) => ({ value, label: value }))}
          />
          {draft.commits ? (
            <span className="text-fs-xs text-text-muted">{text(`${commits} ${draft.commits === 1 ? "commit" : "commits"}`, `${commits} 个提交`)}</span>
          ) : null}
        </div>
      ) : null}
      {reason ? <p role="status">{reason}</p> : null}
      {draft.uncommitted ? (
        <div className="flex flex-wrap items-center gap-[8px] text-text-muted">
          <span className="min-w-0 flex-1">
            {text(`${draft.uncommitted} uncommitted ${draft.uncommitted === 1 ? "file is" : "files are"} not part of it.`, `${draft.uncommitted} 个未提交的文件不会包含在内。`)}
          </span>
          <Button type="button" size="sm" variant="elevated" onClick={onCommit}>{text("Commit with the agent…", "让 Agent 提交…")}</Button>
        </div>
      ) : null}
      {reason ? null : (
        <>
          <div className="grid gap-[4px]">
            <Label htmlFor={`${id}-title`}>{text("Title", "标题")}</Label>
            <Input id={`${id}-title`} value={title} maxLength={256} disabled={busy} required
              onChange={(event) => { offered.current.title = null; setTitle(event.target.value); keep({ title: event.target.value }); }} />
          </div>
          <div className="grid gap-[4px]">
            <Label htmlFor={`${id}-body`}>{text("Description", "说明")}</Label>
            <Textarea id={`${id}-body`} className="max-h-[40vh] min-h-[140px]" value={body} disabled={busy}
              onChange={(event) => { offered.current.body = null; setBody(event.target.value); keep({ body: event.target.value }); }}
              onKeyDown={(event) => {
                if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); void create(); }
              }} />
          </div>
          <div className="flex flex-wrap items-center gap-[10px]">
            <Switch id={`${id}-draft`} checked={asDraft} disabled={busy} onCheckedChange={(on) => { setAsDraft(on); keep({ draft: on }); }} />
            <Label htmlFor={`${id}-draft`} className="min-w-0 flex-1">{text("Create as a draft", "创建为草稿")}</Label>
            <Button type="submit" disabled={busy || reading || !title.trim()}>
              {busy ? text("Pushing and creating…", "正在推送并创建…") : asDraft ? text("Create draft", "创建草稿") : text(`Create ${one}`, `创建${gap}${zh}`)}
            </Button>
          </div>
          <p className="text-fs-xs text-text-muted">
            {text(`Pushes ${draft.branch} to origin and opens the ${one} on ${service}. You can close it in this window.`, `会把 ${draft.branch} 推送到 origin 并在 ${service} 上打开${gap}${zh}，之后可以在此窗口中关闭它。`)}
          </p>
        </>
      )}
    </form>
  );
}
