"use client";
import { useEffect, useState } from "react";
import { Input } from "@/components/ui/input";
import { useFolderPicker } from "@/components/ui/folder-picker";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import styles from "./project-settings.module.css";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { wsFire, wsListen, wsRequest } from "@/lib/net/ws/ws-request";
import { useTranslation } from "@/lib/i18n";
import type { EditableProject } from "./project-editor";
export type ProjectOperation = "remove_project" | "archive_project_chats" | "create_project_worktree";
export function ProjectOperationDialog({project,operation,onClose,onSaved}:{project:EditableProject;operation:ProjectOperation;onClose:()=>void;onSaved:(project:EditableProject)=>void}) {
  const {text}=useTranslation();
  const [path,setPath]=useState("");
  const [branch,setBranch]=useState("");
  const [archiveScope,setArchiveScope]=useState<"all"|"7"|"30"|"90">("all");
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState("");
  const [stage,setStage]=useState<{stage:string;percent:number|null}|null>(null);
  const [stopping,setStopping]=useState(false);
  const { pickFolder, folderPickerDialog } = useFolderPicker();
  const worktree=operation==="create_project_worktree";
  // A long checkout on a large repository reports its stage and can be stopped.
  useEffect(()=>{
    if(!worktree||!busy)return;
    return wsListen<{project_id:string;stage:string;percent:number|null}>("create_project_worktree_progress",data=>{
      if(data?.project_id===project.id)setStage({stage:data.stage,percent:typeof data.percent==="number"?data.percent:null});
    });
  },[worktree,busy,project.id]);
  const stageText=stage?.stage==="branch"?text("Creating the branch", "正在创建分支")
    :stage?.stage==="checkout"?text(`Checking out files${stage.percent!==null?` · ${stage.percent}%`:""}`, `正在检出文件${stage.percent!==null?` · ${stage.percent}%`:""}`)
      :stage?.stage==="open"?text("Opening the project", "正在打开项目"):text("Starting", "正在开始");
  const stop=()=>{setStopping(true);wsFire("cancel_project_worktree",{project_id:project.id});};
  const title=worktree?text("Create permanent worktree", "创建持久 worktree"):operation==="remove_project"?text("Remove project", "移除项目"):text("Archive chats", "归档聊天");
  const description = worktree
    ? text("Create a new branch from the project's current commit in a separate folder. Uncommitted changes stay in the original folder.", "从项目当前提交创建新分支，使用独立文件夹。未提交的改动保留在原文件夹。")
    : operation==="remove_project"
      ? text("Hide this project from the sidebar. Files and chats are preserved. Restore it from Projects or reopen its folder.", "从侧边栏隐藏该项目，保留文件和聊天。可从项目页面恢复，或重新打开其文件夹。")
      : archiveScope === "all"
        ? text("Archive all unarchived chats in this project. They remain available under the Archived filter, where you can unarchive them.", "归档该项目的所有未归档聊天。可在“已归档”筛选中查看并取消归档。")
        : text(`Archive chats inactive for ${archiveScope}+ days in this project. They remain available under the Archived filter, where you can unarchive them.`, `归档该项目超过 ${archiveScope} 天无活动的聊天。可在“已归档”筛选中查看并取消归档。`);
  return <><Dialog open onOpenChange={open=>{if(!open&&!busy)onClose();}}><DialogContent className={`${styles.dialog} overflow-y-auto`}>
    <DialogHeader><DialogTitle>{title}</DialogTitle>
    <DialogDescription>{description}</DialogDescription></DialogHeader>
    <form className="grid gap-3" onSubmit={async event=>{event.preventDefault();setBusy(true);setError("");setStage(null);setStopping(false);try {
      const payload:Record<string,unknown>={project_id:project.id,...(worktree?{path:path.trim(),branch:branch.trim()}:{})};
      if(operation==="archive_project_chats"&&archiveScope!=="all"){payload.older_than_days=Number(archiveScope);}
      const result=await wsRequest<{ok:boolean;project_id:string;project?:EditableProject;error?:string;stopped?:boolean}>(operation,payload,operation+"_result",data=>data.project_id===project.id,worktree?3600000:130000);
      if(result?.stopped){setError(text("Stopped. The folder and branch were removed.", "已停止，文件夹和分支已删除。"));return;}
      if(!result?.ok)throw new Error(result?.error||text("No confirmation received. Retry to check the operation.", "未收到确认，请重试以核实操作。"));
      if(result.project?.id===project.id)onSaved(result.project);
      window.dispatchEvent(new Event("project-changed"));onClose();
    }catch(err){setError(err instanceof Error?err.message:String(err));}finally{setBusy(false);}}}>
      {operation==="archive_project_chats"&&(
        <ToggleGroup
          type="single"
          variant="segmented"
          size="sm"
          value={archiveScope}
          disabled={busy}
          onValueChange={(value) => { if (value) setArchiveScope(value as "all" | "7" | "30" | "90"); }}
          aria-label={text("Archive scope", "归档范围")}
          className="max-w-full overflow-x-auto"
        >
          <ToggleGroupItem value="all">{text("All unarchived", "全部未归档")}</ToggleGroupItem>
          <ToggleGroupItem value="7">{text("7+ days", "7 天以上")}</ToggleGroupItem>
          <ToggleGroupItem value="30">{text("30+ days", "30 天以上")}</ToggleGroupItem>
          <ToggleGroupItem value="90">{text("90+ days", "90 天以上")}</ToggleGroupItem>
        </ToggleGroup>
      )}
      {worktree&&<>
        <label className="grid gap-1 text-fs-base">
          {text("New folder (absolute path)", "新文件夹（绝对路径）")}
          <div className="flex items-center gap-2">
            <Input className={`${styles.field} min-w-0 flex-1`} value={path} onChange={e=>setPath(e.target.value)} disabled={busy} required/>
            <Button
              type="button"
              variant="elevated"
              disabled={busy}
              onClick={async () => {
                const picked = await pickFolder(path || project.path);
                if (picked) setPath(picked);
              }}
            >
              {text("Browse…", "浏览…")}
            </Button>
          </div>
        </label>
        <label className="grid gap-1 text-fs-base">{text("New branch", "新分支")}<Input className={styles.field} value={branch} onChange={e=>setBranch(e.target.value)} disabled={busy} required/></label>
      </>}
      {worktree&&busy&&<p role="status" className="text-fs-base text-text-muted">{stopping?text("Stopping…", "正在停止…"):stageText}</p>}
      {error&&<p role="alert" className="text-fs-base text-destructive">{error}</p>}
      <DialogFooter>{worktree&&busy
        ?<Button type="button" variant="elevated" disabled={stopping||stage?.stage!=="checkout"} onClick={stop}>{text("Stop", "停止")}</Button>
        :<Button type="button" variant="elevated" disabled={busy} onClick={onClose}>{text("Cancel", "取消")}</Button>}<Button type="submit" disabled={busy}>{busy?text("Working…", "处理中…"):title}</Button></DialogFooter>
    </form>
  </DialogContent></Dialog>{folderPickerDialog}</>;
}
