"use client";

/**
 * What the last import did, with the state of the MCP servers it added and
 * the sign-in some of them ask for, and the imports made before, each with
 * its undo. An undo keeps what was changed here since and says so.
 */
import { ChevronRight } from "lucide-react";
import { useEffect, useId, useState } from "react";

import type { ServerStatus } from "@/components/mcp/mcp-detail-view";
import { SignInWaiting } from "@/components/mcp/sign-in-waiting";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { pushPath } from "@/lib/nav/shallow-nav";
import { jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import { IMPORT_KINDS, renamedOf, type ImportOutcome, type ImportRun, type UndoOutcome } from "@/lib/settings/app-import";
import { APP_IMPORT_HISTORY_URL, APP_IMPORT_UNDO_URL, APP_IMPORT_URL, SETTINGS_URL } from "@/lib/settings/settings-urls";
import { cn } from "@/lib/utils";
import { ReadFailed } from "../read-failed";
import { SettingsSection } from "../settings-ui";
import { countedKinds, failureText, renamedText, undoText } from "./import-words";

const POLL_MS = 1500;

type Undo = (run: string) => Promise<boolean>;

/** Asks, takes an import back, and reads again what the page shows. */
export function useImportUndo(onUndone: () => Promise<void> | void): { undo: Undo; undoing: string } {
  const { text } = useTranslation();
  const [undoing, setUndoing] = useState("");
  async function undo(run: string): Promise<boolean> {
    const sure = await confirmAction({
      title: text("Undo this import?", "撤销这次导入？"),
      description: text(
        "What it added is removed, what it replaced comes back, and conversations it brought are deleted. What you changed here since stays.",
        "移除它添加的内容，恢复它替换的内容，并删除它带入的对话。你之后在这里改动过的内容会保留。",
      ),
      confirmLabel: text("Undo import", "撤销导入"),
      destructive: true,
    });
    if (!sure) return false;
    setUndoing(run);
    try {
      const { results, conversations_kept: chats } = await jsonFetch<UndoOutcome>(APP_IMPORT_UNDO_URL, {
        method: "POST", body: JSON.stringify({ run }),
      });
      const kept = results.filter((r) => r.status === "kept").length + chats;
      const failed = results.filter((r) => r.status === "failed").length;
      showToast(failed
        ? text(`${failed} could not be taken back. Try again.`, `${failed} 项未能撤销，请重试。`)
        : kept
          ? text(`Import undone. ${kept} changed here since and stayed.`, `已撤销导入。${kept} 项之后在这里改动过，已保留。`)
          : text("Import undone", "已撤销导入"), failed ? { tone: "warn" } : {});
      return !failed;
    } catch {
      showToast(text("Couldn't undo the import. Try again.", "无法撤销导入，请重试。"), { tone: "error" });
      return false;
    } finally {
      await Promise.all([
        refreshSettings(APP_IMPORT_URL), refreshSettings(APP_IMPORT_HISTORY_URL), refreshSettings(SETTINGS_URL), onUndone(),
      ]);
      setUndoing("");
    }
  }
  return { undo, undoing };
}

export function ImportReport({ outcome, conversations, undo, undoing, onClose }: {
  outcome: ImportOutcome;
  /** How many conversations the same import brought. */
  conversations: number;
  undo: Undo;
  undoing: string;
  onClose: () => void;
}) {
  const { text } = useTranslation();
  const done = outcome.results.filter((r) => r.status === "added" || r.status === "updated");
  const updated = done.filter((r) => r.status === "updated").length;
  const failed = outcome.results.filter((r) => r.status === "failed");
  const kinds = done.flatMap((r) => (r.kind ? [r.kind] : []));
  return (
    <SettingsSection
      title={text("Last import", "本次导入")}
      description={[
        done.length || conversations
          ? text(`Imported ${countedKinds(kinds, conversations, text)}.`, `已导入 ${countedKinds(kinds, conversations, text)}。`)
          : text("Nothing was imported.", "没有导入任何内容。"),
        updated ? text(`${updated} updated.`, `其中 ${updated} 项为更新。`) : "",
        failed.length ? text(`${failed.length} failed.`, `${failed.length} 项失败。`) : "",
      ].filter(Boolean).join(" ")}
      action={(
        <>
          {outcome.run ? (
            <Button variant="elevated" disabled={Boolean(undoing)} onClick={() => void undo(outcome.run).then((ok) => { if (ok) onClose(); })}>
              {undoing === outcome.run ? text("Undoing…", "正在撤销…") : text("Undo", "撤销")}
            </Button>
          ) : null}
          <Button variant="ghost" onClick={onClose}>{text("Close", "关闭")}</Button>
        </>
      )}
    >
      {failed.map((r) => (
        <p key={r.id} role="alert" className="py-3 text-fs-base text-text-muted">
          <span className="text-text-primary">{r.name ?? r.id}</span>{": "}
          <span className="text-destructive">{failureText(r, text)}</span>
        </p>
      ))}
      {done.flatMap((r) => renamedOf(r).map((name) => (
        <p key={r.id + name.from} className="py-3 text-fs-base text-text-muted">{renamedText(name, text)}</p>
      )))}
      {kinds.includes("hook") ? (
        <div className="flex flex-wrap items-center justify-between gap-3 py-3">
          <span className="text-fs-base text-text-muted">
            {text("The hooks run from now on. Each can be switched off or edited on the Hooks page.", "这些 hook 从现在起生效，可以在 Hook 页面逐个停用或编辑。")}
          </span>
          <Button variant="ghost" onClick={() => pushPath("/settings/hooks")}>{text("Open Hooks", "打开 Hook 页面")}</Button>
        </div>
      ) : null}
      {outcome.servers.length ? <ImportedServers names={outcome.servers} /> : null}
    </SettingsSection>
  );
}

/** The imported servers as the worker connects them, one after another. */
function ImportedServers({ names }: { names: string[] }) {
  const { text } = useTranslation();
  const [servers, setServers] = useState<ServerStatus[]>([]);
  const [asking, setAsking] = useState("");
  const wanted = names.join("\n");
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    let live = true;
    async function read() {
      try {
        const answer = await jsonFetch<{ servers: ServerStatus[] }>("/api/mcp/servers");
        if (live) setServers(answer.servers.filter((server) => wanted.split("\n").includes(server.name)));
      } catch { /* The next read tells. */ }
      if (live) timer = setTimeout(() => void read(), POLL_MS);
    }
    void read();
    return () => { live = false; clearTimeout(timer); };
  }, [wanted]);

  async function signIn(name: string) {
    setAsking(name);
    try {
      await jsonFetch(`/api/mcp/servers/${encodeURIComponent(name)}/auth/reauth`, { method: "POST" });
    } catch {
      showToast(text(`Couldn't sign in to ${name}. Try again.`, `无法登录 ${name}，请重试。`), { tone: "error" });
    } finally { setAsking(""); }
  }

  return (
    <>
      {names.map((name) => {
        const server = servers.find((s) => s.name === name);
        const needsSignIn = server?.error_kind === "needs_reauth" && !server.sign_in_url;
        const said = !server || (!server.ready && !server.standby && !server.error) ? text("Connecting…", "正在连接…")
          : server.ready || server.standby ? text(`Ready, ${server.tool_count} tools`, `已就绪，${server.tool_count} 个工具`)
            : server.error === "disabled" ? text("Switched off until its secret is entered on the MCP page", "已停用，在 MCP 页面填写密钥后可启用")
              : needsSignIn ? text("Needs a sign-in", "需要登录") : text("Didn't connect; the MCP page says why", "未能连接，MCP 页面显示原因");
        return (
          <div key={name} className="flex min-w-0 flex-wrap items-center gap-3 py-3">
            <div className="flex min-w-0 flex-1 flex-col gap-0.5">
              <span className="truncate text-fs-base text-text-primary">{name}</span>
              {server?.sign_in_url
                ? <span className="text-fs-xs"><SignInWaiting name={name} url={server.sign_in_url} /></span>
                : <span role="status" className="text-fs-xs text-text-muted">{said}</span>}
            </div>
            {needsSignIn || asking === name ? (
              <Button disabled={asking === name} onClick={() => void signIn(name)}>
                {asking === name ? text("Waiting…", "等待中…") : text("Sign in", "登录")}
              </Button>
            ) : null}
            <Button variant="ghost" onClick={() => pushPath("/mcp")}>{text("Open MCP page", "打开 MCP 页面")}</Button>
          </div>
        );
      })}
    </>
  );
}

