"use client";

/**
 * Asks once, at the first start, what OpenProgram is mainly for, and sets the
 * view that fits. The Worker says whether to ask (`offer`): nothing chosen
 * and no conversation begun here yet. Any answer, closing the dialog
 * included, is stored as the view, so no window and no later start asks again.
 */
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { useTranslation } from "@/lib/i18n";
import { saveInterfaceView } from "@/lib/interface-view/save";
import { INTERFACE_URL } from "@/lib/interface-view/keys";
import type { InterfaceAnswer } from "@/lib/interface-view/use-interface-sync";
import { useSettingsData } from "@/lib/prefs/settings-cache";

type Answer = "everyday" | "code" | "both";

export function ViewQuestion() {
  const { text } = useTranslation();
  const offered = useSettingsData<InterfaceAnswer>(INTERFACE_URL)?.offer === true;
  const [closed, setClosed] = useState(false);
  const [saving, setSaving] = useState<Answer | null>(null);
  const [failed, setFailed] = useState("");

  async function choose(answer: Answer) {
    if (saving) return;
    setSaving(answer);
    setFailed("");
    const reason = await saveInterfaceView({ simple: answer === "everyday" });
    setSaving(null);
    if (reason) setFailed(reason);
    else setClosed(true);
  }

  // Not answered: the full view, as before. When this cannot be stored the
  // question comes back at the next start.
  function dismiss() {
    if (saving) return;
    setClosed(true);
    void saveInterfaceView({ simple: false });
  }

  const answers: { id: Answer; title: string; detail: string }[] = [
    {
      id: "everyday",
      title: text("Everyday tasks", "日常事务"),
      detail: text(
        "Writing, files, research, office work. Simple view: steps are told in ordinary words, without code, branches and terminals.",
        "写作、整理文件、查资料、办公。使用简洁视图：用平常的话说明每一步，不显示代码、分支和终端。",
      ),
    },
    {
      id: "code",
      title: text("Writing code", "编写代码"),
      detail: text("Full view: everything is shown.", "使用完整视图：全部显示。"),
    },
    {
      id: "both",
      title: text("Both", "两者都有"),
      detail: text(
        "Full view. You can switch to the simple one at any time.",
        "使用完整视图，可以随时切换到简洁视图。",
      ),
    },
  ];

  return (
    <Dialog open={offered && !closed} onOpenChange={(open) => { if (!open) dismiss(); }}>
      <DialogContent className="sm:max-w-md" data-view-question="">
        <DialogHeader>
          <DialogTitle>{text("What will you mainly use OpenProgram for?", "你主要用 OpenProgram 做什么？")}</DialogTitle>
          <DialogDescription>
            {text(
              "This sets how much is shown. Nothing is switched off, and you can change it in Settings > General or with /simple-view.",
              "这决定界面显示多少内容，不会关闭任何功能。之后可以在“设置 > 通用”里或用 /simple-view 更改。",
            )}
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-2">
          {answers.map(({ id, title, detail }) => (
            <Button
              key={id}
              type="button"
              variant="elevated"
              className="h-auto min-h-10 w-full justify-between gap-3 py-2.5 text-left font-normal whitespace-normal"
              disabled={saving !== null}
              aria-busy={saving === id}
              data-answer={id}
              onClick={() => void choose(id)}
            >
              <span className="flex min-w-0 flex-col gap-0.5">
                <span className="font-medium text-text-primary">{title}</span>
                <span className="text-fs-sm text-text-muted">{detail}</span>
              </span>
              {saving === id ? <Spinner /> : null}
            </Button>
          ))}
        </div>
        {failed ? (
          <p role="alert" className="m-0 text-fs-sm text-accent-red">
            {text(`Not saved: ${failed}. Choose again to retry.`, `未能保存：${failed}。请再选一次。`)}
          </p>
        ) : null}
        <div className="flex justify-end">
          <Button type="button" variant="ghost" disabled={saving !== null} onClick={dismiss}>
            {text("Not now", "暂不选择")}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
