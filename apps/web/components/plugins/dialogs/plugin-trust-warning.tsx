"use client";

import { useState } from "react";
import styles from "../plugins.module.css";
import { usePluginsStore } from "@/lib/abilities/plugins-store";
import { useTranslation } from "@/lib/i18n";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";

interface Props {
  name: string;
  currentLevel: string;
  onDone: () => void;
  onCancel: () => void;
}

export function PluginTrustWarning({ name, currentLevel, onDone, onCancel }: Props) {
  const { t, text } = useTranslation();
  const setTrust = usePluginsStore((s) => s.setTrust);
  const [level, setLevel] = useState<string>(
    currentLevel === "untrusted" ? "community" : currentLevel,
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const submit = async () => {
    setBusy(true);
    setError("");
    try {
      await setTrust(name, level);
      onDone();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const levelLabel = (lvl: string) => (
    lvl === "verified"
      ? text("verified", "已验证（verified）")
      : lvl === "community"
        ? text("community", "社区（community）")
        : text("untrusted", "未信任（untrusted）")
  );

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onCancel(); }}>
      <DialogContent className={styles.dialog} aria-describedby={undefined}>
        <DialogHeader><DialogTitle>{text(`Raise trust level for ${name}`, `提升 ${name} 的信任等级`)}</DialogTitle></DialogHeader>
        <div className={styles.dialogBody}>
          <p>
            {text("Current level: ", "当前等级：")}
            <strong>{levelLabel(currentLevel)}</strong>
            {text(
              ". You must upgrade to community or verified before first enabling it. The hook commands of a community plugin run only in the OS sandbox; those of a verified plugin run without it on a computer that has none.",
              "。首次启用前必须升级至“社区”或“已验证”。“社区”插件的 hook 命令只在操作系统沙箱中运行；电脑没有沙箱时，“已验证”插件的 hook 命令不经沙箱直接运行。",
            )}
          </p>
          <RadioGroup
            className="mt-3 flex gap-4"
            value={level}
            onValueChange={(value) => setLevel(value as typeof level)}
          >
            <label className="flex items-center gap-2">
              <RadioGroupItem value="community" />
              {text("community", "社区（community）")}
            </label>
            <label className="flex items-center gap-2">
              <RadioGroupItem value="verified" />
              {text("verified", "已验证（verified）")}
            </label>
          </RadioGroup>
          {error && <div role="alert" className="mt-2.5 text-fs-xs text-(--error-form)">{error}</div>}
        </div>
        <DialogFooter>
          <Button variant="elevated" onClick={onCancel} disabled={busy}>{t("sidebar.cancel")}</Button>
          <Button onClick={submit} disabled={busy}>
            {busy ? text("Saving...", "保存中...") : text("Save", "保存")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
