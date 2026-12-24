"use client";

import { useEffect, useId, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Field, FieldDescription, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { SimpleSelect } from "@/components/ui/select";
import type { CustomCodeEditor } from "@/lib/desktop/bridge/bridge-api";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { chooseCodeEditor, refreshCodeEditors, saveCustomEditor, useCodeEditors } from "@/lib/files/code-editors";
import { canBrowseLocalFiles } from "@/lib/files/local-file-url";
import { useTranslation } from "@/lib/i18n";
import { SettingsRow } from "../settings-ui";

/** The id the desktop app gives the user's own editor (main/files/custom-editor.js). */
const CUSTOM_ID = "custom";

/** The editor "Open in …" uses: one the desktop app found, or one the user
 *  describes with a command line. Absent where files are not on this computer. */
export function CodeEditorSetting() {
  const { text } = useTranslation();
  const api = useDesktopBridge()?.editors;
  const { editors, current, custom } = useCodeEditors();
  // Its program was moved or uninstalled since it was added.
  const gone = custom && !editors.some((editor) => editor.id === CUSTOM_ID) ? custom.name : null;
  const [editing, setEditing] = useState(false);
  const canAdd = Boolean(api?.setCustom);
  // An editor may have been installed since the list was read.
  useEffect(() => { void refreshCodeEditors(); }, []);
  if (!api || !canBrowseLocalFiles() || (!current && !canAdd)) return null;
  const label = text("Code editor", "代码编辑器");
  return (
    <SettingsRow
      label={label}
      description={gone ? text(
        `The program of ${gone} was not found, so files open in another editor. Edit its command or remove it.`,
        `没有找到 ${gone} 的程序，文件会在其他编辑器中打开。请修改它的命令或将其移除。`,
      ) : current ? text(
        "Opens files and project folders from their menus and from the file viewer.",
        "从文件和项目文件夹的菜单以及文件查看器中打开时使用。",
      ) : text(
        "No editor was found on this computer. Add yours with the command that starts it.",
        "这台电脑上没有找到编辑器。可以用启动它的命令添加你的编辑器。",
      )}
    >
      <span className="flex min-w-0 flex-wrap items-center justify-end gap-2">
        {current ? (
          <SimpleSelect
            value={current}
            options={editors.map((editor) => ({ value: editor.id, label: editor.name }))}
            onValueChange={(id) => void chooseCodeEditor(id)}
            label={label}
          />
        ) : null}
        {canAdd ? (
          <Button type="button" variant="elevated" onClick={() => setEditing(true)}>
            {custom ? text(`Edit ${custom.name}…`, `编辑 ${custom.name}…`) : text("Add an editor…", "添加编辑器…")}
          </Button>
        ) : null}
      </span>
      {editing ? <CustomEditorDialog known={custom ?? null} onClose={() => setEditing(false)} /> : null}
    </SettingsRow>
  );
}

function CustomEditorDialog({ known, onClose }: { known: CustomCodeEditor | null; onClose: () => void }) {
  const { text } = useTranslation();
  const bridge = useDesktopBridge();
  const api = bridge?.editors;
  const example = bridge?.platform === "darwin" ? '"/Applications/My Editor.app" {file}'
    : bridge?.platform === "linux" ? "/usr/local/bin/editor +{line} {file}" : '"C:\\Tools\\editor.exe" +{line} {file}';
  const nameId = useId(), commandId = useId();
  const [name, setName] = useState(known?.name ?? "");
  const [command, setCommand] = useState(known?.command ?? "");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  const reasons: Record<string, string> = {
    name_missing: text("Give the editor a name.", "请填写编辑器的名称。"),
    command_missing: text("Enter the command that starts the editor.", "请填写启动编辑器的命令。"),
    quote_open: text("A quotation mark in the command is not closed.", "命令中有未闭合的引号。"),
    batch_file: text("A .cmd or .bat file cannot be used. Choose the editor's .exe file.", "不能使用 .cmd 或 .bat 文件，请选择编辑器的 .exe 文件。"),
    program_not_found: text(
      "The program was not found. Give its full path, in quotation marks when it has a space.",
      "没有找到该程序。请填写完整路径，路径中有空格时加引号。",
    ),
  };
  const save = async (editor: CustomCodeEditor | null) => {
    if (saving) return;
    setSaving(true);
    setError("");
    const result = await saveCustomEditor(editor).catch(() => null);
    setSaving(false);
    if (result?.ok) onClose();
    else setError(reasons[result?.error ?? ""] ?? text("The editor was not saved.", "编辑器没有保存。"));
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    void save({ name, command });
  };
  const pick = async () => {
    const program = await api?.pickProgram?.().catch(() => null);
    if (!program) return;
    setCommand(`"${program}" {file}`);
    if (!name.trim()) setName(program.split(/[\\/]/).pop()!.replace(/\.(exe|app)$/i, ""));
  };

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{known ? text("Edit your editor", "编辑你的编辑器") : text("Add an editor", "添加编辑器")}</DialogTitle>
          <DialogDescription>{text(
            "OpenProgram starts it with this command, without a shell. It needs a window of its own: an editor that runs in a terminal shows nothing.",
            "OpenProgram 用这条命令启动它，不经过 shell。编辑器需要有自己的窗口：在终端中运行的编辑器不会显示。",
          )}</DialogDescription>
        </DialogHeader>
        <form className="flex flex-col gap-4" onSubmit={submit}>
          <Field>
            <FieldLabel htmlFor={nameId}>{text("Name", "名称")}</FieldLabel>
            <Input id={nameId} value={name} maxLength={60} onChange={(event) => setName(event.target.value)} />
          </Field>
          <Field>
            <FieldLabel htmlFor={commandId}>{text("Command", "命令")}</FieldLabel>
            <span className="flex flex-wrap items-center gap-2">
              <Input id={commandId} className="min-w-[220px] flex-1 font-mono" value={command} spellCheck={false}
                placeholder={example} aria-invalid={Boolean(error)}
                onChange={(event) => setCommand(event.target.value)} />
              {api?.pickProgram ? (
                <Button type="button" variant="elevated" onClick={() => void pick()}>{text("Choose program…", "选择程序…")}</Button>
              ) : null}
            </span>
            <FieldDescription>{text(
              "{file} is the file or folder, {line} and {column} the position in it, 1 when none is known.",
              "{file} 是文件或文件夹，{line} 和 {column} 是其中的位置，未知时为 1。",
            )}</FieldDescription>
          </Field>
          {error ? <FieldError>{error}</FieldError> : null}
          <DialogFooter>
            {known ? (
              <Button type="button" variant="destructive" className="sm:mr-auto" disabled={saving} onClick={() => void save(null)}>
                {text("Remove", "移除")}
              </Button>
            ) : null}
            <Button type="button" variant="elevated" onClick={onClose}>{text("Cancel", "取消")}</Button>
            <Button type="submit" disabled={saving}>{text("Save", "保存")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
