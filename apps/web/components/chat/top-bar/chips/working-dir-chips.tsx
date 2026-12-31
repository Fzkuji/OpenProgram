"use client";

/**
 * WorkingDirChips — claude.ai-style chips for the session's additional
 * working directories, rendered in the composer's envChips row right of
 * <ProjectBadge />. One folder pill per directory (folder icon + basename,
 * ✕ remove on hover, then the git segment when it is in a checkout) plus a trailing icon-only "add" chip that opens a picker menu:
 * recent projects (one click adds that project's path as a working dir)
 * plus a "Choose folder…" row that pops the OS-native directory chooser
 * via POST /api/pick-folder.
 *
 * Persistence follows the working-dir contract: optimistic store write
 * first (instant UI); real sessions then send `set_working_dirs` whose
 * `working_dirs` broadcast is authoritative. Drafts only write the
 * store — the first chat frame carries the list (send-chat-message.ts).
 */
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { shallow } from "zustand/shallow";
import { SolarIcon } from "@/components/solar-icons";

import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useFolderPickerOn } from "@/components/machines/open-folder-on";
import { findMachine, machineKeepsFiles, projectFolderHere, projectMachineId, useMachines } from "@/lib/machines/store";
import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { useSimpleView } from "@/lib/interface-view/store";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { onReconnected } from "@/lib/net/ws/changes";
import { forgetProjectLists, listSessionProjects, peekSessionProjects, subscribeSessionProjects } from "@/lib/projects/list-projects";
import { useBoundChat } from "../bound-chat";
import { GROUP_LABEL, MENU_NOTE, MENU_NOTE_ERROR, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { activateOnKey, cn } from "@/lib/utils";
import { buttonVariants } from "@/components/ui/button";
import type { Project, ProjectBadge } from "../menus/project-menu";
import { GitChip } from "./git-chip";
import { FOLDER_PILL } from "./folder-pill";
import { folderName } from "@/lib/files/prose-file-paths";
import { FolderEditorMenu } from "@/components/files/open-in-editor";

/** Stable empty list so the zustand selector doesn't churn renders. */
const NO_WORKING_DIRS: string[] = [];
const NO_PROJECTS: Project[] = [];

/** Last path segment for the chip label; full path lives in `title`. */
function baseName(path: string): string {
  return folderName(path) || path;
}

interface ProjectListing {
  projects: Project[];
  current_project_id: string | null;
  session_id: string | null;
}

function projectFor(listing: ProjectListing | null, pending?: string | null) {
  const id = pending ?? listing?.current_project_id ?? null;
  const project = listing?.projects.find((item) => id == null ? item.is_default : item.id === id);
  return { project, id: project?.id ?? id, machine: project ? projectMachineId(project) : null };
}

const AddWorkingDirPopover = memo(function AddWorkingDirPopover({
  open,
  onOpenChange,
  recent,
  pickerError,
  onAddRecent,
  onChooseFolder,
}: {
  open: boolean;
  onOpenChange: (next: boolean) => void;
  recent: Project[];
  pickerError: string | null;
  onAddRecent: (path: string) => void;
  onChooseFolder: () => void;
}) {
  const { text } = useTranslation();
  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <HoverTip
        label={
          <TipBody
            title={text("Add working folder", "添加工作目录")}
            detail={text("Give the agent another folder to work in", "让 agent 在另一个目录里工作")}
          />
        }
      >
        <PopoverTrigger asChild>
          <button
            type="button"
            className={`${cn(buttonVariants({ variant: "elevated", size: "icon-sm" }))} runtime-badge workdir-badge workdir-add-badge`}
            aria-label={text("Add working folder", "添加工作目录")}
          >
            <SolarIcon name="add-folder" size={16} fit="fill" className="workdir-icon" />
          </button>
        </PopoverTrigger>
      </HoverTip>
      <PopoverContent
        side="top"
        align="start"
        sideOffset={10}
        className="w-auto border-0 bg-transparent p-0 shadow-none"
      >
        <div className={MENU_PANEL}>
          {recent.length > 0 ? (
            <>
              <div className={GROUP_LABEL}>{text("Recent", "最近")}</div>
              {recent.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  className={cn(itemCls(false), "w-full border-0 bg-transparent text-left")}
                  data-tip={p.path}
                  onClick={() => onAddRecent(p.path)}
                >
                  <span className="min-w-0 flex-1 truncate">{p.name}</span>
                </button>
              ))}
              <div className={MENU_SEPARATOR} />
            </>
          ) : null}
          <button
            type="button"
            className={cn(itemCls(false), "w-full border-0 bg-transparent text-left")}
            onClick={onChooseFolder}
          >
            <SolarIcon name="folder-with-files" size={16} fit="fill" className="opacity-70" />
            <span className="flex-1">
              {text("Choose folder…", "选择文件夹…")}
            </span>
          </button>
          {pickerError ? (
            <div className={cn(MENU_NOTE, MENU_NOTE_ERROR, "pt-1")} role="alert">
              {pickerError}
            </div>
          ) : null}
        </div>
      </PopoverContent>
    </Popover>
  );
});

