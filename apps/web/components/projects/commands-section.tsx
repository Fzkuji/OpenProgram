"use client";

/**
 * The commands of a project (/api/project-commands): the ones its files
 * offer, the person's own, and the one that prepares a new worktree. They are
 * run from the chat's Commands chip; here they are added, changed, hidden and
 * the preparation is set.
 */
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Switch } from "@/components/ui/switch";
import { SettingsRow, SettingsSection } from "@/components/settings/settings-ui";
import { useTranslation } from "@/lib/i18n";
import { removeCommand, saveCommand, setCommands, type ProjectCommand } from "@/lib/projects/project-commands";
import { useProjectCommands } from "@/lib/projects/use-project-commands";

type Draft = { name: string; command: string; folder: string; replaces: string };

/** A command: one line, or as many as it has. A one-line field would drop the line ends of a script. */
function CommandText(props: Pick<React.ComponentProps<"textarea">, "id" | "className" | "placeholder" | "required" | "aria-label" | "onChange"> & { value: string }) {
  const { onChange, value, ...rest } = props;
  // It stays a field of many lines while its text is edited, so that the cursor stays in it.
  const [lines, setLines] = useState(value.includes("\n"));
  if (!lines && value.includes("\n")) setLines(true);
  return lines
    ? <Textarea value={value} rows={Math.min(12, value.split("\n").length)} onChange={onChange} {...rest} />
    : <Input value={value} onChange={onChange as unknown as React.ChangeEventHandler<HTMLInputElement>} {...rest} />;
}

export function CommandsSection({ projectId }: { projectId: string }) {
  return <ProjectCommandSettings key={projectId} projectId={projectId} />;
}

