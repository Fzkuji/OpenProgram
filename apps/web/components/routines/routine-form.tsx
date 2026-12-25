"use client";

/** The parts of a routine as fields: name, what it does, inputs, steps, checks and corrections. */
import { useId, type ReactNode } from "react";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ManageIconButton } from "@/components/ui/manage-page";
import { Textarea } from "@/components/ui/textarea";
import { useTranslation } from "@/lib/i18n";
import type { RoutineParts } from "@/lib/routines/routines";

function Section({ title, hint, add, onAdd, disabled, children }: {
  title: string; hint: string; add: string; onAdd: () => void; disabled?: boolean; children: ReactNode;
}) {
  return (
    <section className="flex flex-col gap-2" aria-label={title}>
      <div>
        <h3 className="text-fs-base font-medium text-text-primary">{title}</h3>
        <p className="text-fs-xs text-text-muted">{hint}</p>
      </div>
      {children}
      <Button type="button" variant="elevated" size="sm" className="self-start" disabled={disabled} onClick={onAdd}>
        <Plus aria-hidden />
        {add}
      </Button>
    </section>
  );
}

/** An ordered list of texts, one field each, that can be moved, removed and added to. */
function TextItems({ title, hint, add, items, disabled, onChange }: {
  title: string; hint: string; add: string; items: string[]; disabled?: boolean; onChange: (items: string[]) => void;
}) {
  const { text } = useTranslation();
  const put = (index: number, value: string) => onChange(items.map((item, at) => (at === index ? value : item)));
  const swap = (index: number, other: number) => {
    const next = [...items];
    [next[index], next[other]] = [next[other], next[index]];
    onChange(next);
  };
  return (
    <Section title={title} hint={hint} add={add} disabled={disabled} onAdd={() => onChange([...items, ""])}>
      {items.map((item, index) => {
        const name = `${title} ${index + 1}`;
        return (
          <div key={index} className="flex items-start gap-2">
            <span className="w-5 shrink-0 pt-2 text-right text-fs-xs text-text-muted" aria-hidden="true">{index + 1}</span>
            <Textarea
              rows={1}
              className="max-h-60 min-h-(--ui-button-h) flex-1"
              aria-label={name}
              disabled={disabled}
              value={item}
              onChange={(event) => put(index, event.target.value)}
            />
            <span className="flex shrink-0 items-center pt-1">
              <ManageIconButton label={text(`Move ${name} up`, `上移${name}`)} tooltip={text("Move up", "上移")}
                disabled={disabled || index === 0} onClick={() => swap(index, index - 1)}><ArrowUp aria-hidden /></ManageIconButton>
              <ManageIconButton label={text(`Move ${name} down`, `下移${name}`)} tooltip={text("Move down", "下移")}
                disabled={disabled || index === items.length - 1} onClick={() => swap(index, index + 1)}><ArrowDown aria-hidden /></ManageIconButton>
              <ManageIconButton label={text(`Remove ${name}`, `删除${name}`)} tooltip={text("Remove", "删除")} danger
                disabled={disabled} onClick={() => onChange(items.filter((_, at) => at !== index))}><Trash2 aria-hidden /></ManageIconButton>
            </span>
          </div>
        );
      })}
    </Section>
  );
}

export function RoutineForm({ parts, disabled, onChange }: {
  parts: RoutineParts; disabled?: boolean; onChange: (parts: RoutineParts) => void;
}) {
  const { text } = useTranslation();
  const id = useId();
  const { inputs } = parts;
  const putInput = (index: number, change: Partial<RoutineParts["inputs"][number]>) =>
    onChange({ ...parts, inputs: inputs.map((input, at) => (at === index ? { ...input, ...change } : input)) });
  return (
    <>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor={`${id}-title`}>{text("Name", "名称")}</Label>
        <Input id={`${id}-title`} disabled={disabled} value={parts.title}
          onChange={(event) => onChange({ ...parts, title: event.target.value })} />
      </div>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor={`${id}-about`}>{text("What it does and when to use it", "做什么、什么时候用")}</Label>
        <Input id={`${id}-about`} disabled={disabled} value={parts.description}
          onChange={(event) => onChange({ ...parts, description: event.target.value })} />
      </div>
      <Section
        title={text("Inputs", "输入")}
        hint={text("What differs from run to run. Write {name} in a step for its value.", "每次运行不同的内容。在步骤里用 {名称} 表示它的值。")}
        add={text("Add input", "添加输入")}
        disabled={disabled}
        onAdd={() => onChange({ ...parts, inputs: [...inputs, { name: "", description: "", default: "" }] })}
      >
        {inputs.map((input, index) => {
          const name = text(`Input ${index + 1}`, `输入 ${index + 1}`);
          return (
            <div key={index} className="flex flex-wrap items-center gap-2">
              <Input className="min-w-[96px] flex-1" disabled={disabled} aria-label={text(`${name}: name`, `${name}：名称`)}
                placeholder={text("Name", "名称")} value={input.name} onChange={(event) => putInput(index, { name: event.target.value })} />
              <Input className="min-w-[140px] flex-2" disabled={disabled} aria-label={text(`${name}: description`, `${name}：说明`)}
                placeholder={text("Description", "说明")} value={input.description}
                onChange={(event) => putInput(index, { description: event.target.value })} />
              <Input className="min-w-[96px] flex-1" disabled={disabled} aria-label={text(`${name}: default`, `${name}：默认值`)}
                placeholder={text("Default", "默认值")} value={input.default}
                onChange={(event) => putInput(index, { default: event.target.value })} />
              <ManageIconButton label={text(`Remove ${name}`, `删除${name}`)} tooltip={text("Remove", "删除")} danger disabled={disabled}
                onClick={() => onChange({ ...parts, inputs: inputs.filter((_, at) => at !== index) })}><Trash2 aria-hidden /></ManageIconButton>
            </div>
          );
        })}
      </Section>
      <TextItems title={text("Steps", "步骤")} hint={text("What is done, in order.", "按顺序要做的事。")}
        add={text("Add step", "添加步骤")} items={parts.steps} disabled={disabled}
        onChange={(steps) => onChange({ ...parts, steps })} />
      <TextItems title={text("Checks", "检查")} hint={text("How to see that a run worked.", "怎样看出这次运行成功了。")}
        add={text("Add check", "添加检查")} items={parts.checks} disabled={disabled}
        onChange={(checks) => onChange({ ...parts, checks })} />
      <TextItems title={text("Corrections", "修正")} hint={text("Rules that win over the steps.", "与步骤冲突时以这里为准。")}
        add={text("Add correction", "添加修正")} items={parts.corrections} disabled={disabled}
        onChange={(corrections) => onChange({ ...parts, corrections })} />
    </>
  );
}
