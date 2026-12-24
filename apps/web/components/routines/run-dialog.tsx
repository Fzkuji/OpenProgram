"use client";

/** Run a routine in a new conversation: its inputs first, when it has any. */
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { useTranslation } from "@/lib/i18n";
import { runRoutine, type Routine } from "@/lib/routines/routines";
import { filled, missingInput, RoutineInputs } from "./routine-inputs";

export function RunRoutineDialog({ routine, onClose }: { routine: Routine; onClose: () => void }) {
  const { text } = useTranslation();
  const [values, setValues] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const run = async () => {
    setBusy(true);
    setError("");
    try {
      await runRoutine(routine.slug, filled(routine.inputs, values));
      onClose();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      setBusy(false);
    }
  };
  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[480px]">
        <DialogHeader>
          <DialogTitle>{text(`Run ${routine.title}`, `运行 ${routine.title}`)}</DialogTitle>
          <DialogDescription>
            {routine.inputs.length
              ? text("It runs in a new chat. An empty field takes the value shown in it.", "会在新对话里运行。留空的字段使用其中显示的值。")
              : text("It runs in a new chat.", "会在新对话里运行。")}
          </DialogDescription>
        </DialogHeader>
        <form className="flex min-h-0 flex-1 flex-col gap-4" onSubmit={(event) => { event.preventDefault(); void run(); }}>
          <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-0.5 pr-1">
            <RoutineInputs inputs={routine.inputs} values={values} disabled={busy} onChange={setValues} />
          </div>
          {error ? <div role="alert" className="text-fs-xs text-destructive">{error}</div> : null}
          <DialogFooter>
            <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>{text("Cancel", "取消")}</Button>
            <Button type="submit" disabled={busy || Boolean(missingInput(routine.inputs, values))}>{text("Run", "运行")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
