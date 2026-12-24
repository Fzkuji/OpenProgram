"use client";

/** The plan of a research and its limits, being changed. While the agent searches only the limits can change. */
import { useState } from "react";
import { Plus, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Field, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useTranslation } from "@/lib/i18n";
import { changeResearch, type Research, type ResearchLimits } from "@/lib/research/research-state";
import styles from "./research.module.css";

const MOST_QUESTIONS = 20;

export function ResearchDialog({ sessionId, research, onClose }: { sessionId: string; research: Research; onClose: () => void }) {
  const { text } = useTranslation();
  const plan = research.plan;
  const [title, setTitle] = useState(plan?.title || research.title);
  const [questions, setQuestions] = useState(() => (plan?.questions.length ? plan.questions : [""]).map((question, id) => ({ id, question })));
  const [nextId, setNextId] = useState(questions.length);
  const [limits, setLimits] = useState(() => ({
    minutes: String(research.limits.minutes ?? ""), sources: String(research.limits.sources ?? ""), cost_usd: String(research.limits.cost_usd ?? ""),
  }));
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const planOpen = research.status === "planned" || research.status === "stopped";

  async function save() {
    setBusy(true);
    setError("");
    try {
      const given = questions.map(({ question }) => question.trim()).filter(Boolean);
      const changed = plan && (title.trim() !== plan.title || given.join("\n") !== plan.questions.join("\n"));
      if (planOpen && (changed || (!plan && given.length))) {
        await changeResearch(sessionId, research.id, { action: "plan", title, questions: given, revision: plan?.revision }, text);
      }
      const wanted: Partial<ResearchLimits> = {};
      for (const key of ["minutes", "sources", "cost_usd"] as const) {
        const value = limits[key].trim() ? Number(limits[key]) : null;
        if ((value || null) !== research.limits[key]) wanted[key] = value;
      }
      if (Object.keys(wanted).length) await changeResearch(sessionId, research.id, { action: "limits", ...wanted }, text);
      onClose();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  }

  const limitFields = [
    ["minutes", text("Time (minutes)", "时间（分钟）")], ["sources", text("Sources", "来源数量")], ["cost_usd", text("Cost (USD)", "费用（美元）")],
  ] as const;

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{planOpen ? text("Change the research", "修改研究") : text("Limits of the research", "研究的上限")}</DialogTitle>
          <DialogDescription>
            {text("At a limit the agent stops searching and writes the report from what it has read. Empty means no limit.",
              "达到上限时，Agent 停止搜索，并根据已阅读的内容写报告。留空表示不限。")}
          </DialogDescription>
        </DialogHeader>
        <form id="research-form" className="grid max-h-[60vh] gap-3.5 overflow-auto p-0.5" onSubmit={(event) => { event.preventDefault(); void save(); }}>
          {planOpen ? <>
            <Field>
              <FieldLabel htmlFor="research-title">{text("Title of the report", "报告标题")}</FieldLabel>
              <Input id="research-title" value={title} maxLength={80} onChange={(event) => setTitle(event.target.value)} />
            </Field>
            <Field>
              <FieldLabel>{text("Questions the report answers", "报告要回答的问题")}</FieldLabel>
              {questions.map((entry, index) => (
                <div key={entry.id} className="flex items-start gap-1.5">
                  <span className="w-[18px] shrink-0 pt-1.5 text-right text-fs-sm text-text-muted" aria-hidden="true">{index + 1}</span>
                  <Textarea
                    rows={1}
                    className="min-h-(--ui-button-h)"
                    aria-label={text(`Question ${index + 1}`, `问题 ${index + 1}`)}
                    value={entry.question}
                    maxLength={500}
                    onChange={(event) => setQuestions(questions.map((one) => (one.id === entry.id ? { ...one, question: event.target.value } : one)))}
                  />
                  <Button
                    type="button" variant="ghost" size="icon-sm" disabled={questions.length < 2}
                    aria-label={text(`Remove question ${index + 1}`, `移除问题 ${index + 1}`)}
                    onClick={() => setQuestions(questions.filter((one) => one.id !== entry.id))}
                  ><X aria-hidden="true" /></Button>
                </div>
              ))}
              <Button
                type="button" variant="ghost" size="sm" className="self-start" disabled={questions.length >= MOST_QUESTIONS}
                onClick={() => { setQuestions([...questions, { id: nextId, question: "" }]); setNextId(nextId + 1); }}
              ><Plus aria-hidden="true" />{text("Add a question", "添加问题")}</Button>
            </Field>
          </> : null}
          <div className="grid grid-cols-[repeat(auto-fit,minmax(130px,1fr))] gap-2.5">
            {limitFields.map(([key, label]) => (
              <Field key={key}>
                <FieldLabel htmlFor={`research-${key}`}>{label}</FieldLabel>
                <Input
                  id={`research-${key}`} type="number" min={0} step={key === "cost_usd" ? "any" : 1} inputMode="decimal" placeholder={text("No limit", "不限")}
                  value={limits[key]} onChange={(event) => setLimits({ ...limits, [key]: event.target.value })}
                />
              </Field>
            ))}
          </div>
          {error ? <p className={styles.warn} role="alert">{error}</p> : null}
        </form>
        <DialogFooter>
          <Button variant="ghost" onClick={onClose}>{text("Cancel", "取消")}</Button>
          <Button type="submit" form="research-form" disabled={busy}>{text("Save", "保存")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
