"use client";

import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Markdown } from "@/lib/format-utils/markdown";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { CAPSULE_GROOVE, CAPSULE_OPTION, CAPSULE_SCROLLER, CHOSEN_OPTION } from "@/components/ui/capsule";
import { ManagePage, ManagePageHeader } from "@/components/ui/manage-page";
import { SlidingThumb } from "@/components/ui/sliding-thumb";
import { Textarea } from "@/components/ui/textarea";
import { HoverTip } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import { skillQuery, type SkillDetail, type SkillScope } from "@/lib/abilities/skills-store";
import { useTranslation, type Locale } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";
import mdStyles from "@/components/files/preview/markdown-preview.module.css";
import styles from "./skills-page.module.css";
import { pushPath } from "@/lib/nav/shallow-nav";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { showToast } from "@/lib/format-utils/toast";
import { isAbort, isPermanent, keep, lastKept, readUntilAnswered } from "@/lib/abilities/kept-read";

type Tab = "skill" | "files" | "versions";

interface InvokeTraceEntry {
  ts: number;
  skill: string;
  query?: string;
  source: string;
  md_hash: string;
}

function encodePath(name: string): string {
  return name.split("/").map(encodeURIComponent).join("/");
}

const skillPath = (name: string) => `/api/skills/${encodePath(name)}`;
const traceKey = (name: string) => `${skillPath(name)}/invoke-trace`;
const fileUrl = (name: string, file: string, scope: SkillScope) =>
  `${skillPath(name)}/file?path=${encodeURIComponent(file)}${skillQuery(scope).replace("?", "&")}`;

/** The JSON answer; a failed one throws carrying its HTTP status, so a
 *  permanent answer (a skill that is not there answers 404) is not retried. */
async function readJson(url: string, init?: RequestInit): Promise<unknown> {
  const r = await fetch(url, init);
  if (!r.ok) throw Object.assign(new Error(`HTTP ${r.status}`), { status: r.status });
  return await r.json();
}

async function readDetail(key: string): Promise<SkillDetail> {
  return await readJson(key) as SkillDetail;
}

async function readTrace(name: string): Promise<InvokeTraceEntry[]> {
  const data = await readJson(traceKey(name), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ limit: 100 }),
  });
  return Array.isArray(data) ? data as InvokeTraceEntry[] : [];
}

function relTime(ms: number, locale: Locale): string {
  const diff = Date.now() - ms;
  if (diff < 0) return locale === "zh" ? "刚刚" : "just now";
  const sec = Math.floor(diff / 1000);
  if (locale === "zh") {
    if (sec < 60) return `${sec} 秒前`;
    const min = Math.floor(sec / 60);
    if (min < 60) return `${min} 分钟前`;
    const hr = Math.floor(min / 60);
    if (hr < 24) return `${hr} 小时前`;
    const d = Math.floor(hr / 24);
    if (d < 7) return `${d} 天前`;
    if (d < 30) return `${Math.floor(d / 7)} 周前`;
    if (d < 365) return `${Math.floor(d / 30)} 个月前`;
    return `${Math.floor(d / 365)} 年前`;
  }
  if (sec < 60) return `${sec}s ago`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}m ago`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr}h ago`;
  const d = Math.floor(hr / 24);
  if (d < 7) return `${d}d ago`;
  if (d < 30) return `${Math.floor(d / 7)}w ago`;
  if (d < 365) return `${Math.floor(d / 30)}mo ago`;
  return `${Math.floor(d / 365)}y ago`;
}

