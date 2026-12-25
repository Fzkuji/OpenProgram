"use client";
import { useState, type ReactNode, type MouseEvent } from "react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MoreHorizontal } from "lucide-react";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";
import { useSimpleView } from "@/lib/interface-view/store";
import { pinnedProjectIds, setProjectPinned, useRecentsView, setRecentsView } from "@/lib/prefs/recents-view";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { ProjectEditor, type EditableProject } from "./project-editor";
import { useSidebarMenu } from "../use-sidebar-menu";

import { SIDEBAR_ROW_ACTION_ICON, sidebarProjectActionClass } from "../nav-classes";
import { SectionHeader } from "../sessions/section-header";
import { HEADER_ACTION_BUTTON } from "../sessions/activity-header";
import { Input } from "@/components/ui/input";
import styles from "./project-settings.module.css";

import { wsRequest } from "@/lib/net/ws/ws-request";
import { ProjectOperationDialog, type ProjectOperation } from "./project-operation-dialog";
import { EditorDropdownItem } from "@/components/files/open-in-editor";
import { LOCAL_ID, projectFolderHere, useMachines } from "@/lib/machines/store";
import { generateProjectLogo, useProjectLogoCapabilities } from "@/lib/projects/project-logo";

const item = itemCls(false) + " " + MENU_ITEM_STATES;
export function ProjectMenu({project, children, onOpen, onOpenBoard, onNewSession, onSaved}: {
  project: EditableProject;
  /** `open` is whether the menu is open, for the row's own marks. */
  children: (trigger: ReactNode, open: boolean) => ReactNode;
  onOpen: () => void; onOpenBoard?: () => void; onNewSession: () => void; onSaved: (project:EditableProject) => void;
}) {
  const { text } = useTranslation();
  const simple = useSimpleView();
  const view = useRecentsView();
  const menu = useSidebarMenu();
  const open = menu.open;
  const [editing,setEditing] = useState(false);
  const [addingSection,setAddingSection] = useState(false);
  const [operation,setOperation] = useState<ProjectOperation|null>(null);
  const [generatingLogo, setGeneratingLogo] = useState(false);
  const [error,setError] = useState("");
  const { capabilities: logoCaps } = useProjectLogoCapabilities({ deferred: true });
  const isRemote = Boolean(project.machine_id && project.machine_id !== LOCAL_ID);
  const canGenerateLogo = logoCaps.available && !project.is_default && !isRemote;
  const pinned = pinnedProjectIds(view, project.is_default ? project.id : null).includes(project.id);
  // The file manager and git worktrees work on this computer's folders only:
  // a project on an SSH host does not offer them.
  const folderHere = projectFolderHere(project, useMachines((s) => s.items));
  function selectSection(section: string) {
    setRecentsView({ projectSections: {...view.projectSections,[project.id]:section} });
  }
  const generateLogo = async () => {
    if (generatingLogo) return;
    setError("");
    setGeneratingLogo(true);
    try {
      const reply = await generateProjectLogo(project.id);
      onSaved({
        ...project,
        ...(reply.project ?? {}),
        logo_url: reply.logo_url ?? reply.project?.logo_url ?? project.logo_url,
        logo_version: reply.logo_version ?? reply.project?.logo_version ?? project.logo_version,
      });
      window.dispatchEvent(new Event("project-changed"));
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setGeneratingLogo(false);
    }
  };
  const revealFolder = async()=>{setError("");try{const result=await wsRequest<{ok?:boolean;error?:string}>("project_file_reveal",{project_id:project.id,path:""},"project_file_reveal_result");if(!result?.ok)throw new Error(result?.error||text("Could not reveal folder", "无法显示文件夹"));}catch(err){setError(String(err instanceof Error?err.message:err));}};
  function togglePin() {
    setProjectPinned(project.id, !pinned, !!project.is_default);
  }
  function showMenu(event: MouseEvent<HTMLElement>) {
    const logoLabel = project.logo_url
      ? text("Regenerate flat logo", "重新生成 Logo")
      : text("Generate flat logo", "AI 生成 Logo");
    menu.show(event, [
      { id: "new-chat", label: text("New chat", "新会话"), onSelect: onNewSession },
      { id: "open", label: text("Open project", "打开项目"), onSelect: onOpen },
      ...(onOpenBoard ? [{ id: "board", label: text("Open board", "打开看板"), onSelect: onOpenBoard }] : []),
      { id: "pin", label: pinned ? text("Unpin", "取消置顶") : text("Pin", "置顶"), onSelect: togglePin },
      { id: "edit", label: text("Edit project", "编辑项目"), onSelect: () => setEditing(true) },
      ...(canGenerateLogo ? [{ id: "generate-logo", label: generatingLogo ? text("Generating logo…", "生成 Logo 中…") : logoLabel, onSelect: () => { void generateLogo(); } }] : []),
      { id: "section", label: text("Section", "分区"), separatorBefore: true, children: [
        ...["", ...view.projectSectionNames].map((section, index) => ({ id: `section:${index}`, label: section || text("Projects", "项目"), checked: (view.projectSections[project.id] || "") === section, onSelect: () => selectSection(section) })),
        { id: "new-section", label: text("New section…", "新建分区…"), separatorBefore: true, onSelect: () => setAddingSection(true) },
      ] },
      ...(folderHere ? [
        { id: "reveal", label: text("Reveal in file manager", "在文件管理器中显示"), separatorBefore: true, onSelect: revealFolder },
        ...(simple ? [] : [{ id: "worktree", label: text("Create permanent worktree", "创建持久 worktree"), onSelect: () => setOperation("create_project_worktree") }]),
      ] : []),
      { id: "archive", label: text("Archive chats", "归档聊天"), separatorBefore: !folderHere, onSelect: () => setOperation("archive_project_chats") },
      ...(!project.is_default ? [{ id: "remove", label: text("Remove project", "移除项目"), onSelect: () => setOperation("remove_project") }] : []),
    ]);
  }
  return <>
    <DropdownMenu open={open && !menu.native} onOpenChange={menu.onOpenChange}>
      <div onContextMenu={showMenu} data-menu-host="" className="relative">
        <DropdownMenuTrigger asChild><span aria-hidden="true" className="pointer-events-none absolute size-0" style={menu.at} /></DropdownMenuTrigger>
        {children(<button data-state={open ? "open" : "closed"} aria-haspopup="menu" aria-expanded={open} data-active={editing || addingSection || operation !== null} type="button" aria-label={text(`Options for ${project.name}`, `${project.name} 的选项`)} onPointerDown={event=>event.stopPropagation()} onClick={event=>{event.stopPropagation();if(open)menu.close();else showMenu(event);}} className={styles.trigger+" "+sidebarProjectActionClass+" text-text-muted opacity-0 group-hover:opacity-100 group-data-[key-focus]:opacity-100 focus:opacity-100"}><MoreHorizontal size={SIDEBAR_ROW_ACTION_ICON}/></button>, open)}
      </div>
      <DropdownMenuContent side="bottom" align="start" sideOffset={4} onCloseAutoFocus={event=>event.preventDefault()} className={MENU_PANEL+" "+styles.menu+" min-w-[220px]"}>
        <DropdownMenuItem className={item} onSelect={onNewSession}><MenuRow glyph="pen-new-square" label={text("New chat", "新会话")}/></DropdownMenuItem>
        <DropdownMenuItem className={item} onSelect={onOpen}><MenuRow glyph="folder-open" iconClassName="text-[var(--folder-color)]" label={text("Open project", "打开项目")}/></DropdownMenuItem>
        {onOpenBoard&&<DropdownMenuItem className={item} onSelect={onOpenBoard}><MenuRow glyph="checklist" label={text("Open board", "打开看板")}/></DropdownMenuItem>}
        <DropdownMenuItem className={item} onSelect={togglePin}><MenuRow glyph="pin" label={pinned?text("Unpin", "取消置顶"):text("Pin", "置顶")}/></DropdownMenuItem>
        <DropdownMenuItem className={item} onSelect={()=>setEditing(true)}><MenuRow glyph="pen" label={text("Edit project", "编辑项目")}/></DropdownMenuItem>
        {canGenerateLogo && (
          <DropdownMenuItem className={item} disabled={generatingLogo} onSelect={()=>{ void generateLogo(); }}>
            <MenuRow
              glyph="stars"
              label={generatingLogo
                ? text("Generating logo…", "生成 Logo 中…")
                : project.logo_url
                  ? text("Regenerate flat logo", "重新生成 Logo")
                  : text("Generate flat logo", "AI 生成 Logo")}
            />
          </DropdownMenuItem>
        )}
        <DropdownMenuSeparator className={MENU_SEPARATOR}/>
        <DropdownMenuSub><DropdownMenuSubTrigger className={item}><MenuRow glyph="layers" label={text("Section", "分区")} submenu/></DropdownMenuSubTrigger><DropdownMenuSubContent sideOffset={8} alignOffset={-4} className={MENU_PANEL+" "+styles.menu+" min-w-[180px]"}>
          {["",...view.projectSectionNames].map(section=><DropdownMenuItem key={section} className={item} onSelect={()=>selectSection(section)}><MenuRow glyph="layers" label={section||text("Projects", "项目")} checked={(view.projectSections[project.id]||"")===section}/></DropdownMenuItem>)}
          <DropdownMenuSeparator className={MENU_SEPARATOR}/>
          <DropdownMenuItem className={item} onSelect={()=>setAddingSection(true)}><MenuRow glyph="add-circle" label={text("New section…", "新建分区…")}/></DropdownMenuItem>
        </DropdownMenuSubContent></DropdownMenuSub>
        <DropdownMenuSeparator className={MENU_SEPARATOR}/>
        {folderHere&&<DropdownMenuItem className={item} onSelect={revealFolder}><MenuRow glyph="folder-path-connect" label={text("Reveal in file manager", "在文件管理器中显示")}/></DropdownMenuItem>}
        {folderHere&&project.path&&<EditorDropdownItem path={project.path} folder/>}
        {folderHere&&!simple&&<DropdownMenuItem className={item} onSelect={()=>setOperation("create_project_worktree")}><MenuRow glyph="git-branch" label={text("Create permanent worktree", "创建持久 worktree")}/></DropdownMenuItem>}
        <DropdownMenuItem className={item} onSelect={()=>setOperation("archive_project_chats")}><MenuRow glyph="archive" label={text("Archive chats", "归档聊天")}/></DropdownMenuItem>
        {!project.is_default&&<DropdownMenuItem className={item} onSelect={()=>setOperation("remove_project")}><MenuRow glyph="close-circle" label={text("Remove project", "移除项目")}/></DropdownMenuItem>}
      </DropdownMenuContent>
    </DropdownMenu>
    {operation&&<ProjectOperationDialog project={project} operation={operation} onClose={()=>setOperation(null)} onSaved={onSaved}/>}
    {error&&<Dialog open onOpenChange={open=>{if(!open)setError("");}}><DialogContent className={`${styles.dialog} overflow-y-auto`}><DialogHeader><DialogTitle>{text("Project action failed", "项目操作失败")}</DialogTitle><DialogDescription>{error}</DialogDescription></DialogHeader><DialogFooter showCloseButton/></DialogContent></Dialog>}
    {addingSection&&<SectionNameDialog onClose={()=>setAddingSection(false)} onSave={name=>setRecentsView({projectSectionNames:[...view.projectSectionNames,name],projectSections:{...view.projectSections,[project.id]:name}})}/>}
    {editing&&<ProjectEditor project={project} onClose={()=>setEditing(false)} onSaved={onSaved}/>}
  </>;
}

