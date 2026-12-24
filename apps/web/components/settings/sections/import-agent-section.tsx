"use client";

/**
 * Settings → Import: the conversations an ACP agent keeps itself (OpenCode,
 * GitHub Copilot CLI, an added agent …). OpenProgram does not read its files;
 * the agent lists and replays them (GET and POST /api/harnesses/<id>/sessions,
 * runtime/harnesses/acp/history.py), so it is started when the person asks.
 */
import { useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import type { Harness } from "@/lib/models/harnesses";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { AT_ONCE, batches, countResults, type ImportResult } from "@/lib/settings/session-import";
import { SettingsSection } from "../settings-ui";
import { ImportRow, PREVIEW_ROWS, pending, type Candidate } from "./import-row";

export function ImportAgentSection({ agent }: { agent: Harness }) {
  const { text, locale } = useTranslation();
  const [rows, setRows] = useState<Candidate[] | null>(null);
  const [finding, setFinding] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState<Set<string>>(new Set());
  const [showAll, setShowAll] = useState(false);
  /** Set by Stop: what was asked for already is finished, nothing more is asked. */
  const stopping = useRef(false);
  const [stopped, setStopped] = useState(false);
  const url = `/api/harnesses/${encodeURIComponent(agent.id)}/sessions`;

  function said(e: unknown): string {
    const code = e instanceof HttpError ? e.code : undefined;
    if (code === "not_supported") return text(`${agent.label} does not list its conversations to other programs.`, `${agent.label} 不向其他程序列出它的对话。`);
    if (code === "not_signed_in") {
      const { command, then } = agent.signIn ?? {};
      return command
        ? text(`Sign in first: run ${command} in a terminal${then ? ` and enter ${then}` : ""}.`,
          `请先登录：在终端运行 ${command}${then ? `，然后输入 ${then}` : ""}。`)
        : text(`Sign in to ${agent.label} first.`, `请先登录 ${agent.label}。`);
    }
    if (code === "not_installed") return text(`${agent.label} is not installed any more.`, `${agent.label} 已不在这台电脑上。`);
    return e instanceof Error ? e.message : String(e);
  }

  async function find() {
    setFinding(true);
    setProblem(null);
    try {
      setRows((await jsonFetch<{ candidates: Candidate[] }>(url)).candidates);
    } catch (e) {
      setProblem(said(e));
    } finally {
      setFinding(false);
    }
  }

  async function runImport(ids: string[]) {
    setBusy((held) => new Set([...held, ...ids]));
    stopping.current = false;
    setStopped(false);
    const results: ImportResult[] = [];
    let failure: string | null = null;
    // A few at a time: each is replayed by the agent, and what is done shows as it is done.
    for (const some of batches(ids)) {
      if (stopping.current) break;
      try {
        const reply = await jsonFetch<{ results: ImportResult[] }>(`${url}/import`, {
          method: "POST", body: JSON.stringify({ ids: some }),
        });
        results.push(...reply.results);
      } catch (e) {
        failure = said(e);
        break;
      } finally {
        setBusy((held) => new Set([...held].filter((id) => !some.includes(id))));
      }
    }
    setBusy((held) => new Set([...held].filter((id) => !ids.includes(id))));
    const { done, failed } = countResults(results);
    if (failure) showToast(text(`Imported ${done}, then stopped: ${failure}`, `已导入 ${done} 个，随后中断：${failure}`), { tone: "error" });
    else if (stopping.current) showToast(text(`Stopped. Imported ${done}.`, `已停止。已导入 ${done} 个。`));
    else if (failed) showToast(text(`Imported ${done}. ${failed} couldn't be read.`, `已导入 ${done} 个，${failed} 个无法读取。`), { tone: "warn" });
    else showToast(done ? text(`Imported ${done} conversation${done === 1 ? "" : "s"}`, `已导入 ${done} 个对话`) : text("Already up to date", "已是最新"));
    await find();
  }

  const todo = (rows ?? []).filter(pending).map((row) => row.source_id);
  /** Those whose agent does not say when they were last active. */
  const unchecked = (rows ?? []).filter((row) => row.state === "unchecked").map((row) => row.source_id);
  const importing = busy.size > 0;
  const shown = showAll ? rows ?? [] : (rows ?? []).slice(0, PREVIEW_ROWS);
  return (
    <SettingsSection
      title={text(`${agent.label} conversations`, `${agent.label} 对话`)}
      description={rows
        ? text(`${rows.length} conversations`, `${rows.length} 个对话`)
        : text(`${agent.label} lists them itself: it is started for a moment, and nothing is sent to a model.`,
          `由 ${agent.label} 自己列出：会短暂启动它，不向模型发送任何内容。`)}
      action={importing ? (
        // The last few are being read already: there is nothing left to stop.
        <Button variant="elevated" disabled={stopped || busy.size <= AT_ONCE} onClick={() => { stopping.current = true; setStopped(true); }}>
          {stopped ? text("Stopping…", "正在停止…")
            : busy.size > AT_ONCE ? text(`Stop (${busy.size} left)`, `停止（还剩 ${busy.size} 个）`) : text("Importing…", "正在导入…")}
        </Button>
      ) : rows && todo.length ? (
        <Button variant="elevated" disabled={finding} onClick={() => void runImport(todo)}>
          {text(`Import new (${todo.length})`, `导入新对话（${todo.length}）`)}
        </Button>
      ) : unchecked.length ? (
        <Button
          variant="elevated"
          disabled={finding}
          title={text(`${agent.label} does not say when a conversation was last active, so each is read again.`,
            `${agent.label} 不提供对话的最后活动时间，因此会重新读取每个对话。`)}
          onClick={() => void runImport(unchecked)}
        >
          {text(`Update (${unchecked.length})`, `更新（${unchecked.length}）`)}
        </Button>
      ) : (
        <Button variant="elevated" disabled={finding || importing} onClick={() => void find()}>
          {finding ? text("Looking…", "正在查找…") : rows ? text("Look Again", "重新查找") : text("Find Conversations", "查找对话")}
        </Button>
      )}
    >
      {problem ? <p role="alert" className="py-4 text-fs-base text-accent-red">{problem}</p> : null}
      {rows && !rows.length && !problem ? (
        <p className="py-4 text-fs-base text-text-muted">{text("No conversations found on this computer.", "这台电脑上没有找到对话。")}</p>
      ) : null}
      {shown.map((row) => (
        <ImportRow
          key={row.source_id}
          row={row}
          busy={busy.has(row.source_id)}
          when={row.updated_at ? formatRelativeTime(row.updated_at, locale) : ""}
          onImport={() => void runImport([row.source_id])}
        />
      ))}
      {rows && rows.length > PREVIEW_ROWS ? (
        <div className="py-2">
          <Button variant="ghost" onClick={() => setShowAll((all) => !all)}>
            {showAll ? text("Show fewer", "收起") : text(`Show all ${rows.length}`, `显示全部 ${rows.length} 个`)}
          </Button>
        </div>
      ) : null}
    </SettingsSection>
  );
}
