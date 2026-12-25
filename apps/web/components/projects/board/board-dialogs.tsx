"use client";

/** The board's forms: a task, what is missing in a result, the parts of a task, a goal to plan, and the limits. */
import { useId, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Field, FieldContent, FieldDescription, FieldError, FieldGroup, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { SimpleSelect, type SimpleSelectGroup, type SimpleSelectOption } from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { useTranslation } from "@/lib/i18n";
import { useSimpleView } from "@/lib/interface-view/store";
import {
  possibleDependencies, readBoardAgents, refusalText, type Board, type BoardLimits, type BoardTask,
} from "@/lib/projects/project-board";

/** A form in a dialog: it stays open with the reason when the board refuses, and closes when it took it. */
function FormDialog({ title, description, submitLabel, alternateLabel, canSubmit = true, onSubmit, onAlternate, onClose, children }: {
  title: ReactNode;
  description?: ReactNode;
  submitLabel: ReactNode;
  alternateLabel?: ReactNode;
  canSubmit?: boolean;
  onSubmit: () => Promise<unknown>;
  onAlternate?: () => Promise<unknown>;
  onClose: () => void;
  children: ReactNode;
}) {
  const { text } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  const carryOut = async (work: () => Promise<unknown>) => {
    if (busy || !canSubmit) return;
    setBusy(true);
    setFailure("");
    try {
      await work();
      onClose();
    } catch (error) {
      setFailure(refusalText(error, text));
      setBusy(false);
    }
  };
  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          {description && <DialogDescription>{description}</DialogDescription>}
        </DialogHeader>
        <form className="grid gap-4" onSubmit={(event) => { event.preventDefault(); void carryOut(onSubmit); }}>
          <FieldGroup className="gap-4">{children}</FieldGroup>
          {failure && <FieldError>{failure}</FieldError>}
          <DialogFooter>
            <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>{text("Cancel", "取消")}</Button>
            {onAlternate && (
              <Button type="button" variant="elevated" disabled={busy || !canSubmit} onClick={() => void carryOut(onAlternate)}>{alternateLabel}</Button>
            )}
            <Button type="submit" disabled={busy || !canSubmit}>{busy && <Spinner aria-hidden="true" />}{submitLabel}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** Who does it. The names come with the first dialog that asks; until then the chosen one stays as it is. */
function AgentSelect({ id, projectId, value, onChange, outside = true }: {
  id: string; projectId: string; value: string; onChange: (value: string) => void; outside?: boolean;
}) {
  const { text } = useTranslation();
  const { data } = useQuery({ queryKey: ["project-board-agents", projectId], queryFn: () => readBoardAgents(projectId), staleTime: 60_000 });
  const own = (data ?? []).filter((agent) => agent.kind === "agent").map((agent) => ({ value: agent.id, label: agent.name }));
  const other = outside ? (data ?? []).filter((agent) => agent.kind === "outside").map((agent) => ({ value: agent.id, label: agent.name })) : [];
  const known = !value || [...own, ...other].some((agent) => agent.value === value);
  const options: (SimpleSelectOption | SimpleSelectGroup)[] = [
    { label: text("Agents", "Agent"), options: [{ value: "", label: text("Default Agent", "默认 Agent") }, ...own, ...(known ? [] : [{ value, label: value }])] },
    ...(other.length ? [{ label: text("Outside agents", "外部 Agent"), options: other }] : []),
  ];
  return <SimpleSelect id={id} className="w-full" value={value} onValueChange={onChange} options={options} aria-label={text("Agent", "Agent")} />;
}

export interface TaskFields { title: string; description: string; agent: string; worktree: boolean; depends_on: string[] }

export function TaskDialog({ board, task, onSave, onClose }: {
  board: Board; task: BoardTask | null; onSave: (fields: TaskFields, start: boolean) => Promise<unknown>; onClose: () => void;
}) {
  const { text } = useTranslation();
  const simple = useSimpleView();
  const id = useId();
  const [fields, setFields] = useState<TaskFields>(() => ({
    title: task?.title ?? "", description: task?.description ?? "", agent: task?.agent ?? "", worktree: task?.worktree ?? true,
    depends_on: task?.depends_on ?? [],
  }));
  const set = (patch: Partial<TaskFields>) => setFields((now) => ({ ...now, ...patch }));
  const others = possibleDependencies(board.items, task);
  // A finished task it already waited for does not hold it back.
  const waits = fields.depends_on.some((dep) => board.items.some((one) => one.id === dep && one.state !== "done" && one.state !== "removed"));
  return (
    <FormDialog
      title={task ? text("Edit task", "编辑任务") : text("Add task", "添加任务")}
      submitLabel={task ? text("Save", "保存") : text("Add", "添加")}
      alternateLabel={text("Add and start", "添加并开始")}
      canSubmit={Boolean(fields.title.trim())}
      onSubmit={() => onSave(fields, false)}
      onAlternate={task || waits ? undefined : () => onSave(fields, true)}
      onClose={onClose}
    >
      <Field>
        <FieldLabel htmlFor={`${id}-title`}>{text("Title", "标题")}</FieldLabel>
        <Input id={`${id}-title`} autoFocus required maxLength={300} value={fields.title} onChange={(event) => set({ title: event.target.value })}
          placeholder={text("What is to be done", "要做什么")} />
      </Field>
      <Field>
        <FieldLabel htmlFor={`${id}-details`}>{text("Details", "说明")}</FieldLabel>
        <Textarea id={`${id}-details`} rows={5} maxLength={20000} value={fields.description} onChange={(event) => set({ description: event.target.value })}
          placeholder={text("Everything the agent needs to know, and how the result is checked", "Agent 需要知道的内容，以及如何检查结果")} />
      </Field>
      <Field>
        <FieldLabel htmlFor={`${id}-agent`}>{text("Agent", "Agent")}</FieldLabel>
        <AgentSelect id={`${id}-agent`} projectId={board.project.id} value={fields.agent} onChange={(agent) => set({ agent })} />
      </Field>
      {others.length > 0 && (
        <Field>
          <FieldLabel>{text("Waits for", "等待的任务")}</FieldLabel>
          <FieldDescription>{text("It can start when these are accepted.", "这些任务验收后才能开始。")}</FieldDescription>
          <div className="flex max-h-40 flex-col gap-2 overflow-y-auto">
            {others.map((other) => (
              <label key={other.id} className="flex min-w-0 items-center gap-2 text-fs-base">
                <Checkbox
                  checked={fields.depends_on.includes(other.id)}
                  onCheckedChange={(on) => set({ depends_on: on === true ? [...fields.depends_on, other.id] : fields.depends_on.filter((dep) => dep !== other.id) })}
                />
                <span className="truncate">{other.title}</span>
              </label>
            ))}
          </div>
        </Field>
      )}
      {/* The simple view leaves worktrees out, unless this task already does without one. */}
      {board.project.worktrees && (!simple || task?.worktree === false) && (
        <Field orientation="horizontal">
          <FieldContent>
            <FieldLabel htmlFor={`${id}-worktree`}>{text("Work in a git worktree of its own", "在独立的 git worktree 中工作")}</FieldLabel>
            <FieldDescription>
              {text("Its changes reach the project when you accept the task. Turn it off to work in the project folder itself.",
                "改动在你验收后才进入项目。关闭后直接在项目文件夹中工作。")}
            </FieldDescription>
          </FieldContent>
          <Switch id={`${id}-worktree`} checked={fields.worktree} onCheckedChange={(worktree) => set({ worktree })} />
        </Field>
      )}
    </FormDialog>
  );
}

export function TextDialog({ title, description, label, placeholder, submitLabel, initial = "", onSubmit, onClose }: {
  title: string; description?: string; label: string; placeholder?: string; submitLabel: string; initial?: string;
  onSubmit: (value: string) => Promise<unknown>; onClose: () => void;
}) {
  const id = useId();
  const [value, setValue] = useState(initial);
  return (
    <FormDialog title={title} description={description} submitLabel={submitLabel} canSubmit={Boolean(value.trim())}
      onSubmit={() => onSubmit(value.trim())} onClose={onClose}>
      <Field>
        <FieldLabel htmlFor={id}>{label}</FieldLabel>
        <Textarea id={id} autoFocus rows={6} maxLength={20000} value={value} placeholder={placeholder} onChange={(event) => setValue(event.target.value)} />
      </Field>
    </FormDialog>
  );
}

export function PlanDialog({ board, onPlan, onClose }: {
  board: Board; onPlan: (goal: string, agent: string) => Promise<unknown>; onClose: () => void;
}) {
  const { text } = useTranslation();
  const id = useId();
  const [goal, setGoal] = useState("");
  const [agent, setAgent] = useState("");
  const { limits } = board;
  return (
    <FormDialog
      title={text("Plan with an agent", "让 Agent 规划")}
      description={board.coordinator
        ? text("The agent that coordinates this board gets this too and adds the tasks for it.", "协调这个看板的 Agent 会收到这些内容，并为它添加任务。")
        : text("An agent splits the work into tasks, starts them and follows them in a conversation of its own. You accept the results.",
          "Agent 把工作拆成任务、启动并跟踪它们，有自己的会话。结果由你验收。")}
      submitLabel={text("Plan", "开始规划")}
      canSubmit={Boolean(goal.trim())}
      onSubmit={() => onPlan(goal.trim(), agent)}
      onClose={onClose}
    >
      <Field>
        <FieldLabel htmlFor={`${id}-goal`}>{text("What is to be reached", "要达到什么")}</FieldLabel>
        <Textarea id={`${id}-goal`} autoFocus rows={6} maxLength={20000} value={goal} onChange={(event) => setGoal(event.target.value)} />
      </Field>
      {!board.coordinator && (
        <Field>
          <FieldLabel htmlFor={`${id}-agent`}>{text("Agent", "Agent")}</FieldLabel>
          <AgentSelect id={`${id}-agent`} projectId={board.project.id} value={agent} onChange={setAgent} outside={false} />
        </Field>
      )}
      <FieldDescription>
        {limits.budget_usd
          ? text(`At most ${limits.max_parallel} tasks run at a time, and the board spends at most $${limits.budget_usd.toFixed(2)}.`,
            `最多同时运行 ${limits.max_parallel} 个任务，看板最多花费 $${limits.budget_usd.toFixed(2)}。`)
          : text(`At most ${limits.max_parallel} tasks run at a time. There is no cost limit; Limits sets one.`,
            `最多同时运行 ${limits.max_parallel} 个任务。没有费用上限，可在“限制”中设置。`)}
      </FieldDescription>
    </FormDialog>
  );
}

export function LimitsDialog({ limits, onSave, onClose }: {
  limits: BoardLimits; onSave: (limits: BoardLimits) => Promise<unknown>; onClose: () => void;
}) {
  const { text } = useTranslation();
  const id = useId();
  const [parallel, setParallel] = useState(String(limits.max_parallel));
  const [budget, setBudget] = useState(limits.budget_usd ? String(limits.budget_usd) : "");
  const [autoStart, setAutoStart] = useState(limits.auto_start);
  const [agentAccepts, setAgentAccepts] = useState(limits.agent_accepts);
  const number = Number(parallel);
  const amount = budget.trim() === "" ? null : Number(budget.replace(",", "."));
  const parallelWrong = !(Number.isInteger(number) && number >= 1 && number <= 20);
  const budgetWrong = amount !== null && !(Number.isFinite(amount) && amount >= 0.01 && amount < 1_000_000);
  return (
    <FormDialog
      title={text("Limits of this board", "看板的限制")}
      submitLabel={text("Save", "保存")}
      canSubmit={!parallelWrong && !budgetWrong}
      onSubmit={() => onSave({ max_parallel: number, budget_usd: amount, auto_start: autoStart, agent_accepts: agentAccepts })}
      onClose={onClose}
    >
      <Field data-invalid={parallelWrong || undefined}>
        <FieldLabel htmlFor={`${id}-parallel`}>{text("Tasks at the same time", "同时运行的任务数")}</FieldLabel>
        <Input id={`${id}-parallel`} inputMode="numeric" aria-invalid={parallelWrong} value={parallel} onChange={(event) => setParallel(event.target.value)} />
        <FieldDescription>{text("1 to 20. More tasks wait in the queue.", "1 到 20。更多任务会排队。")}</FieldDescription>
      </Field>
      <Field data-invalid={budgetWrong || undefined}>
        <FieldLabel htmlFor={`${id}-budget`}>{text("Cost limit in US dollars", "费用上限（美元）")}</FieldLabel>
        <Input id={`${id}-budget`} inputMode="decimal" aria-invalid={budgetWrong} value={budget} placeholder={text("No limit", "不限")} onChange={(event) => setBudget(event.target.value)} />
        <FieldDescription>
          {text("For all runs of this board together. When it is reached, running tasks stop before their next request to the model. Outside agents and plans without a price per request are not counted while they run.",
            "看板全部运行的总额。达到后，运行中的任务在下一次模型请求前停止。外部 Agent 和不按请求计价的套餐在运行时不计入。")}
        </FieldDescription>
      </Field>
      <Field orientation="horizontal">
        <FieldContent>
          <FieldLabel htmlFor={`${id}-auto`}>{text("Start ready tasks by themselves", "自动启动可以开始的任务")}</FieldLabel>
          <FieldDescription>{text("Also the tasks an agent has added.", "包括 Agent 添加的任务。")}</FieldDescription>
        </FieldContent>
        <Switch id={`${id}-auto`} checked={autoStart} onCheckedChange={setAutoStart} />
      </Field>
      <Field orientation="horizontal">
        <FieldContent>
          <FieldLabel htmlFor={`${id}-accepts`}>{text("The coordinating agent accepts results", "由协调 Agent 验收结果")}</FieldLabel>
          <FieldDescription>{text("Off: every result waits for you.", "关闭时，每个结果都等你验收。")}</FieldDescription>
        </FieldContent>
        <Switch id={`${id}-accepts`} checked={agentAccepts} onCheckedChange={setAgentAccepts} />
      </Field>
    </FormDialog>
  );
}