export function ProjectSectionHeading({ section, collapsed, onToggle, actions }: {
  section: string; collapsed: boolean; onToggle: () => void; actions?: ReactNode;
}) {
  const {text} = useTranslation();
  const view = useRecentsView();
  const [renaming,setRenaming] = useState(false);
  const custom = section !== "" && section !== "__pinned__";
  const title = section === "__pinned__" ? text("Pinned", "置顶") : section || text("Projects", "项目");
  return <><SectionHeader name={title} collapsible collapsed={collapsed} onToggle={onToggle} actions={<>
    {actions}
    {custom && <DropdownMenu><DropdownMenuTrigger asChild><button type="button" className={HEADER_ACTION_BUTTON + " text-text-muted hover:text-text-primary"} data-tip={text("Section options", "分区选项")} aria-label={text(`Options for section ${section}`, `分区 ${section} 的选项`)}><MoreHorizontal size={16} aria-hidden="true"/></button></DropdownMenuTrigger>
      <DropdownMenuContent className={MENU_PANEL+" "+styles.menu+" min-w-[180px]"}>
        <DropdownMenuItem className={item} onSelect={()=>setRenaming(true)}><MenuRow glyph="pen" label={text("Rename section", "重命名分区")}/></DropdownMenuItem>
        <DropdownMenuItem className={item} onSelect={()=>setRecentsView({projectSectionNames:view.projectSectionNames.filter(value=>value!==section),projectSections:Object.fromEntries(Object.entries(view.projectSections).filter(([,value])=>value!==section))})}><MenuRow glyph="close-circle" label={text("Remove section", "移除分区")}/></DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>}
  </>}/>
  {renaming&&<SectionNameDialog initialName={section} onClose={()=>setRenaming(false)} onSave={name=>setRecentsView({projectSectionNames:view.projectSectionNames.map(value=>value===section?name:value),projectSections:Object.fromEntries(Object.entries(view.projectSections).map(([id,value])=>[id,value===section?name:value]))})}/>}
  </>;
}


