"use client";

/** The files of a folder that instruct the agent or run something by themselves, and what the person said about
 *  them (openprogram/state/store/project/folder_trust.py, `/api/folder-trust`). */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useChanged } from "@/lib/net/ws/changes";
import type { FolderTarget } from "./project-commands";

export type TrustKind = "instructions" | "command" | "agent" | "plugins" | "settings" | "servers" | "skill" | "setup" | "script";
export type PendingFile = {
  path: string; kind: TrustKind; sha256: string; size: number; text: string;
  /** `text` is only the beginning. */
  cut: boolean;
  /** Agreed to before with another text. */
  changed: boolean;
  /** Characters that a page does not show are written as their numbers in `text`. */
  marked?: boolean;
  /** The files that name this one: a script is run by them, a text is imported. */
  named_by?: string[];
};
export type FolderReview = {
  folder: string;
  /** `ask`: files wait or were agreed to one by one. `all`: every file is used. `off`: none is. */
  state: "ask" | "all" | "off";
  /** `update`: the folder was a project before this question existed. `setting`: the question is turned off, and
   *  only OpenProgram's hooks of the project (`.openprogram/hooks.json`) wait for an answer. */
  by: "" | "person" | "update" | "setting";
  pending: PendingFile[];
  agreed: string[];
  /** Left out by the person when they agreed to others; asked about again only when they change. */
  declined?: string[];
  /** The machine the folder is on; "" for this computer. */
  computer?: string;
  /** The outside agent whose files were looked for too. */
  engine?: string;
  /** The folder is too large to be looked through: the agent can meet a file that is not listed. */
  partial?: boolean;
  /** False: the outside agent does not start while these files wait. */
  starts?: boolean;
};
export type TrustAnswer = "files" | "always" | "off" | "reset";
type Text = (en: string, zh: string) => string;

export const kindName = (kind: TrustKind, text: Text): string => ({
  instructions: text("Instructions to the agent", "给 Agent 的指令"),
  command: text("Slash command", "斜杠命令"),
  agent: text("Agent", "Agent"),
  plugins: text("Plugins to load", "要加载的插件"),
  settings: text("Settings; can hold hooks and permissions", "设置，可能包含 hook 和权限"),
  servers: text("MCP servers to start", "要启动的 MCP 服务器"),
  skill: text("Skill", "技能"),
  script: text("Script that is run", "会运行的脚本"),
  setup: text("Command that prepares a new worktree; offered to you, not run by itself", "准备新 worktree 的命令；只会提供给你选择，不会自动运行"),
})[kind];

/** What was said about the folder, in a sentence. */
export function reviewWords(review: FolderReview, text: Text): string {
  if (review.by === "setting") {
    if (review.pending.length) return text("New folders are not reviewed and their files are used, except this project's hooks, which wait for your review.", "未开启新文件夹的查看，其中的文件都会使用；这个项目的 hook 除外，它们等待你查看。");
    if (review.declined?.length) return text("New folders are not reviewed and their files are used, except this project's hooks, as you chose.", "未开启新文件夹的查看，其中的文件都会使用；按你的选择，不使用这个项目的 hook。");
    if (review.agreed.length) return text("New folders are not reviewed and their files are used, this project's hooks as you agreed. A change to the hooks asks again.", "未开启新文件夹的查看，其中的文件都会使用；按你的同意使用这个项目的 hook，hook 有改动时会再次询问。");
    return text("New folders are not reviewed; the files of every folder are used.", "未开启新文件夹的查看，所有文件夹中的文件都会使用。");
  }
  if (review.state === "all") {
    return review.by === "update" ? text("This folder was in use before files were reviewed; its files are used. Skills, commands, agents and OpenProgram's hooks are used once you trust them.", "这个文件夹在此功能推出之前就在使用，其中的文件会使用。技能、命令、Agent 和 OpenProgram 的 hook 在你信任之后才使用。")
      : text("Every file is used, later ones too.", "使用所有文件，包括以后新增的。");
  }
  if (review.state === "off") return text("None of these files is used, and nothing is asked.", "不使用其中任何文件，也不再询问。");
  if (review.pending.length) {
    return text(review.pending.length === 1 ? "1 file waits for your review and is not used." : `${review.pending.length} files wait for your review and are not used.`,
      `${review.pending.length} 个文件等待你查看，目前不使用。`);
  }
  const left = review.declined?.length ?? 0;
  const parts = [
    review.agreed.length ? text(`${review.agreed.length === 1 ? "1 file is" : `${review.agreed.length} files are`} used as you agreed.`, `按你的同意使用 ${review.agreed.length} 个文件。`) : "",
    left ? text(`${left === 1 ? "1 file is" : `${left} files are`} left out as you chose.`, `按你的选择不使用 ${left} 个文件。`) : "",
  ].filter(Boolean);
  if (!parts.length && review.computer && !review.engine) {
    return text(`The files on ${review.computer} are looked at when an outside agent works there. OpenProgram itself reads none of them.`,
      `外部 Agent 在 ${review.computer} 上工作时才会查看其中的文件。OpenProgram 自身不读取它们。`);
  }
  return parts.length ? [...parts, text("A change asks again.", "文件有改动时会再次询问。")].join(text(" ", ""))
    : text("The folder has no such files.", "文件夹中没有这类文件。");
}

