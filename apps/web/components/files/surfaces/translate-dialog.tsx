"use client";

import { useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { useDocumentChat } from "@/lib/chat/resources/target-chat";
import { LANGUAGES, offeredLanguage } from "@/lib/documents/translation";
import { fileName } from "@/lib/files/prose-file-paths";
import { useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import { saveSetting } from "@/lib/settings/save-setting";
import { SETTINGS_URL } from "@/lib/settings/settings-urls";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SimpleSelect } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";

const OTHER = "other";

/** Asks for the language and the terms of a translation. `onTranslate` answers "" once a conversation has the request. */
export function TranslateDialog({ path, open, onClose, onTranslate, openedFrom }: {
  path: string; open: boolean; onClose: () => void;
  /** The conversation the document was opened from. */
  openedFrom?: string;
  onTranslate: (language: [en: string, zh: string], terms: string) => Promise<string>;
}) {
  return <Dialog open={open} onOpenChange={(value) => { if (!value) onClose(); }}>
    <DialogContent>{open ? <TranslateForm path={path} onClose={onClose} onTranslate={onTranslate} openedFrom={openedFrom} /> : null}</DialogContent>
  </Dialog>;
}

function TranslateForm({ path, onClose, onTranslate, openedFrom }: Omit<Parameters<typeof TranslateDialog>[0], "open">) {
  const { text, locale } = useTranslation();
  const chat = useDocumentChat(openedFrom);
  const settings = useSettingsData<{ settings?: { key: string; value?: unknown }[] }>(SETTINGS_URL)?.settings;
  const kept = (key: string) => String(settings?.find((row) => row.key === key)?.value ?? "");
  const [chosen, setChosen] = useState<string | null>(null);
  const [other, setOther] = useState<string | null>(null);
  const [typed, setTyped] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const offered = offeredLanguage(kept("documents.language"), locale);
  const listed = LANGUAGES.some(([en]) => en === offered);
  const value = chosen ?? (listed ? offered : OTHER);
  const named = other ?? (listed ? "" : offered);
  const names: [string, string] | undefined = value === OTHER ? named.trim() ? [named.trim(), named.trim()] : undefined
    : [...LANGUAGES.find(([en]) => en === value)!] as [string, string];
  const glossary = typed ?? kept("documents.glossary");
  // The field waits for the kept terms, unless they cannot be read.
  const unreadable = useSettingsFailure(SETTINGS_URL) !== "";

  async function submit() {
    if (!names || busy) return;
    setBusy(true);
    // The tool reads the terms from the settings; where they could not be stored the message carries them.
    // Without the kept terms nothing is stored: that would replace them by the ones typed here.
    const unsaved = typed !== null && typed !== kept("documents.glossary") && (!settings || await saveSetting("documents.glossary", typed) !== "");
    if (settings && names[0] !== kept("documents.language")) void saveSetting("documents.language", names[0]);
    const failed = await onTranslate(names, unsaved ? glossary : "").catch((failure: unknown) => failure instanceof Error ? failure.message : String(failure));
    setBusy(false);
    setProblem(failed);
    if (!failed) onClose();
  }

  return <form className="flex flex-col gap-4" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
    <DialogHeader>
      <DialogTitle>{text("Translate document", "翻译文档")}</DialogTitle>
      <DialogDescription>{/\.pdf$/i.test(path)
        ? text(`Makes a Word file beside ${fileName(path)} with its text, tables and pictures. The PDF stays as it is.`, `在 ${fileName(path)} 旁生成一个 Word 文件，包含其文字、表格和图片。PDF 保持不变。`)
        : text(`Makes a new file beside ${fileName(path)} with the same layout, pictures and formulas. The original stays as it is.`, `在 ${fileName(path)} 旁生成一个新文件，版式、图片和公式不变。原文件保持不变。`)}</DialogDescription>
    </DialogHeader>
    <div className="flex flex-col gap-2">
      <Label>{text("Into", "目标语言")}</Label>
      <SimpleSelect className="w-full" label={text("Into", "目标语言")} value={value} onValueChange={setChosen}
        options={[...LANGUAGES.map(([en, zh]) => ({ value: en, label: text(en, zh) })), { value: OTHER, label: text("Another language", "其他语言") }]} />
      {value === OTHER ? <Input autoFocus={chosen === OTHER} value={named} maxLength={60} aria-label={text("Language", "语言")} placeholder={text("Name of the language", "语言名称")}
        onChange={(event) => setOther(event.target.value)} /> : null}
    </div>
    <div className="flex flex-col gap-2">
      <Label htmlFor="translation-glossary">{text("Terms with a fixed translation (optional)", "固定译法的术语（可选）")}</Label>
      <Textarea id="translation-glossary" value={glossary} className="max-h-40" spellCheck={false} disabled={!settings && !unreadable}
        placeholder={text("One on each line: Umsatz = revenue", "每行一条：Umsatz = 营业收入")} onChange={(event) => setTyped(event.target.value)} />
      <p className="m-0 text-fs-xs text-(--text-muted)">{!settings && unreadable
        ? text("The kept terms could not be read. The ones typed here are used for this translation only, beside them.", "无法读取已保存的术语。此处填写的只用于这次翻译，已保存的术语仍会使用。")
        : text("Kept for the next translations. You can also change them in Settings, General.", "会保留给以后的翻译使用，也可在“设置 → 通用”中修改。")}</p>
    </div>
    {problem ? <p role="alert" className="m-0 text-fs-xs text-(--error-document)">{problem}</p> : null}
    <p className="m-0 text-fs-xs text-(--text-muted)">{chat
      ? text(`The conversation ${chat.title ? `“${chat.title}”` : "that is open"} translates it with its model, shows how far it is, and can be stopped there.`, `由${chat.title ? `对话“${chat.title}”` : "当前打开的对话"}用其模型翻译，并在那里显示进度，也可以在那里停止。`)
      : text("No conversation is open. The request opens in a new one, ready to send.", "没有打开的对话。请求会放进一个新对话，等你发送。")}</p>
    <DialogFooter>
      <Button type="button" variant="elevated" onClick={onClose}>{text("Cancel", "取消")}</Button>
      <Button type="submit" disabled={!names || busy}>{chat ? text("Translate", "翻译") : text("Open in a new chat", "在新对话中打开")}</Button>
    </DialogFooter>
  </form>;
}