function ProjectCommandSettings({ projectId }: { projectId: string }) {
  const { text } = useTranslation();
  const { shown, error, busy, act } = useProjectCommands({ project_id: projectId });
  const [draft, setDraft] = useState<Draft | null>(null);
  const [prepare, setPrepare] = useState<string | null>(null);
  const kept = shown?.prepare?.command ?? "";
  const [drawnKept, setDrawnKept] = useState(kept);
  if (drawnKept !== kept) {
    setDrawnKept(kept);
    setPrepare(null);
  }
  if (!shown) return error ? <SettingsSection title={text("Commands", "命令")}><p role="alert">{error}</p></SettingsSection> : null;
  // On another machine: nothing of this runs there.
  if (!shown.folder) return null;

  const value = prepare ?? kept;
  const save = async () => {
    if (!draft) return;
    if (await act("save", (of) => saveCommand(of, { name: draft.name, command: draft.command, folder: draft.folder, replaces: draft.replaces }))) setDraft(null);
  };
  const describe = (item: ProjectCommand) => (
    <><code className="break-all">{item.command}</code>{item.below ? ` · ${text(`in ${item.below}`, `在 ${item.below} 中`)}` : ""}{item.source ? ` · ${text(`from ${item.source}`, `来自 ${item.source}`)}` : ""}</>
  );
  const form = draft ? (
    <form className="flex flex-wrap items-center gap-2 py-3" onSubmit={(event) => { event.preventDefault(); void save(); }}>
      <Input className="w-[160px] max-[760px]:w-full" value={draft.name} maxLength={60} autoFocus required aria-label={text("Name", "名称")}
        placeholder={text("Name, such as Test", "名称，例如“测试”")} onChange={(event) => setDraft({ ...draft, name: event.target.value })} />
      <CommandText className="min-w-[200px] flex-1 font-mono" value={draft.command} required aria-label={text("Command", "命令")}
        // one language: an example to type
        placeholder="npm test" onChange={(event) => setDraft({ ...draft, command: event.target.value })} />
      <Input className="w-[160px] max-[760px]:w-full" value={draft.folder} aria-label={text("Folder in the project", "项目中的文件夹")}
        placeholder={text("Folder (optional)", "文件夹（可选）")} onChange={(event) => setDraft({ ...draft, folder: event.target.value })} />
      <Button type="button" variant="ghost" onClick={() => setDraft(null)}>{text("Cancel", "取消")}</Button>
      <Button type="submit" disabled={Boolean(busy) || !draft.name.trim() || !draft.command.trim()}>{text("Save", "保存")}</Button>
    </form>
  ) : null;

  return (
    <>
      <SettingsSection title={text("Commands", "命令")}
        description={text("Run them from the Commands button at the message box, on the phone from the chat's details, in the terminal with /run.",
          "在消息框旁的“命令”按钮中运行；手机上在对话的详情中，终端界面中使用 /run。")}
        action={<Button variant="elevated" size="sm" disabled={draft?.replaces === ""} onClick={() => setDraft({ name: "", command: "", folder: "", replaces: "" })}>
          {text("Add Command", "添加命令")}</Button>}>
        {draft && !draft.replaces ? form : null}
        {shown.commands.map((item) => (draft?.replaces === item.name ? <div key={item.name}>{form}</div> : (
          <SettingsRow key={item.name} label={item.name} description={describe(item)}>
            <Button variant="ghost" size="sm" disabled={Boolean(busy)} onClick={() => setDraft({ name: item.name, command: item.command, folder: item.below ?? "", replaces: item.name })}
              aria-label={text(`Edit ${item.name}`, `编辑 ${item.name}`)}>{text("Edit", "编辑")}</Button>
            <Button variant="ghost" size="sm" disabled={Boolean(busy)} onClick={() => void act("remove", (of) => removeCommand(of, item.name))}
              aria-label={item.own ? text(`Remove ${item.name}`, `移除 ${item.name}`) : text(`Hide ${item.name}`, `隐藏 ${item.name}`)}>
              {item.own ? text("Remove", "移除") : text("Hide", "隐藏")}</Button>
          </SettingsRow>
        )))}
        {!shown.commands.length && !draft ? (
          <p className="py-3 text-text-muted">{text("The project's files offer no command to start, test or build it. Add your own.",
            "项目的文件中没有启动、测试或构建命令。可以添加自己的命令。")}</p>
        ) : null}
        {draft && error ? <p role="alert" className="py-3 text-[var(--accent-orange)]">{error}</p> : null}
        {shown.hidden.length ? (
          <SettingsRow label={text("Hidden", "已隐藏")} description={shown.hidden.join(", ")}>
            <Button variant="ghost" size="sm" disabled={Boolean(busy)} onClick={() => void act("hidden", (of) => setCommands(of, { hidden: [] }))}>
              {text("Show Again", "重新显示")}</Button>
          </SettingsRow>
        ) : null}
      </SettingsSection>
      <SettingsSection title={text("Preparing a new worktree", "准备新的 worktree")}
        description={text("A worktree holds only what is in Git, so packages have to be installed in it. Files listed in .worktreeinclude are copied without a command.",
          "worktree 只包含 Git 中的内容，因此需要在其中安装软件包。.worktreeinclude 中列出的文件会自动复制，不需要命令。")}>
        <SettingsRow stacked label={text("Command", "命令")} htmlFor={`prepare-${projectId}`}
          description={shown.prepare?.offer && shown.prepare.offer !== kept
            ? text(`The project's files (${shown.prepare.source}) name: ${shown.prepare.offer}`, `项目的文件（${shown.prepare.source}）给出的是：${shown.prepare.offer}`)
            : shown.prepare?.source && !shown.prepare.own ? text(`From ${shown.prepare.source}`, `来自 ${shown.prepare.source}`) : undefined}>
          <form className="flex w-full flex-wrap items-center gap-2" onSubmit={(event) => {
            event.preventDefault();
            void act("prepare", (of) => setCommands(of, { prepare: value.trim() }));
          }}>
            <CommandText id={`prepare-${projectId}`} className="min-w-[200px] flex-1 font-mono" value={value}
              placeholder={text("None", "无")} onChange={(event) => setPrepare(event.target.value)} />
            {shown.prepare?.own && !(shown.prepare.for_new && shown.prepare.offer === kept) ? (
              <Button type="button" variant="ghost" disabled={Boolean(busy)} onClick={() => void act("prepare", (of) => setCommands(of, { prepare: null }))}>
                {text("Reset", "重置")}</Button>
            ) : null}
            <Button type="submit" variant="elevated" disabled={Boolean(busy) || value.trim() === kept}>{text("Save", "保存")}</Button>
          </form>
        </SettingsRow>
        <SettingsRow label={text("Run it in every new worktree", "在每个新 worktree 中自动运行")} htmlFor={`prepare-new-${projectId}`}
          description={text("Once, right after the worktree is made. When it fails, the worktree stays and can be used.",
            "在 worktree 创建后立即运行一次。失败时 worktree 会保留，仍可使用。")}>
          <Switch id={`prepare-new-${projectId}`} checked={Boolean(shown.prepare?.for_new)} disabled={Boolean(busy) || !kept}
            onCheckedChange={(on) => void act("prepare-new", (of) => setCommands(of, on ? { prepare: kept, prepare_new: true } : { prepare_new: false }))} />
        </SettingsRow>
      </SettingsSection>
      {error && !draft ? <p role="alert" className="py-3 text-[var(--accent-orange)]">{error}</p> : null}
    </>
  );
}
