"use client";

/** The routine a reply saved (`save_routine`), after the reply: run it, or read and change it. */
import { useState } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { openRoutines, readRoutine, runRoutine, type RoutineDetail } from "@/lib/routines/routines";
import type { SavedRoutine } from "@/lib/routines/saved-routines";
import { RunRoutineDialog } from "./run-dialog";

export function RoutineCard({ slug, updated }: SavedRoutine) {
  const { text } = useTranslation();
  const title = updated ? text("Routine updated", "Routine 已更新") : text("Routine saved", "Routine 已保存");
  const [running, setRunning] = useState<RoutineDetail | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try {
      const routine = await readRoutine(slug);
      if (routine.inputs.length) setRunning(routine);
      else await runRoutine(slug, {});
    } catch (cause) {
      showToast(cause instanceof Error ? cause.message : String(cause), { tone: "error" });
    }
    setBusy(false);
  };
  return (
    <div className="turn-files-card" data-routine={slug}>
      <div className="turn-files-summary">
        <span className="turn-files-logo" aria-hidden="true"><SolarIcon name="restart" size={20} motionPreset="none" /></span>
        <span className="turn-files-heading">
          <span className="turn-files-count" data-short={slug}>{title}</span>
          <span className="truncate text-fs-xs text-text-muted">{slug}</span>
        </span>
        <span className="turn-files-summary-actions">
          <Button type="button" variant="elevated" size="xs" onClick={() => openRoutines(slug)}>{text("Open", "打开")}</Button>
          <Button type="button" variant="elevated" size="xs" disabled={busy} onClick={() => void run()}>{text("Run", "运行")}</Button>
        </span>
      </div>
      {running ? <RunRoutineDialog routine={running} onClose={() => setRunning(null)} /> : null}
    </div>
  );
}