export function WorkingDirChips({ mainFolder: MainFolder }: { mainFolder?: typeof ProjectBadge }) {
  const { text } = useTranslation();
  const { sessionId, chatKey: activeChatKey } = useBoundChat();
  const pendingProjectId = useSessionStore((s) =>
    activeChatKey ? s.pendingProjectsByChat[activeChatKey] ?? null : null,
  );
  const workingDirsKey = sessionId ?? activeChatKey;
  // A session read can return the same ordered paths in a fresh array.
  // Keep undefined distinct from []: only the former inherits the project.
  const explicitWorkingDirs = useSessionStore(
    (s) => workingDirsKey ? s.additionalWorkingDirsBySession[workingDirsKey] : undefined,
    shallow,
  );
  const setAdditionalWorkingDirs = useSessionStore(
    (s) => s.setAdditionalWorkingDirs,
  );
  const [open, setOpen] = useState(false);
  const subscribe = useCallback((notify: () => void) => subscribeSessionProjects(sessionId, notify), [sessionId]);
  const snapshot = () => peekSessionProjects<ProjectListing>(sessionId);
  const listing = useSyncExternalStore(subscribe, snapshot, snapshot);
  const projects = listing?.projects ?? NO_PROJECTS;
  const { project: selectedProject, id: effectiveProjectId, machine: projectMachine } =
    projectFor(listing, !sessionId ? pendingProjectId : null);
  const workingDirs = explicitWorkingDirs ?? selectedProject?.source_folders ?? NO_WORKING_DIRS;
  const refreshGeneration = useRef(0);
  const [pickerError, setPickerError] = useState<string | null>(null);
  // Working folders are on the project's machine: an SSH host's are chosen
  // there, and the git there reads them for their git pill.
  const { pickFolder, dialogs: folderPickerDialog } = useFolderPickerOn(projectMachine);
  const folderHere = useMachines((s) => !!selectedProject && projectFolderHere(selectedProject, s.items));
  const gitMachine = useMachines((s) =>
    !folderHere && projectMachine && machineKeepsFiles(findMachine(s.items, projectMachine)) ? projectMachine : undefined);

  // Delayed choices and Git callbacks must still belong to this binding.
  // Keep the latest inherited folders independently of the binding identity.
  const binding = useMemo(() => ({ workingDirsKey, sessionId, effectiveProjectId, projectMachine }),
    [workingDirsKey, sessionId, effectiveProjectId, projectMachine]);
  const activeBinding = useRef<typeof binding | null>(null);
  useLayoutEffect(() => {
    const committed = activeBinding;
    committed.current = binding;
    return () => { committed.current = null; };
  }, [binding]);

  // Apply to the latest list for this pane. A Git command or a native
  // picker can finish after another folder has already changed.
  const updateWorkingDirs = useCallback((update: (paths: string[]) => string[]) => {
    if (activeBinding.current !== binding || !binding.workingDirsKey) return;
    const { workingDirsKey, sessionId } = binding;
    // A peer's answer can arrive before React commits this pane's next
    // render. Check the shared snapshot at the point of the write.
    const store = useSessionStore.getState();
    const listing = peekSessionProjects<ProjectListing>(sessionId);
    const latest = projectFor(listing, !sessionId ? store.pendingProjectsByChat[workingDirsKey] : null);
    if (latest.id !== binding.effectiveProjectId || latest.machine !== binding.projectMachine) return;
    const current = store.additionalWorkingDirsBySession[workingDirsKey]
      ?? latest.project?.source_folders ?? NO_WORKING_DIRS;
    const dirs = update(current);
    if (shallow(dirs, current)) return;
    setAdditionalWorkingDirs(workingDirsKey, dirs);
    if (sessionId) {
      void wsRequest(
        "set_working_dirs",
        { session_id: sessionId, dirs },
        "working_dirs",
        (d) => (d as { session_id?: string }).session_id === sessionId,
      );
    }
  }, [binding, setAdditionalWorkingDirs]);

  const addFolder = useCallback((path: string) => {
    updateWorkingDirs((dirs) => dirs.includes(path) ? dirs : [...dirs, path]);
  }, [updateWorkingDirs]);

  const refresh = useCallback(async () => {
    const generation = ++refreshGeneration.current;
    let data = await listSessionProjects<ProjectListing>(sessionId);
    if (generation !== refreshGeneration.current || !Array.isArray(data?.projects)) return;
    // Reconcile a missing draft choice only against an uncached successful
    // listing so a cached or pre-creation list cannot discard a newly created
    // project before projects_changed arrives.
    if (!sessionId && activeChatKey && pendingProjectId && !data.projects.some((p) => p.id === pendingProjectId)) {
      forgetProjectLists();
      data = await listSessionProjects<ProjectListing>(sessionId);
      if (generation !== refreshGeneration.current || !Array.isArray(data?.projects)) return;
      if (!data.projects.some((p) => p.id === pendingProjectId)) {
        const store = useSessionStore.getState();
        if (store.pendingProjectsByChat[activeChatKey] === pendingProjectId) store.takePendingProject(activeChatKey);
      }
    }
  }, [sessionId, activeChatKey, pendingProjectId]);

  useEffect(() => {
    if (open) void refresh();
  }, [open, refresh]);

  useEffect(() => {
    const refreshes = refreshGeneration;
    const changed = () => void refresh();
    const offOpen = onReconnected(changed);
    changed();
    window.addEventListener("project-changed", changed);
    return () => {
      ++refreshes.current;
      offOpen();
      window.removeEventListener("project-changed", changed);
    };
  }, [refresh]);

  // Mirror ProjectBadge: only one topbar dropdown open at a time.
  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);

  const onOpenChange = useCallback((next: boolean) => {
    if (next) {
      window.dispatchEvent(new Event("topbar-close-menus"));
    }
    setOpen(next);
  }, []);

  // Invalidate the pending native dialog on every rebind, including
  // A → B → A, and on unmount. A late failure cannot reopen a new pane.
  const pendingChoice = useRef<symbol | null>(null);
  useLayoutEffect(() => () => {
    pendingChoice.current = null;
  }, [binding]);

  const chooseFolder = useCallback(async () => {
    if (!projectMachine) {
      setPickerError(text("Project unavailable. Try again.", "项目暂不可用，请重试。"));
      void refresh();
      return;
    }
    const choice = Symbol();
    pendingChoice.current = choice;
    setOpen(false);
    setPickerError(null);
    try {
      const path = await pickFolder();
      if (choice === pendingChoice.current && path) addFolder(path);
    } catch (error) {
      if (choice !== pendingChoice.current) return;
      const detail = error instanceof Error ? error.message : String(error);
      setPickerError(text(`Couldn't choose a folder: ${detail}`, `无法选择文件夹：${detail}`));
      setOpen(true);
    }
  }, [addFolder, pickFolder, projectMachine, refresh, text, setPickerError]);

  const onAddRecent = useCallback((path: string) => {
    addFolder(path);
    setOpen(false);
  }, [addFolder]);

  // 未绑定项目的会话 current_project_id 为 null，但它实际生效的是默认
  // 项目（chip 显示的就是它）——回落到 is_default，别让"当前项目"混进
  // 最近列表。
  const currentProjectPath = selectedProject?.path ?? null;
  const recent = open && projectMachine
    ? projects.filter(
        (p) =>
          p.path &&
          projectMachineId(p) === projectMachine &&
          !workingDirs.includes(p.path) &&
          p.path !== currentProjectPath,
      )
    : NO_PROJECTS;

  return (
    <>
      {MainFolder ? (
        <MainFolder
          project={selectedProject}
          sessionId={sessionId}
          chatKey={activeChatKey}
          folderHere={folderHere}
          gitMachine={gitMachine}
          onAddFolder={addFolder}
        />
      ) : null}
      {workingDirs.map((dir, index) => (
        <WorkingDirPill
          key={dir}
          dir={dir}
          index={index}
          folderHere={folderHere}
          gitMachine={gitMachine}
          updateWorkingDirs={updateWorkingDirs}
        />
      ))}
      <AddWorkingDirPopover
        open={open}
        onOpenChange={onOpenChange}
        recent={recent}
        pickerError={pickerError}
        onAddRecent={onAddRecent}
        onChooseFolder={chooseFolder}
      />
      {folderPickerDialog}
    </>
  );
}

