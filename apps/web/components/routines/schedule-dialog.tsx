"use client";

/**
 * When a routine runs by itself: how often, at what time and with which
 * inputs. The schedule is a task of the Scheduler, so it is also on Tasks,
 * where its runs are.
 */
import { useId, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { useTranslation } from "@/lib/i18n";
import { scheduleRoutine, unscheduleRoutine, type Routine } from "@/lib/routines/routines";
import { cronOf, FIRST_RULE, ruleOf, WEEKDAYS, type Repeat } from "@/lib/routines/schedule-rule";
import { filled, missingInput, RoutineInputs } from "./routine-inputs";

export function ScheduleRoutineDialog({ routine, onClose }: { routine: Routine; onClose: () => void }) {
  const { text } = useTranslation();
  const id = useId();
  const planned = routine.schedule;
  const [rule, setRule] = useState(() => (planned ? ruleOf(planned.cron) : FIRST_RULE));
  const [values, setValues] = useState<Record<string, string>>(() => planned?.inputs ?? {});
  const [enabled, setEnabled] = useState(planned?.enabled ?? true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const missing = missingInput(routine.inputs, values);

  const work = async (change: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await change();
      onClose();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      setBusy(false);
    }
  };
  const repeats: { value: Repeat; label: string }[] = [
    { value: "day", label: text("Every day", "每天") },
    { value: "weekday", label: text("Every weekday", "每个工作日") },
    { value: "week", label: text("Every week", "每周") },
    { value: "month", label: text("Every month", "每月") },
    { value: "cron", label: text("Cron expression", "Cron 表达式") },
  ];

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[480px]">
        <DialogHeader>
          <DialogTitle>{text(`Schedule ${routine.title}`, `定时运行 ${routine.title}`)}</DialogTitle>
          <DialogDescription>
            {planned?.in_conversation
              ? text("Each run continues the chat it was scheduled in, while OpenProgram is running. Its runs are listed on Tasks.",
                "OpenProgram 运行期间，每次运行都会在设定它的对话里继续。运行记录在“任务”页。")
              : text("Each run is a chat of its own, while OpenProgram is running. Its runs are listed on Tasks.",
                "OpenProgram 运行期间，每次运行都是一个单独的对话。运行记录在“任务”页。")}
          </DialogDescription>
        </DialogHeader>
        <form
          className="flex min-h-0 flex-1 flex-col gap-4"
          onSubmit={(event) => {
            event.preventDefault();
            void work(() => scheduleRoutine(routine.slug, { cron: cronOf(rule), inputs: filled(routine.inputs, values), enabled }));
          }}
        >
          <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-0.5 pr-1">
            <div className="flex flex-wrap items-end gap-3">
              <SimpleSelect
                aria-label={text("Repeat", "重复")}
                value={rule.repeat}
                options={repeats}
                onValueChange={(repeat) => setRule({ ...rule, cron: repeat === "cron" ? cronOf(rule) : rule.cron, repeat })}
              />
              {rule.repeat === "week" ? (
                <SimpleSelect
                  aria-label={text("Day of the week", "星期")}
                  value={String(rule.weekday)}
                  options={WEEKDAYS.map(([en, zh], index) => ({ value: String(index), label: text(en, zh) }))}
                  onValueChange={(weekday) => setRule({ ...rule, weekday: Number(weekday) })}
                />
              ) : null}
              {rule.repeat === "month" ? (
                <SimpleSelect
                  aria-label={text("Day of the month", "日期")}
                  value={String(rule.day)}
                  options={Array.from({ length: 31 }, (_, index) => ({
                    value: String(index + 1), label: text(`Day ${index + 1}`, `${index + 1} 日`),
                  }))}
                  onValueChange={(day) => setRule({ ...rule, day: Number(day) })}
                />
              ) : null}
              {rule.repeat === "cron" ? (
                <Input
                  className="min-w-0 flex-1 font-mono"
                  aria-label={text("Cron expression", "Cron 表达式")}
                  value={rule.cron}
                  placeholder="0 9 * * 1-5"
                  onChange={(event) => setRule({ ...rule, cron: event.target.value })}
                />
              ) : (
                <Input
                  type="time"
                  required
                  className="w-auto"
                  aria-label={text("Time", "时间")}
                  value={rule.time}
                  onChange={(event) => setRule({ ...rule, time: event.target.value })}
                />
              )}
            </div>
            {rule.repeat === "month" && rule.day > 28 ? (
              <p className="text-fs-xs text-text-muted">
                {text("Months without this day are skipped.", "没有这一天的月份会跳过。")}
              </p>
            ) : null}
            <RoutineInputs inputs={routine.inputs} values={values} disabled={busy} onChange={setValues} />
            {missing ? (
              <p className="text-fs-xs text-text-muted">
                {text(`Nobody is asked in a scheduled run, so ${missing.name} needs a value here.`,
                  `定时运行时没有人可以询问，因此需要在这里填写 ${missing.name}。`)}
              </p>
            ) : null}
            {planned ? (
              <div className="flex items-center justify-between gap-3">
                <Label htmlFor={`${id}-on`}>{text("Runs at these times", "按时运行")}</Label>
                <Switch id={`${id}-on`} checked={enabled} disabled={busy} onCheckedChange={setEnabled} />
              </div>
            ) : null}
          </div>
          {error ? <div role="alert" className="text-fs-xs text-destructive">{error}</div> : null}
          <DialogFooter>
            {planned ? (
              <Button type="button" variant="destructive" className="sm:mr-auto" disabled={busy}
                onClick={() => void work(() => unscheduleRoutine(routine.slug))}>
                {text("Remove schedule", "删除定时")}
              </Button>
            ) : null}
            <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>{text("Cancel", "取消")}</Button>
            <Button type="submit" disabled={busy || Boolean(missing) || !cronOf(rule)}>{text("Save", "保存")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
