"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { ProgramOutput } from "@/components/right-sidebar/running/program-progress";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { mergeOutput, type ProgramOutputText } from "@/lib/execution/program-output";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { getProcess } from "@/lib/net/execution/process-client";
import { useChanged } from "@/lib/net/ws/changes";
import { askAbout, commandErrorText, nameOf, runWords, type CommandRun, type FolderTarget } from "@/lib/projects/project-commands";
import { RunMark, type CommandsState } from "./command-list";

/** The output of a run, read on from what is held each time the Worker says that something was written. */
function useRunOutput(run: CommandRun) {
  const [output, setOutput] = useState<ProgramOutputText | null>(null);
  const [failed, setFailed] = useState(false);
  const held = useRef<ProgramOutputText | null>(null);
  const read = useCallback(async () => {
    try {
      const { process: _record, ...answer } = await getProcess(run.id, held.current?.next ?? 0, undefined, run.session_id);
      held.current = mergeOutput(held.current, answer);
      setOutput(held.current);
      setFailed(false);
    } catch { setFailed(true); }
  }, [run.id, run.session_id]);
  // Once more at its end, for what was printed last.
  useEffect(() => { void read(); }, [read, run.status]);
  useChanged("processes", () => (run.status === "running" ? read() : undefined));
  return { output, failed };
}

/** What the last run of a command printed, with what can be done about it. */
export function RunDialog({ state, name, target, onAsk, onClose }: {
  state: CommandsState;
  name: string;
  target: FolderTarget;
  /** Put a question about the run into the message box. */
  onAsk: (question: string) => void;
  onClose: () => void;
}) {
  const { text } = useTranslation();
  const run = name === state.shown?.prepare?.run?.name ? state.shown.prepare.run
    : state.shown?.commands.find((item) => item.name === name)?.run ?? null;
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] grid-rows-[auto_minmax(0,1fr)_auto] sm:max-w-2xl" data-command-output={name}>
        {run ? <Shown key={run.id} run={run} state={state} target={target} onAsk={onAsk} onClose={onClose} /> : (
          <DialogHeader>
            <DialogTitle>{nameOf(name, text)}</DialogTitle>
            <DialogDescription>{text("The output of this run is not kept any more. Run the command again.",
              "这次运行的输出已不再保留，请重新运行命令。")}</DialogDescription>
          </DialogHeader>
        )}
      </DialogContent>
    </Dialog>
  );
}

function Shown({ run, state, target, onAsk, onClose }: {
  run: CommandRun; state: CommandsState; target: FolderTarget; onAsk: (question: string) => void; onClose: () => void;
}) {
  const { text, locale } = useTranslation();
  const { output, failed } = useRunOutput(run);
  const running = run.status === "running";
  const ask = async () => {
    try {
      onAsk(await askAbout(target, run.name, locale === "zh"));
      onClose();
    } catch (failure) { showToast(commandErrorText(failure, text), { tone: "error" }); }
  };
  return (
    <>
      <DialogHeader>
        <DialogTitle className="flex items-center gap-2 pr-8"><RunMark run={run} />{nameOf(run.name, text)}</DialogTitle>
        <DialogDescription className="break-words">{runWords(run, text)} · <code>{run.command}</code></DialogDescription>
      </DialogHeader>
      <div className="min-h-0 overflow-auto">
        {failed && !output ? <p role="alert">{text("The output could not be read.", "无法读取输出。")}</p>
          : <ProgramOutput output={output} live={running} empty={text("No output yet.", "还没有输出。")} />}
      </div>
      <DialogFooter>
        {run.status === "failed" ? (
          <Button variant="elevated" onClick={() => void ask()}>{text("Ask the Agent About This Failure", "让 Agent 处理这次失败")}</Button>
        ) : null}
        {running
          ? <Button variant="destructive" disabled={Boolean(state.busy)} onClick={() => void state.stop(run.name)}>{text("Stop", "停止")}</Button>
          : <Button disabled={Boolean(state.busy)} onClick={() => void state.run(run.name)}>{text("Run Again", "重新运行")}</Button>}
      </DialogFooter>
    </>
  );
}