/** The review of a folder, read again when an answer or a file changes it. `engine`: the provider of the outside
 *  agent chosen for the chat, whose own files count then; `place` changes when the chat works in another folder.
 *  `given`: the caller reads it, now and after a change (null while it does). */
export function useFolderReview(target: FolderTarget | null, engine = "", place = "", given?: FolderReview | null) {
  const { text } = useTranslation();
  const [review, setReview] = useState<FolderReview | null>(given ?? null);
  const own = given === undefined;
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const key = target ? [target.session_id ?? "", target.project_id ?? "", engine, place].join("\n") : "";
  const [drawn, setDrawn] = useState({ key, own, given });
  if (drawn.key !== key || drawn.own !== own || drawn.given !== given) {
    setDrawn({ key, own, given });
    if (drawn.key !== key || drawn.own !== own) {
      if (own) setReview(null);
      setError(null);
    }
    if (given !== undefined && drawn.given !== given) setReview(given);
  }
  const current = useRef({ key, target, engine });
  useLayoutEffect(() => { current.current = { key, target, engine }; });
  const newest = useRef(0);

  const refresh = useCallback(async () => {
    const { key: wanted, target: of, engine: agent } = current.current;
    if (!of) return;
    const order = ++newest.current;
    const query = new URLSearchParams(Object.entries({ ...of, engine: agent })
      .filter((entry): entry is [string, string] => Boolean(entry[1])));
    try {
      const answer = await jsonFetch<FolderReview>(`/api/folder-trust?${query}`, { cache: "no-store" });
      if (current.current.key === wanted && order === newest.current) { setReview(answer); setError(null); }
    } catch (failure) {
      if (current.current.key === wanted && order === newest.current) setError(failure instanceof Error ? failure.message : String(failure));
    }
  }, []);

  useEffect(() => {
    if (!key || !own) return;
    void refresh();
    const read = () => void refresh();
    window.addEventListener("project-changed", read);
    window.addEventListener("op:git-changed", read);
    return () => {
      window.removeEventListener("project-changed", read);
      window.removeEventListener("op:git-changed", read);
    };
  }, [key, own, refresh]);
  useChanged("folder_trust", () => (own ? refresh() : undefined));
  useEffect(() => { if (given !== undefined) newest.current += 1; }, [given]);

  /** All of the text of one waiting file, of which the review has the beginning. */
  const whole = useCallback(async (path: string): Promise<PendingFile> => {
    const { target: of, engine: agent } = current.current;
    const query = new URLSearchParams(Object.entries({ ...of, engine: agent, file: path })
      .filter((entry): entry is [string, string] => Boolean(entry[1])));
    return jsonFetch<PendingFile>(`/api/folder-trust?${query}`, { cache: "no-store" });
  }, []);

  /** Keep an answer; false when it could not be kept. `files` are those agreed to and `left` those left out, as
   *  they were shown. */
  const decide = useCallback(async (answer: TrustAnswer, files: readonly PendingFile[] = [], left: readonly PendingFile[] = []): Promise<boolean> => {
    const { key: wanted, target: of, engine: agent } = current.current;
    if (!of) return false;
    const shas = (some: readonly PendingFile[]) => Object.fromEntries(some.map((file) => [file.path, file.sha256]));
    setBusy(true);
    try {
      const next = await jsonFetch<FolderReview>("/api/folder-trust", { method: "POST", body: JSON.stringify({
        ...of, ...(agent ? { engine: agent } : {}), answer,
        ...(answer === "files" ? { files: shas(files), ...(left.length ? { declined: shas(left) } : {}) } : {}),
      }) });
      newest.current += 1;
      if (current.current.key === wanted) { setReview(next); setError(null); }
      return true;
    } catch (failure) {
      const reason = failure instanceof Error ? failure.message : String(failure);
      setError(text(`Not saved: ${reason}`, `未保存：${reason}`));
      return false;
    } finally { setBusy(false); }
  }, [text]);

  return { review, error, busy, refresh, decide, whole };
}