const WorkingDirPill = memo(function WorkingDirPill({
  dir,
  index,
  folderHere,
  gitMachine,
  updateWorkingDirs,
}: {
  dir: string;
  index: number;
  folderHere: boolean;
  gitMachine: string | undefined;
  updateWorkingDirs: (update: (dirs: string[]) => string[]) => void;
}) {
  const { text } = useTranslation();
  const simple = useSimpleView();
  const remove = () => updateWorkingDirs((dirs) => dirs.filter((d) => d !== dir));
  return (
    <FolderEditorMenu path={folderHere ? dir : null}>
    <span className={`${FOLDER_PILL} runtime-badge workdir-badge`} data-path={dir}>
      <span className="folder-pill-seg">
        <HoverTip
          label={
            <TipBody
              title={text(`Working folder: ${baseName(dir)}`, `工作目录：${baseName(dir)}`)}
              detail={<>{dir}<br />{text("The agent can read and edit files here", "agent 可以读写这里的文件")}</>}
            />
          }
        >
          <span className="folder-pill-name">
            <SolarIcon name="folder-with-files" size={16} fit="fill" className="workdir-icon" />
            <span className="badge-short">{baseName(dir)}</span>
          </span>
        </HoverTip>
        {/* ✕ appears on hover / keyboard focus only; it takes no width otherwise. */}
        <HoverTip
          label={
            <TipBody
              title={text("Remove from this conversation", "从本对话移除")}
              detail={text("Files on disk stay untouched", "磁盘上的文件不受影响")}
            />
          }
        >
          <span
            role="button"
            tabIndex={0}
            aria-label={text("Remove folder", "移除文件夹")}
            className="workdir-remove"
            onClick={remove}
            onKeyDown={activateOnKey(remove)}
          >
            <SolarIcon name="close-circle" size={14} />
          </span>
        </HoverTip>
      </span>
      <GitChip
        path={!simple && (folderHere || gitMachine) ? dir : null}
        machineId={gitMachine}
        order={index + 1}
        onUseFolder={(next) => updateWorkingDirs((dirs) => dirs.map((d) => (d === dir ? next : d)))}
      />
    </span>
    </FolderEditorMenu>
  );
});