function SectionNameDialog({initialName="",onSave,onClose}:{initialName?:string;onSave:(name:string)=>void;onClose:()=>void}) {
  const {text} = useTranslation();
  const view = useRecentsView();
  const [name,setName] = useState(initialName);
  const [error,setError] = useState("");
  return <Dialog open onOpenChange={open=>{if(!open)onClose();}}><DialogContent className={`${styles.dialog} overflow-y-auto`}>
    <DialogHeader><DialogTitle>{initialName?text("Rename section", "重命名分区"):text("New section", "新建分区")}</DialogTitle>
    <DialogDescription>{text("Organize projects under a named section.", "使用命名分区整理项目。")}</DialogDescription></DialogHeader>
    <form className="grid gap-3" onSubmit={event=>{event.preventDefault();const value=name.trim();if(!value||value==="__pinned__"||(value!==initialName&&view.projectSectionNames.includes(value))){setError(text("Choose a unique section name.", "请输入不重复的分区名称。"));return;}try{onSave(value);onClose();}catch{setError(text("Could not save this section.", "无法保存分区。"));}}}>
      <label className="grid gap-1 text-fs-base">{text("Section name", "分区名称")}<Input value={name} maxLength={80} onChange={event=>setName(event.target.value)} className={styles.field} required/></label>
      {error&&<p role="alert" className="text-fs-base text-destructive">{error}</p>}
      <DialogFooter><Button type="button" variant="elevated" onClick={onClose}>{text("Cancel", "取消")}</Button><Button type="submit">{text("Save", "保存")}</Button></DialogFooter>
    </form>
  </DialogContent></Dialog>;
}