export function ImportHistory({ undo, undoing }: { undo: Undo; undoing: string }) {
  const { text } = useTranslation();
  const runs = useSettingsData<{ runs: ImportRun[] }>(APP_IMPORT_HISTORY_URL)?.runs;
  const failure = useSettingsFailure(APP_IMPORT_HISTORY_URL);
  if (failure) return (
    <SettingsSection title={text("Imports", "导入记录")}>
      <ReadFailed url={APP_IMPORT_HISTORY_URL} reason={failure}>
        {text("Couldn't read the list of imports.", "无法读取导入记录。")}
      </ReadFailed>
    </SettingsSection>
  );
  if (!runs?.length) return null;
  return (
    <SettingsSection
      title={text("Imports", "导入记录")}
      description={text("The last 20 imports can be undone.", "可以撤销最近 20 次导入。")}
    >
      {runs.map((run) => <RunRow key={run.id} run={run} undo={undo} undoing={undoing} />)}
    </SettingsSection>
  );
}

function RunRow({ run, undo, undoing }: { run: ImportRun; undo: Undo; undoing: string }) {
  const { text, locale } = useTranslation();
  const [open, setOpen] = useState(false);
  const drawer = useId();
  const kinds = new Map(IMPORT_KINDS.map(({ id, en, zh }) => [id, text(en, zh)]));
  return (
    <div className="py-2">
      <div className="flex items-center gap-3">
        <Button
          variant="ghost"
          className="min-w-0 flex-1 justify-between"
          aria-expanded={open}
          aria-controls={drawer}
          onClick={() => setOpen(!open)}
        >
          <span className="flex min-w-0 items-baseline gap-2">
            <span className="shrink-0 text-text-primary">{formatRelativeTime(run.at, locale)}</span>
            <span className="truncate text-fs-xs text-text-muted">
              {countedKinds(run.items.map((item) => item.kind), run.conversations, text)}
            </span>
          </span>
          <ChevronRight className={cn("op-disclosure-chev", open && "rotate-90")} aria-hidden="true" />
        </Button>
        {run.undone_at ? (
          <span className="shrink-0 text-fs-xs text-text-muted">{text("Undone", "已撤销")}</span>
        ) : (
          <Button variant="elevated" className="shrink-0" disabled={Boolean(undoing)} onClick={() => void undo(run.id)}>
            {undoing === run.id ? text("Undoing…", "正在撤销…") : text("Undo", "撤销")}
          </Button>
        )}
      </div>
      <MotionDrawer open={open} id={drawer}>
        <ul className="flex flex-col gap-2 py-2 pl-3">
          {run.items.map((item) => (
            <li key={item.id} className="flex min-w-0 items-baseline justify-between gap-3 text-fs-xs text-text-muted">
              <span className="flex min-w-0 flex-col gap-0.5">
                <span className="truncate">
                  <span className="text-text-primary">{item.name}</span>{" · "}{item.folder || item.app_label}{" · "}{kinds.get(item.kind)}
                </span>
                {item.undo ? null : renamedOf(item).map((name) => <span key={name.from}>{renamedText(name, text)}</span>)}
              </span>
              <span className="shrink-0">
                {item.undo ? undoText(item.undo, text) : item.status === "updated" ? text("Updated", "已更新") : text("Added", "已添加")}
              </span>
            </li>
          ))}
        </ul>
      </MotionDrawer>
    </div>
  );
}
