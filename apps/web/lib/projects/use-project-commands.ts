"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { useTranslation } from "@/lib/i18n";
import { showToast } from "@/lib/format-utils/toast";
import { useChanged } from "@/lib/net/ws/changes";
import {
  COMMANDS_TOPIC, commandErrorText, nameOf, readProjectCommands, runCommand, runWords, stopCommand,
  type CommandRun, type FolderTarget, type ProjectCommands,
} from "./project-commands";

/** The least time between two reads that a running command's output asks for. */
const RUNNING_READ_MS = 1500;

const everyRun = (shown: ProjectCommands | null): CommandRun[] =>
  shown ? [...shown.commands.map((item) => item.run), shown.prepare?.run ?? null].filter((run): run is CommandRun => run !== null) : [];

/** The commands of a folder as they stand, read again when something changed.
 *  `target` is null while there is no folder; its values decide, not its identity,
 *  and `folder` changes when the same conversation works in another folder.
 *  `given`: the caller reads them, now and after a change (null while it does). */
export function useProjectCommands(target: FolderTarget | null, folder = "", given?: ProjectCommands | null) {
  const { text } = useTranslation();
  const [shown, setShown] = useState<ProjectCommands | null>(given ?? null);
  const own = given === undefined;
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const key = target ? `${target.session_id ?? ""}\n${target.project_id ?? ""}\n${folder}` : "";
  const [drawn, setDrawn] = useState({ key, own, given });
  if (drawn.key !== key || drawn.own !== own || drawn.given !== given) {
    setDrawn({ key, own, given });
    if (drawn.key !== key || drawn.own !== own) {
      if (own) setShown(null);
      setError(null);
    }
    if (given !== undefined && drawn.given !== given) setShown(given);
  }
  const place = useRef({ key, target });
  useLayoutEffect(() => { place.current = { key, target }; });
  /** Runs this window started and has not told the end of. */
  const started = useRef(new Set<string>());
  const newest = useRef(0);

  /** Say how the runs of this window ended. */
  const tell = useCallback((answer: ProjectCommands) => {
    for (const run of everyRun(answer)) {
      if (run.status === "running" || !started.current.delete(run.id) || run.status === "stopped") continue;
      showToast(`${nameOf(run.name, text)}: ${runWords(run, text)}`, { tone: run.status === "passed" ? "info" : "error" });
    }
  }, [text]);

  /** Show an answer for the folder that is still the one shown, unless a later request was sent. */
  const take = useCallback((wanted: string, order: number, answer: ProjectCommands) => {
    if (place.current.key !== wanted || order !== newest.current) return;
    setShown(answer);
    tell(answer);
  }, [tell]);

  const refresh = useCallback(async () => {
    const { key: wanted, target: of } = place.current;
    if (!of) return;
    const order = ++newest.current;
    try {
      take(wanted, order, await readProjectCommands(of));
    } catch (failure) {
      // A person without the right to run commands here sees no commands.
      if (place.current.key === wanted && order === newest.current) setError(commandErrorText(failure, text));
    }
  }, [take, text]);

  useEffect(() => {
    started.current.clear();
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
  useChanged(COMMANDS_TOPIC, () => (own ? refresh() : undefined));
  useEffect(() => {
    if (!given) return;
    newest.current += 1;
    tell(given);
  }, [given, tell]);
  const running = everyRun(shown).some((run) => run.status === "running");
  // The end of a run is written by the process that watches it, as its output is.
  const spaced = useRef<{ timer?: ReturnType<typeof setTimeout>; at: number }>({ at: 0 });
  useChanged("processes", () => {
    const wait = spaced.current;
    if (!running || wait.timer) return;
    wait.timer = setTimeout(() => {
      wait.timer = undefined;
      wait.at = Date.now();
      void refresh();
    }, Math.max(0, wait.at + RUNNING_READ_MS - Date.now()));
  });
  useEffect(() => { const wait = spaced.current; return () => clearTimeout(wait.timer); }, []);

  /** Carry out a change; its answer is what is shown then. False when it was refused. */
  const act = useCallback(async (name: string, work: (of: FolderTarget) => Promise<ProjectCommands>): Promise<boolean> => {
    const { key: wanted, target: of } = place.current;
    if (!of) return false;
    setBusy(name);
    setError(null);
    try {
      const answer = await work(of);
      take(wanted, ++newest.current, answer);
      return true;
    } catch (failure) {
      const reason = commandErrorText(failure, text);
      if (place.current.key === wanted) setError(reason);
      else showToast(reason, { tone: "error" });
      return false;
    } finally {
      setBusy(null);
    }
  }, [take, text]);

  const run = useCallback((name: string, install = false) => act(name, async (of) => {
    const answer = await runCommand(of, name, install);
    started.current.add(answer.run.id);
    return answer;
  }), [act]);
  const stop = useCallback((name: string) => act(name, (of) => stopCommand(of, name)), [act]);

  return { shown, error, busy, act, run, stop, refresh };
}
