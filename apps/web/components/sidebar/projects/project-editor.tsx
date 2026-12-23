"use client";
import { useState } from "react";
import { Folder, FolderPlus, Sparkles, Trash2 } from "lucide-react";
import { cn } from "@/lib/utils";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import styles from "./project-settings.module.css";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter } from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { SimpleSelect } from "@/components/ui/select";
import { useFolderPickerOn } from "@/components/machines/open-folder-on";
import { ProjectIcon } from "@/components/projects/project-icon";
import { LOCAL_ID } from "@/lib/machines/store";
import { useTranslation } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { deleteProjectLogo, generateProjectLogo, useProjectLogoCapabilities } from "@/lib/projects/project-logo";

export interface EditableProject {
  hidden?: boolean; is_default?: boolean; id: string; name: string; path: string; icon?: string; logo_url?: string; logo_version?: string; description?: string; source_folders?: string[];
  /** The machine the folder is on; source folders are chosen there. */
  machine_id?: string;
  /** What the server calls that machine, where Settings does not list it (a peer of the mesh). */
  machine_name?: string;
}
const inputClass = styles.field;
const icons = ["", "📁", "💻", "🔬", "📚", "🎮", "🧪", "📊", "🎨", "🌐", "⭐", "📝"];

export function ProjectEditor({ project, onClose, onSaved }: {
  project: EditableProject; onClose: () => void; onSaved: (project: EditableProject) => void;
}) {
  const { text } = useTranslation();
  const [name, setName] = useState(project.name);
  const [icon, setIcon] = useState(project.icon ?? "");
  const [logoUrl, setLogoUrl] = useState(project.logo_url ?? "");
  const [logoVersion, setLogoVersion] = useState(project.logo_version ?? "");
  const [removeLogoOnSave, setRemoveLogoOnSave] = useState(false);
  const [logoHint, setLogoHint] = useState("");
  const [selectedModel, setSelectedModel] = useState("");
  const [generatingLogo, setGeneratingLogo] = useState(false);
  const [description, setDescription] = useState(project.description ?? "");
  const [folders, setFolders] = useState(project.source_folders ?? []);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const { capabilities: logoCaps } = useProjectLogoCapabilities();
  const isRemote = Boolean(project.machine_id && project.machine_id !== LOCAL_ID);
  const canGenerateLogo = logoCaps.available && !project.is_default && !isRemote;
  const activeModel = selectedModel || logoCaps.default_model || logoCaps.models[0]?.id || "";
  const { pickFolder, dialogs, dialogOpen: manualOpen } = useFolderPickerOn(project.is_default ? null : project.machine_id);
  const busy = saving || generatingLogo;

  async function handleGenerateLogo() {
    setError("");
    setGeneratingLogo(true);
    try {
      const reply = await generateProjectLogo(project.id, {
        model: activeModel || undefined,
        hint: logoHint.trim() || undefined,
      });
      const nextUrl = reply.logo_url ?? reply.project?.logo_url ?? "";
      const nextVersion = reply.logo_version ?? reply.project?.logo_version ?? "";
      setLogoUrl(nextUrl);
      setLogoVersion(nextVersion);
      setRemoveLogoOnSave(false);
      onSaved({
        ...project,
        ...(reply.project ?? {}),
        logo_url: nextUrl,
        logo_version: nextVersion,
      });
      window.dispatchEvent(new Event("project-changed"));
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setGeneratingLogo(false);
    }
  }

  async function handleDeleteLogo() {
    setError("");
    setGeneratingLogo(true);
    try {
      const reply = await deleteProjectLogo(project.id);
      setLogoUrl("");
      setLogoVersion("");
      setRemoveLogoOnSave(false);
      onSaved({
        ...project,
        ...(reply.project ?? {}),
        logo_url: "",
        logo_version: "",
      });
      window.dispatchEvent(new Event("project-changed"));
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setGeneratingLogo(false);
    }
  }

  async function save(event: React.FormEvent) {
    event.preventDefault(); setError(""); setSaving(true);
    try {
      const result = await wsRequest<{ok:boolean; project?:EditableProject; error?:string}>("update_project", {
        project_id: project.id, patch: {name:name.trim(), icon, description, source_folders:folders},
      }, "project_updated");
      if (!result?.ok || !result.project) throw new Error(result?.error || text("Could not save project", "无法保存项目"));
      let savedProject: EditableProject = {
        ...result.project,
        logo_url: result.project.logo_url ?? logoUrl,
        logo_version: result.project.logo_version ?? logoVersion,
      };
      if (removeLogoOnSave) {
        const cleared = await deleteProjectLogo(project.id);
        savedProject = { ...savedProject, ...(cleared.project ?? {}), logo_url: "", logo_version: "" };
      }
      onSaved(savedProject);
      window.dispatchEvent(new Event("project-changed"));
      onClose();
    } catch (err) { setError(String(err instanceof Error ? err.message : err)); }
    finally { setSaving(false); }
  }
  return <>
    <Dialog open={!manualOpen} onOpenChange={open => { if (!open && !busy && !manualOpen) onClose(); }}>
      <DialogContent className={cn(styles.dialog, "flex flex-col gap-0 overflow-hidden p-0")}>
        <DialogHeader className={styles.heading}>
          <span className={styles.preview} aria-hidden="true">
            <ProjectIcon logoUrl={logoUrl} icon={icon} size={44} radius="lg" fallback={<Folder size={24}/>} />
          </span>
          <div className={styles.headingCopy}><DialogTitle>{text("Edit project", "编辑项目")}</DialogTitle>
          <DialogDescription>{text("Change the display name, icon, and source folders.", "修改显示名称、图标和源文件夹。")}</DialogDescription></div></DialogHeader>
        <form onSubmit={save} className="flex min-h-0 flex-1 flex-col overflow-hidden">
          <div className="grid min-h-0 flex-1 gap-[18px] overflow-y-auto px-4 py-4">
          <label className={styles.label}>{text("Name", "名称")}<Input className={inputClass} value={name} onChange={e=>setName(e.target.value)} maxLength={200} required disabled={busy}/></label>
          <fieldset disabled={busy} className={`${styles.section} grid gap-[10px] min-w-0`}><legend className="text-fs-base">{text("Icon", "图标")}</legend>
            {canGenerateLogo && (
              <div className="grid gap-[8px] rounded-lg bg-bg-secondary p-[10px] shadow-[inset_0_0_0_1px_var(--border)]">
                <div className="flex flex-wrap items-center justify-between gap-[8px]">
                  <span className="text-fs-sm font-medium text-text-primary">
                    {text("AI flat logo", "AI 扁平化 Logo")}
                  </span>
                  <div className="flex flex-wrap items-center gap-[6px]">
                    {logoCaps.models.length > 1 && (
                      <SimpleSelect
                        size="sm"
                        value={activeModel}
                        onValueChange={setSelectedModel}
                        aria-label={text("Image model", "文生图模型")}
                        options={logoCaps.models.map((m) => ({ value: m.id, label: m.name }))}
                      />
                    )}
                    <Button type="button" variant="elevated" size="sm" disabled={busy} onClick={handleGenerateLogo}>
                      <Sparkles size={14} aria-hidden="true" />
                      {generatingLogo
                        ? text("Generating…", "生成中…")
                        : logoUrl
                          ? text("Regenerate logo", "重新生成 Logo")
                          : text("Generate flat logo", "AI 生成 Logo")}
                    </Button>
                    {logoUrl && (
                      <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={handleDeleteLogo}>
                        <Trash2 size={14} aria-hidden="true" />
                        {text("Remove logo", "移除 Logo")}
                      </Button>
                    )}
                  </div>
                </div>
                <Input
                  className={inputClass}
                  value={logoHint}
                  onChange={(e) => setLogoHint(e.target.value)}
                  maxLength={240}
                  placeholder={text("Optional visual hint (e.g. compass, rocket, database)", "可选视觉提示（如指南针、火箭、数据库）")}
                  disabled={busy}
                />
                <p className={styles.hint}>
                  {text("Uses your configured text-to-image model to create a unified flat App Icon.", "使用已配置的文生图大模型生成统一扁平化风格的 App Icon。")}
                </p>
              </div>
            )}
            <div className={styles.iconGrid}>{icons.map(value=><button type="button" key={value} aria-label={value || text("Default folder icon", "默认文件夹图标")} aria-pressed={!logoUrl && icon===value} onClick={()=>{setIcon(value); if(logoUrl){setLogoUrl(""); setRemoveLogoOnSave(true);}}} className={styles.iconOption}>{value || <Folder size={20}/>}</button>)}</div>
            <label className={styles.label}>{text("Custom symbol or emoji", "自定义符号或表情")}<Input className={inputClass} value={icon} onChange={e=>{setIcon(e.target.value); if(logoUrl){setLogoUrl(""); setRemoveLogoOnSave(true);}}} maxLength={32}/></label>
          </fieldset>
          <label className={styles.label}>{text("Description", "说明")}<Textarea className={inputClass} value={description} onChange={e=>setDescription(e.target.value)} maxLength={2000} rows={3} disabled={busy}/></label>
          <fieldset disabled={busy} className={`${styles.section} grid gap-[10px] min-w-0`}><legend className="text-fs-base">{text("Source folders", "源文件夹")}</legend>
            <div className={styles.folder}><Folder size={16}/><div className={styles.folderCopy}>{project.path}<div className={styles.hint}>{text("Main folder", "主文件夹")}</div></div></div>
            {folders.map(folder=><div key={folder} className={styles.folder}><Folder size={16}/><span className={styles.folderCopy}>{folder}</span><Button variant="ghost" size="icon-xs" type="button" aria-label={text(`Remove ${folder}`, `移除 ${folder}`)} onClick={()=>setFolders(items=>items.filter(item=>item!==folder))}>×</Button></div>)}
            <Button type="button" variant="elevated" onClick={async()=>{try { const folder=await pickFolder(project.path); if(folder && folder!==project.path) setFolders(items=>[...new Set([...items,folder])]); } catch(err){setError(String(err));}}}><FolderPlus size={16}/>{text("Add folder", "添加文件夹")}</Button>
            <p className={styles.hint}>{text("Additional folders are defaults for chats without their own folder settings. Removing one here does not delete files.", "额外文件夹用于尚未单独设置目录的会话。从此处移除不会删除文件。")}</p>
          </fieldset>
          {error && <p role="alert" className="text-fs-base text-destructive">{error}</p>}
          </div>
          <DialogFooter className="m-0 shrink-0"><Button type="button" variant="elevated" disabled={busy} onClick={onClose}>{text("Cancel", "取消")}</Button><Button type="submit" disabled={busy || !name.trim()}>{saving ? text("Saving…", "保存中…") : text("Save", "保存")}</Button></DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
    {dialogs}
  </>;
}