export function SkillDetailPage({ name, projectId = "", source = "" }: { name: string } & SkillScope) {
  const scopeQuery = skillQuery({ projectId, source });
  const detailKey = skillPath(name) + scopeQuery;
  const { t, text, locale } = useTranslation();
  const router = useRouter();
  const setComposerInput = useSessionStore((s) => s.setComposerInput);
  const currentSessionId = useSessionStore((s) => s.currentSessionId);
  // The kept detail draws at once; it is read again behind it.
  const [detail, setDetail] = useState<SkillDetail | null>(() => lastKept<SkillDetail>(detailKey) ?? null);
  const [tab, setTab] = useState<Tab>("skill");
  // Inline editor
  const [editing, setEditing] = useState(false);
  const [loadingEdit, setLoadingEdit] = useState(false);
  const [editText, setEditText] = useState("");
  const [saving, setSaving] = useState(false);
  const editRequestRef = useRef(0);
  // Files viewer
  const [openFile, setOpenFile] = useState<string | null>(null);
  const [fileContent, setFileContent] = useState<string | null>(null);
  const [fileError, setFileError] = useState<string | null>(null);
  // Invoke stats; null until they arrive. A server that refuses them
  // (an answer, not a load problem) leaves the Invocations field out.
  const [trace, setTrace] = useState<InvokeTraceEntry[] | null>(() => lastKept<InvokeTraceEntry[]>(traceKey(name)) ?? null);
  const [traceRefused, setTraceRefused] = useState(false);

  // A skill that is not there (deleted, renamed) goes back to the list.
  const routerRef = useRef(router);
  routerRef.current = router;
  useEffect(() => {
    const controller = new AbortController();
    editRequestRef.current += 1;
    setEditing(false);
    setLoadingEdit(false);
    setDetail(lastKept<SkillDetail>(detailKey) ?? null);
    readUntilAnswered(detailKey, () => readDetail(detailKey), controller.signal)
      .then(setDetail)
      .catch((cause) => {
        if (isAbort(cause)) return;
        console.warn(`[skills] detail read refused: ${name}`, cause);
        routerRef.current.replace("/skills");
      });
    return () => controller.abort();
  }, [name, detailKey]);

  // Invoke trace for the sidebar stats, read again quietly until it answers.
  useEffect(() => {
    const controller = new AbortController();
    setTrace(lastKept<InvokeTraceEntry[]>(traceKey(name)) ?? null);
    setTraceRefused(false);
    readUntilAnswered(traceKey(name), () => readTrace(name), controller.signal)
      .then(setTrace)
      .catch((cause) => {
        if (isAbort(cause)) return;
        console.warn(`[skills] invocation trace refused: ${name}`, cause);
        if (isPermanent(cause)) setTraceRefused(true);
      });
    return () => controller.abort();
  }, [name]);

  // Lazy-fetch a companion file when one is clicked
  useEffect(() => {
    if (!openFile || !detail) {
      setFileContent(null);
      setFileError(null);
      return;
    }
    let cancelled = false;
    setFileContent(null);
    setFileError(null);
    (async () => {
      try {
        const r = await fetch(fileUrl(detail.name, openFile, { projectId, source }));
        if (!r.ok) {
          const t = await r.text().catch(() => "");
          throw new Error(`HTTP ${r.status}: ${t.slice(0, 200)}`);
        }
        const data = await r.json() as { content?: unknown };
        if (!cancelled) setFileContent(typeof data.content === "string" ? data.content : "");
      } catch (e) {
        if (!cancelled) setFileError(String(e));
      }
    })();
    return () => { cancelled = true; };
  }, [openFile, detail, projectId, source]);

  const backLink = (
    <Button asChild variant="ghost" size="default">
      <Link href="/skills">← {t("nav.skills")}</Link>
    </Button>
  );

  if (!detail) {
    return (
      <ManagePage>
        <ManagePageHeader title={name} railToggle={backLink} />
        <div className="px-6 py-4 max-[760px]:px-4">
          <DelayedLoading rows={5} />
        </div>
      </ManagePage>
    );
  }

  const canDelete = ["project", "user", "remote-cache"].includes(detail.source);
  const installCmd = `openprogram skills install ${detail.name}`;
  // Best-effort: when the skill name has a namespace prefix it usually means
  // it came from a remote source; the prefix is the slug we'd reinstall from.
  const namespace = detail.name.includes("/") ? detail.name.split("/", 1)[0] : "";

  const doDelete = async () => {
    if (!(await confirmAction({
      title: text(`Delete skill "${detail.name}"?`, `删除技能“${detail.name}”？`),
      confirmLabel: text("Delete", "删除"),
      destructive: true,
    }))) return;
    try {
      const r = await fetch(detailKey, { method: "DELETE" });
      if (!r.ok) {
        const body = await r.text().catch(() => "");
        throw new Error(`HTTP ${r.status}${body ? `: ${body.slice(0, 200)}` : ""}`);
      }
      router.push("/skills");
    } catch (e) {
      showToast(text(`Delete failed: ${e}`, `删除失败：${e}`), { tone: "error" });
    }
  };

  const canEdit = ["project", "user", "remote-cache"].includes(detail.source);

  const startEdit = async () => {
    if (loadingEdit) return;
    // Fetch the raw SKILL.md first so frontmatter survives a save and async
    // resolution can never clobber early user keystrokes.
    const requestId = ++editRequestRef.current;
    setLoadingEdit(true);
    setTab("skill");
    let nextText = detail.body;
    try {
      const r = await fetch(fileUrl(detail.name, "SKILL.md", { projectId, source }));
      if (r.ok) {
        const data = await r.json() as { content?: unknown };
        if (typeof data?.content === "string" && data.content) nextText = data.content;
      }
    } catch {
      /* fall back to detail.body */
    } finally {
      if (editRequestRef.current === requestId) {
        setEditText(nextText);
        setEditing(true);
        setLoadingEdit(false);
      }
    }
  };

  const saveEdit = async () => {
    setSaving(true);
    try {
      const r = await fetch(detailKey, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: editText }),
      });
      if (!r.ok) {
        const t = await r.text().catch(() => "");
        throw new Error(`HTTP ${r.status}: ${t.slice(0, 200)}`);
      }
      // Re-fetch detail so the body/frontmatter on screen reflects the save.
      const fresh = await readDetail(detailKey);
      if (fresh) { keep(detailKey, fresh); setDetail(fresh); }
      setEditing(false);
    } catch (e) {
      showToast(text(`Save failed: ${e}`, `保存失败：${e}`), { tone: "error" });
    } finally {
      setSaving(false);
    }
  };

  const untrusted = detail.trusted === false;

  const setTrusted = async (trusted: boolean) => {
    setSaving(true);
    try {
      const r = await fetch(`${skillPath(detail.name)}/trust`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: projectId, source: detail.source, sha256: detail.sha256, trusted }),
      });
      if (!r.ok && r.status !== 409) throw new Error(`HTTP ${r.status}`);
      if (r.status === 409) {
        showToast(text("The skill changed while you read it. Read the new text first.",
          "你阅读期间这个技能有改动。请先阅读新的内容。"), { tone: "warn" });
      }
      const fresh = await readDetail(detailKey);
      keep(detailKey, fresh);
      setDetail(fresh);
    } catch (e) {
      showToast(text(`The change was not saved: ${e}`, `没有保存这次修改：${e}`), { tone: "error" });
    } finally {
      setSaving(false);
    }
  };

  const tabOrder: Tab[] = ["skill", "files", "versions"];
  const moveTab = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (editing) return;
    let next = index;
    if (event.key === "ArrowRight") next = (index + 1) % tabOrder.length;
    else if (event.key === "ArrowLeft") next = (index - 1 + tabOrder.length) % tabOrder.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = tabOrder.length - 1;
    else return;
    event.preventDefault();
    setTab(tabOrder[next]);
    event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>("button[role=tab]")[next]?.focus();
  };

  return (
    <ManagePage>
      <ManagePageHeader
        title={detail.name}
        railToggle={backLink}
        toolbar={
          <>
            {!editing && untrusted && (
              <Button size="default" onClick={() => void setTrusted(true)} disabled={saving}>
                {text("Trust this skill", "信任这个技能")}
              </Button>
            )}
            {!editing && !untrusted && detail.source === "project" && (
              <Button variant="elevated" size="default" onClick={() => void setTrusted(false)} disabled={saving}>
                {text("Stop trusting", "取消信任")}
              </Button>
            )}
            {!editing && !untrusted && (
              <Button size="default" onClick={() => {
                // Preload the composer with the slash command — the
                // backend expands `/skill X ...` into the SKILL.md
                // preamble at send time. Land on the current chat
                // session if one is open, otherwise on /chat.
                setComposerInput(`/skill ${detail.name} `);
                pushPath(currentSessionId ? `/s/${currentSessionId}` : "/chat");
              }}>{text("Use in chat", "在对话中使用")} →</Button>
            )}
            {canEdit && !editing && (
              <Button variant="elevated" size="default" onClick={() => void startEdit()} disabled={loadingEdit}>
                {loadingEdit ? text("Loading...", "加载中...") : text("Edit", "编辑")}
              </Button>
            )}
            {editing && (
              <>
                <Button variant="elevated" size="default" onClick={() => setEditing(false)} disabled={saving}>{t("sidebar.cancel")}</Button>
                <Button size="default" onClick={saveEdit} disabled={saving}>{saving ? text("Saving...", "保存中...") : text("Save", "保存")}</Button>
              </>
            )}
            {canDelete && !editing && (
              <Button variant="destructive" size="default" onClick={doDelete}>{t("sidebar.delete")}</Button>
            )}
          </>
        }
      />

      <div className={styles.bodyDetail}>
        {/* main column */}
        <div className="min-w-0 overflow-y-auto px-6 pt-4 pb-6 max-[760px]:overflow-visible max-[760px]:px-4">
          <div className="mb-3 flex flex-wrap items-center gap-1.5">
            {detail.version && (
              <Badge variant="outline">v{detail.version}</Badge>
            )}
            <Badge variant="outline">{detail.source}</Badge>
            <Badge variant={detail.enabled ? "success" : "muted"} dot>
              {detail.enabled ? text("Enabled", "已启用") : text("Disabled", "已禁用")}
            </Badge>
            {untrusted && <Badge variant="warning" dot>{text("Not trusted", "未信任")}</Badge>}
          </div>
          {detail.description && (
            <p className="mb-4 text-fs-sm text-text-secondary">{detail.description}</p>
          )}

          {untrusted && (
            <p role="note" className="mb-4 rounded-xl border border-border bg-bg-secondary px-3 py-2 text-fs-sm text-text-primary">
              {detail.source === "project"
                ? text(
                    "This skill comes with the project's folder. No conversation is offered it until you trust the text below. If the text changes later, you are asked again.",
                    "这个技能来自项目文件夹。在你信任下面的内容之前，不会提供给任何对话。以后内容有改动时，需要你重新信任。",
                  )
                : text(
                    "The text below differs from the version that was installed. No conversation is offered this skill until you trust it.",
                    "下面的内容与安装时的版本不同。在你信任它之前，不会把这个技能提供给任何对话。",
                  )}
            </p>
          )}

          {/* install command card; a project's skill came with its folder */}
          {detail.source !== "project" && <div className="mb-4 overflow-hidden rounded-xl border border-border bg-bg-primary">
            <div className="flex items-center justify-between border-b border-border bg-bg-secondary px-3 py-1.5">
              <span className="text-fs-2xs font-semibold uppercase tracking-wide text-text-secondary">{text("Install", "安装")}</span>
              <CopyButton
                value={installCmd}
                label={text("Copy install command", "复制安装命令")}
                className="text-text-secondary hover:text-text-bright"
              />
            </div>
            <div className="relative">
              <pre className="overflow-x-auto whitespace-pre px-3 py-2 pr-6 font-mono text-fs-2xs text-text-bright">
                {installCmd}
              </pre>
              <div
                aria-hidden
                className="pointer-events-none absolute inset-y-0 right-0 w-6 bg-linear-to-l from-bg-primary to-transparent"
              />
            </div>
          </div>}

          {/* tabs: SKILL.md / Files / Versions */}
          <div className={cn(CAPSULE_SCROLLER, "mb-4")}>
            <div className={CAPSULE_GROOVE} role="tablist" aria-label={text("Skill detail sections", "技能详情分区")}>
              {tabOrder.map((tabId, index) => (
                <button
                  key={tabId}
                  type="button"
                  role="tab"
                  aria-selected={tabId === tab}
                  tabIndex={tabId === tab ? 0 : -1}
                  disabled={editing && tabId !== "skill"}
                  onClick={() => { if (!editing) setTab(tabId); }}
                  onKeyDown={(event) => moveTab(event, index)}
                  className={CAPSULE_OPTION}
                >
                  <span>
                    {tabId === "skill"
                      ? "SKILL.md"
                      : tabId === "files"
                        ? text("Files", "文件")
                        : text("Versions", "版本")}
                  </span>
                  {tabId === "files" && (
                    <span className="text-text-muted">{detail.resources.length}</span>
                  )}
                </button>
              ))}
              <SlidingThumb selector={CHOSEN_OPTION} />
            </div>
          </div>

          {tab === "skill" && (
            editing ? (
              <Textarea
                value={editText}
                onChange={(e) => setEditText(e.target.value)}
                spellCheck={false}
                className="min-h-[60vh] font-mono text-fs-xs"
              />
            ) : untrusted && detail.text !== undefined ? (
              // As it is in the file: nothing in it may go unseen.
              <pre className="font-mono text-fs-xs whitespace-pre-wrap break-words text-text-primary">{detail.text}</pre>
            ) : (
              <div className={cn(mdStyles.document, mdStyles.compact)}>
                <Markdown source={detail.body} escapeRawHtml />
              </div>
            )
          )}
          {tab === "files" && (
            <div className="flex min-h-[40vh] gap-4 max-[1100px]:flex-col">
              <ul className="w-[240px] shrink-0 space-y-1 text-fs-sm max-[1100px]:max-h-[200px] max-[1100px]:w-full max-[1100px]:overflow-y-auto">
                {["SKILL.md", ...detail.resources].map((file) => (
                  <li key={file}>
                    <FileButton name={file} active={openFile === file} onOpen={setOpenFile} />
                  </li>
                ))}
                {detail.resources.length === 0 && (
                  <li className="px-2 py-1 text-fs-xs text-text-secondary">{text("(no companion files)", "（没有附属文件）")}</li>
                )}
              </ul>
              <div className="flex min-w-0 flex-1 overflow-auto rounded-md border border-border bg-bg-input p-3">
                {!openFile && (
                  <div className="text-fs-xs text-text-secondary">{text("Select a file to preview.", "选择一个文件进行预览。")}</div>
                )}
                {openFile && fileError && (
                  <div className="text-fs-xs text-accent-red">{fileError}</div>
                )}
                {openFile && fileContent !== null && (
                  <pre className="min-w-0 flex-1 overflow-x-auto whitespace-pre font-mono text-fs-xs text-text-primary">{fileContent}</pre>
                )}
              </div>
            </div>
          )}
          {tab === "versions" && (
            <div className="text-fs-xs text-text-secondary">
              {detail.version
                ? text(
                    `Current: v${detail.version}. Version history requires the registry to be a ClawHub source.`,
                    `当前：v${detail.version}。版本历史需要注册表来源为 ClawHub。`,
                  )
                : text(
                    "Version history is only available for remote registries (ClawHub). This skill ships without a version field.",
                    "版本历史仅适用于远程注册表（ClawHub）。这个技能没有版本字段。",
                  )}
            </div>
          )}
        </div>

        {/* right sidebar with metadata */}
        <aside className="overflow-y-auto border-l border-border bg-bg-secondary/40 p-4 text-fs-xs max-[760px]:overflow-visible max-[760px]:border-t max-[760px]:border-l-0">
          <SideField label={text("Source", "来源")}>
            <span>{detail.source}</span>
          </SideField>

          {detail.category && (
            <SideField label={text("Category", "分类")}>{detail.category}</SideField>
          )}

          {namespace && (
            <SideField label={text("Namespace", "命名空间")}>
              <span>{namespace}/</span>
            </SideField>
          )}

          {detail.version && (
            <SideField label={text("Current version", "当前版本")}>v{detail.version}</SideField>
          )}

          <SideField label={text("Path", "路径")}>
            <HoverTip label={detail.path}>
              <span className="block truncate font-mono text-fs-2xs">{detail.path}</span>
            </HoverTip>
          </SideField>

          <SideField label={text("Aliases", "别名")}>
            {detail.aliases && detail.aliases.length > 0
              ? detail.aliases.join(", ")
              : <span className="text-text-secondary">{text("none", "无")}</span>}
          </SideField>

          <SideField label={text("Allowed tools", "允许的工具")}>
            {detail.allowed_tools && detail.allowed_tools.length > 0
              ? detail.allowed_tools.join(", ")
              : <span className="text-text-secondary">{text("unrestricted", "不限制")}</span>}
          </SideField>

          <SideField label={text("Resources", "资源")}>
            {detail.resources.length > 0
              ? text(
                  `${detail.resources.length} file${detail.resources.length === 1 ? "" : "s"}`,
                  `${detail.resources.length} 个文件`,
                )
              : <span className="text-text-secondary">{text("SKILL.md only", "仅 SKILL.md")}</span>}
          </SideField>

          <SideField label={text("Enabled", "已启用")}>
            {detail.enabled ? text("yes", "是") : text("no", "否")}
          </SideField>

          {traceRefused ? null : <SideField label={text("Invocations", "调用次数")}>
            {trace === null ? null : trace.length === 0 ? (
              <span className="text-text-secondary">{text("never invoked", "从未调用")}</span>
            ) : (
              <>
                <div className="text-fs-xs">
                  {trace.length}
                  {trace.length === 100 ? "+" : ""} {text(trace.length === 1 ? "call" : "calls", "次调用")}
                </div>
                <div className="mt-1 text-fs-2xs text-text-secondary">
                  {text(`last: ${relTime(trace[0].ts * 1000, locale)}`, `最近：${relTime(trace[0].ts * 1000, locale)}`)}
                </div>
              </>
            )}
          </SideField>}
        </aside>
      </div>
    </ManagePage>
  );
}

function FileButton({ name, active, onOpen }: { name: string; active: boolean; onOpen: (name: string) => void }) {
  return (
    <button
      type="button"
      onClick={() => onOpen(name)}
      className={cn(
        "block w-full truncate rounded-md px-2.5 py-1.5 text-left text-fs-sm",
        active ? "bg-bg-hover text-nav-color-hover" : "text-text-secondary hover:bg-bg-hover hover:text-nav-color-hover",
      )}
    >
      {name}
    </button>
  );
}

function SideField({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="mb-4">
      <div className="text-fs-2xs font-semibold uppercase tracking-wide text-text-secondary mb-1">
        {label}
      </div>
      <div className="text-fs-xs text-nav-color">{children}</div>
    </div>
  );
}
