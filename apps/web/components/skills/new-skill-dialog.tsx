"use client";

import { useState } from "react";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { useSkills } from "@/lib/abilities/skills-store";
import { useTranslation } from "@/lib/i18n";

export function NewSkillDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { t, text } = useTranslation();
  const { createSkill } = useSkills();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [category, setCategory] = useState("");
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const reset = () => {
    setName(""); setDescription(""); setCategory(""); setBody(""); setErr(null);
  };

  const submit = async () => {
    if (!name.trim()) { setErr(text("Name is required.", "名称为必填项。")); return; }
    setBusy(true);
    setErr(null);
    try {
      await createSkill({ name: name.trim(), description, category, body });
      reset();
      onClose();
    } catch (e) {
      setErr(String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(o) => { if (!o) { reset(); onClose(); } }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[640px]">
        <DialogHeader>
          <DialogTitle>{text("New skill", "新建技能")}</DialogTitle>
          <DialogDescription>
            {text("Create a reusable skill with a SKILL.md guide.", "创建一个包含 SKILL.md 说明的可复用技能。")}
          </DialogDescription>
        </DialogHeader>
        <form
          className="flex min-h-0 flex-1 flex-col gap-4"
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-0.5 pr-1">
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="skill-name">{text("Name", "名称")}</Label>
              <Input
                id="skill-name"
                value={name}
                onChange={(e) => { setName(e.target.value); if (err) setErr(null); }}
                placeholder="my-skill"
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="skill-desc">{text("Description", "描述")}</Label>
              <Input id="skill-desc" value={description} onChange={(e) => setDescription(e.target.value)}
                placeholder={text("One-line trigger description", "一行触发描述")} />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="skill-cat">{text("Category", "分类")}</Label>
              <Input id="skill-cat" value={category} onChange={(e) => setCategory(e.target.value)} placeholder="devops" />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="skill-body">{text("Body (markdown)", "正文（Markdown）")}</Label>
              <Textarea
                id="skill-body"
                value={body}
                onChange={(e) => setBody(e.target.value)}
                rows={10}
                className="min-h-[180px] font-mono text-fs-xs"
                placeholder={text("# My Skill\n\nWhat this skill does...", "# 我的技能\n\n这个技能的用途...")}
              />
            </div>
          </div>
          {err && <div role="alert" className="text-fs-xs text-destructive">{err}</div>}
          <DialogFooter>
            <Button type="button" variant="elevated" onClick={() => { reset(); onClose(); }}>{t("sidebar.cancel")}</Button>
            <Button type="submit" disabled={busy}>{busy ? text("Creating...", "创建中...") : text("Create", "创建")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
