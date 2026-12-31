"use client";

/**
 * Project menu — content of the topbar `<ProjectBadge />` popover.
 *
 * Claude-Code-style project picker whose contents depend on whether the
 * conversation's main directory is still open to choice:
 *
 *   * **Draft session** (no session_id yet) — the folder/project picker
 *     for the currently selected device (chosen first in EnvironmentChip):
 *     lists registered projects on that device, plus a direct "Open folder…"
 *     action that immediately opens the folder picker on that device with no
 *     secondary device submenu. The choice rides on the first chat frame;
 *     the project's machine is where the conversation runs.
 *   * **Active session** (has turns) — the main directory is frozen, so
 *     the picker is gone. The menu shows the bound project read-only.
 *     The one action left is the repair below.
 *   * **Missing directory** — the bound folder is gone from disk. A
 *     warning line plus "Locate folder…", which relocates the PROJECT to
 *     a new path (the binding itself never moves).
 *
 * Backend requests use one-shot ``wsRequest`` request/response pairs
 * (``list_projects`` → ``projects_list``, etc.). A draft-only project
 * choice is stored in the session store until chat_ack creates the session.
 * Positioning / click-outside come from the shadcn <Popover> in index.tsx.
 */
import { useEffect, useState, useCallback } from "react";
import { ProjectIcon } from "@/components/projects/project-icon";
import { SolarIcon } from "@/components/solar-icons";
import { FillIcon } from "@/components/ui/fill-icon";
import { MachineGroupLabel, useMachineOffline } from "@/components/machines/machine-group-label";
import { useOpenFolderOn, type FolderOnMachine } from "@/components/machines/open-folder-on";

import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { useSimpleView } from "@/lib/interface-view/store";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { forgetProjectLists, listSessionProjects } from "@/lib/projects/list-projects";
import { machineNamePrefixes } from "@/lib/projects/duplicate-names";
import { canConfirmInPlace, confirmProjectFolder, locationMessage, locationProblem, relocateProject, type RelocateReply } from "@/lib/projects/project-location";
import { useBoundChat } from "../bound-chat";
import { CHECK_SLOT, CHECK_SLOT_PAD, GROUP_LABEL, MENU_NOTE, MENU_NOTE_ERROR, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { cn } from "@/lib/utils";
import { MenuCheck } from "@/components/ui/menu/menu-check";
import { GitChip } from "../chips/git-chip";
import { FOLDER_PILL } from "../chips/folder-pill";
import { FolderEditorMenu } from "@/components/files/open-in-editor";
import {
  LOCAL_ID,
  ensureMachines,
  findMachine,
  isRemoteOpenProgram,
  projectMachineId,
  usableAsEnvironment,
  useMachines,
  type MachineInfo,
} from "@/lib/machines/store";

/** Fired whenever the conversation's project changes so the topbar chip
 * re-fetches its label without a store round-trip. */
function notifyProjectChanged() {
  window.dispatchEvent(new Event("project-changed"));
}

export interface Project {
  id: string;
  name: string;
  path: string;
  is_default: boolean;
  /** The machine the folder is on; its conversations run there. */
  machine_id?: string;
  machine_name?: string;
  custom_name?: boolean;
  hidden?: boolean;
  /** Backend-computed: the folder no longer exists on disk. */
  path_missing?: boolean;
  path_replaced?: boolean;
  location_state?: string;
  location_revision?: number;
  source_folders?: string[];
  icon?: string;
  logo_url?: string;
  logo_version?: string;
}

export function ProjectMenu({
  machineId,
  onClose,
  pickFolder,
  openOn,
}: {
  /** Currently selected device when known before list_projects resolves. */
  machineId?: string;
  onClose: () => void;
  pickFolder(start?: string): Promise<string | null>;
  /** Opens the folder picker directly on the currently selected device. */
  openOn(machine: MachineInfo): Promise<FolderOnMachine | null>;
}) {
  const { text } = useTranslation();
  const machines = useMachines((s) => s.items);
  const machineOffline = useMachineOffline();
  // The main shell's chat, or the bound one (split view, an application's
  // conversation). A bound draft has no session yet: it shows its own pending
  // project, never the main shell's chat.
  const { sessionId, chatKey: activeChatKey } = useBoundChat();
  const pendingProjectId = useSessionStore((s) =>
    activeChatKey ? s.pendingProjectsByChat[activeChatKey] ?? null : null,
  );
  const setPendingProject = useSessionStore((s) => s.setPendingProject);
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [currentId, setCurrentId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    const data = await listSessionProjects<{
      projects: Project[];
      current_project_id: string | null;
      session_id: string | null;
    }>(sessionId);
    // An unreadable registry answers `projects: null`; keep what is shown.
    if (data && Array.isArray(data.projects)) {
      setProjects(data.projects);
      setCurrentId(data.current_project_id ?? null);
    } else if (!data) {
      // No answer: an empty first listing, but a re-list never wipes
      // what the open menu already shows.
      setProjects((shown) => shown ?? []);
    }
  }, [sessionId]);

  // The open menu follows the registry: a project created, renamed,
  // relocated or removed anywhere (another tab, the CLI, an agent)
  // arrives as `project-changed` and re-lists in place. Rows are keyed
  // by project id inside the same scrolling list, so its scroll position
  // stays where it was.
  useEffect(() => {
    void ensureMachines();
  }, []);

  useEffect(() => {
    void refresh();
    const onChanged = () => void refresh();
    window.addEventListener("project-changed", onChanged);
    return () => window.removeEventListener("project-changed", onChanged);
  }, [refresh]);

  useEffect(() => {
    const onDraftError = (event: Event) => {
      const detail = (event as CustomEvent<{ message?: string }>).detail;
      if (detail?.message) setErr(detail.message);
    };
    window.addEventListener("project-draft-error", onDraftError);
    return () => window.removeEventListener("project-draft-error", onDraftError);
  }, []);

  // Locate the missing folder: relocate the PROJECT to the path the
  // user picks. Distinct from switchTo — the session's binding does not
  // move, only the directory the project points at, which is why this
  // stays legal after the main directory has frozen.
  async function locateFolder(projectId: string) {
    const current = projects?.find((project) => project.id === projectId);
    if (!current) return;
    try {
      const path = await pickFolder(current.path);
      if (path) await repair(projectId, () => relocateProject(current, path, sessionId));
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      setErr(text(`Couldn't choose a folder: ${detail}`, `无法选择文件夹：${detail}`));
    }
  }

  async function confirmFolder(projectId: string) {
    const current = projects?.find((project) => project.id === projectId);
    if (current) await repair(projectId, () => confirmProjectFolder(current, sessionId));
  }

  async function repair(projectId: string, run: () => Promise<RelocateReply>) {
    setBusy(true);
    setErr(null);
    try {
      const reply = await run();
      if (!reply.ok) {
        setErr(reply.error ?? text("Relocation failed.", "移动失败。"));
      } else if (reply.project_id && reply.project_id !== projectId) {
        // The folder was already another project: the stale entry folded
        // into it, so pick that project instead.
        await refresh();
        setBusy(false);
        await switchTo(reply.project_id);
        return;
      } else {
        await refresh();
        notifyProjectChanged();
        onClose();
      }
    } catch (error) {
      setErr(error instanceof Error ? error.message : String(error));
    }
    setBusy(false);
  }

  async function switchTo(projectId: string) {
    if (!sessionId) {
      // Each unsent tab has its own provisional key. chat_ack consumes
      // this exact entry and binds the newly-created backend session.
      if (activeChatKey) setPendingProject(activeChatKey, projectId);
      setCurrentId(projectId);
      notifyProjectChanged();
      onClose();
      return;
    }
    setBusy(true);
    await wsRequest(
      "set_session_project",
      { session_id: sessionId, project_id: projectId },
      "session_project_set",
    );
    setBusy(false);
    setCurrentId(projectId);
    notifyProjectChanged();
    onClose();
  }

  // "Open folder…": opens the folder picker directly on the currently selected
  // device (chosen in EnvironmentChip). This computer and Docker use the local
  // native chooser (or server-path dialog on headless hosts); a machine that
  // keeps its own files (SSH, WSL) is browsed through its shell.
  async function openFolder(machine: MachineInfo) {
    setBusy(true);
    setErr(null);
    try {
      const chosen = await openOn(machine);
      if (chosen) {
        const created = await wsRequest<{
          ok: boolean;
          project?: Project | null;
          error?: string | null;
        }>(
          "create_project",
          { path: chosen.path, machine_id: chosen.machineId, session_id: sessionId ?? "" },
          "project_created",
          undefined,
          // A folder on another machine is checked there over its shell.
          30_000,
        );
        if (created?.ok && created.project?.id) {
          forgetProjectLists();
          if (activeChatKey) {
            setPendingProject(activeChatKey, created.project.id);
          }
          setCurrentId(created.project.id);
          notifyProjectChanged();
          await refresh();
          onClose();
        } else {
          setErr(
            created?.error ?? text("Couldn't add this project.", "无法添加此项目。"),
          );
        }
      }
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      setErr(text(`Couldn't choose a folder: ${detail}`, `无法选择文件夹：${detail}`));
    }
    setBusy(false);
  }

  const list = projects ?? [];
  // With no session / pending choice yet, the effective project is the
  // default — so the menu's checkmark agrees with the topbar chip.
  const activeId =
    (!sessionId ? pendingProjectId : currentId) ??
    list.find((p) => p.is_default)?.id ??
    null;
  // The main directory freezes when the draft becomes a real session,
  // i.e. exactly when a session_id exists. Past that the picker is gone;
  // the backend rejects a rebind anyway (FROZEN_ERROR).
  const frozen = sessionId !== null;
  const activeProject = list.find((p) => p.id === activeId) ?? null;
  const activeMachineId = activeProject ? projectMachineId(activeProject) : (machineId ?? LOCAL_ID);
  const activeMachine = findMachine(machines, activeMachineId);
  const visible = list.filter(
    (p) => (!p.hidden || p.id === activeId) && projectMachineId(p) === activeMachineId,
  );
  // Same-named projects of this device lead with the parent folder that tells them apart.
  const parents = machineNamePrefixes(visible);
  const problem = locationProblem(activeProject);
  const missing = problem !== null;

  const errorLine = err ? (
    <div className={cn(MENU_NOTE, MENU_NOTE_ERROR)}>
      {err}
    </div>
  ) : null;

  if (frozen) {
    return (
      <div className={MENU_PANEL}>
        <div className={GROUP_LABEL}>
          {text("Main working directory", "主工作目录")}
        </div>
        <div className={cn(MENU_NOTE, "text-text-secondary")}>
          <div className="truncate">{activeProject ? activeProject.name : "—"}</div>
          {activeProject?.path ? (
            <div className="truncate text-text-muted">
              {activeProject.path}
            </div>
          ) : null}
        </div>
        {missing ? (
          <>
            <div className="project-menu-missing">
              <SolarIcon motionPreset="none" name="danger-triangle" size={14} aria-hidden="true" />
              <span>{activeProject && problem ? locationMessage(problem, activeProject, text) : null}</span>
            </div>
            {canConfirmInPlace(problem) ? (
              <button
                type="button"
                disabled={busy}
                className={cn(itemCls(false), "w-full border-0 bg-transparent text-left")}
                onClick={() => !busy && activeProject && confirmFolder(activeProject.id)}
              >
                <SolarIcon name="check-circle" size={16} fit="fill" className="opacity-70" />
                <span className="flex-1">{text("Use the folder at this location", "就是这个位置的文件夹")}</span>
              </button>
            ) : null}
            <button
              type="button"
              disabled={busy}
              className={cn(itemCls(false), "w-full border-0 bg-transparent text-left")}
              onClick={() => !busy && activeProject && locateFolder(activeProject.id)}
            >
              <SolarIcon name="folder-open" size={16} fit="fill" className="opacity-70" />
              <span className="flex-1">{text("Locate folder…", "定位文件夹…")}</span>
            </button>
          </>
        ) : (
          <div className={MENU_NOTE}>
            {text(
              "Fixed for this conversation. Extra folders can still be added below.",
              "本对话已固定。仍可在下方添加额外目录。",
            )}
          </div>
        )}
        {errorLine}
      </div>
    );
  }

  const activeOffline = machineOffline(activeMachineId, activeProject?.machine_name);
  const canOpenOnActive = usableAsEnvironment(activeMachine);

  return (
    // Only the project list scrolls; "Open folder…" stays pinned under it.
    <div className={cn(MENU_PANEL, "overflow-hidden")}>
      <div className="project-menu-list -mx-1 flex min-h-0 flex-1 flex-col overflow-y-auto px-1">
        <div className="flex flex-col" data-project-machine={activeMachineId}>
          <MachineGroupLabel id={activeMachineId} name={activeProject?.machine_name} />
          {/* 目录已不存在的项目仍然列出（静默消失会让用户以为项目丢了），
              点击它走定位修复而不是选中——选一个死路径当主目录没有意义。 */}
          {visible.map((p) => projectRow(p, activeOffline))}
        </div>
      </div>

      {canOpenOnActive && activeMachine ? (
        <>
          <div className={MENU_SEPARATOR} />
          <button
            type="button"
            disabled={busy || activeOffline}
            aria-disabled={busy || activeOffline || undefined}
            className={cn(
              itemCls(false),
              "w-full shrink-0 border-0 bg-transparent text-left",
              activeOffline && "pointer-events-none opacity-50",
            )}
            data-open-folder=""
            onClick={() => { if (!busy && !activeOffline) void openFolder(activeMachine); }}
          >
            <SolarIcon name="folder-with-files" size={16} fit="fill" className="opacity-70" />
            <span className="flex-1">{text("Open folder…", "打开文件夹…")}</span>
          </button>
        </>
      ) : isRemoteOpenProgram(activeMachine) ? (
        <>
          <div className={MENU_SEPARATOR} />
          <div className={MENU_NOTE}>
            {text(
              `Open new folders on ${activeMachine?.name ?? activeMachineId} directly.`,
              `请在 ${activeMachine?.name ?? activeMachineId} 上直接打开新文件夹。`,
            )}
          </div>
        </>
      ) : null}

      {errorLine}
    </div>
  );

  function projectRow(p: Project, offline: boolean) {
        const parent = parents.get(p.id);
        const active = p.id === activeId;
        const unavailable = locationProblem(p) !== null;
        return (
          <button
            key={p.id}
            type="button"
            disabled={offline}
            className={cn(
              itemCls(false),
              "w-full border-0 bg-transparent text-left",
              offline && "pointer-events-none opacity-50",
            )}
            aria-disabled={offline || undefined}
            data-tip={
              unavailable
                ? text(
                    "Folder unavailable — click to locate it",
                    "目录不可用 — 点击重新定位",
                  )
                : p.path ||
                  (p.is_default
                    ? text(
                        "Ad-hoc chats — stored in your home folder",
                        "随手聊 — 保存在主目录",
                      )
                    : "")
            }
            onClick={() =>
              // Keep missing-directory routing explicit: p.path_missing ? locateFolder(p.id) : switchTo(p.id)
              !busy && !offline && (p.path_missing ? locateFolder(p.id) : unavailable ? locateFolder(p.id) : switchTo(p.id))
            }
          >
            {(p.logo_url || p.icon) ? (
              <FillIcon crop={false}>
                <ProjectIcon logoUrl={p.logo_url} icon={p.icon} size={16} radius="sm" />
              </FillIcon>
            ) : null}
            <span className="min-w-0 flex-1 truncate">
              {parent && <span className="text-text-muted">{parent} / </span>}
              {p.name}
            </span>
            {unavailable ? (
              <SolarIcon
                motionPreset="none"
                name="danger-triangle"
                size={16}
                className={`${CHECK_SLOT} text-accent-orange`}
                aria-label={text("Folder unavailable", "目录不可用")}
              />
            ) : active ? (
              <MenuCheck />
            ) : (
              <span className={CHECK_SLOT_PAD} aria-hidden="true" />
            )}
          </button>
        );
  }
}

/* ---- Topbar chip ------------------------------------------------- */

/**
 * ProjectBadge — the topbar chip that shows the conversation's current
 * project and opens the <ProjectMenu> picker. Mirrors BranchBadge's
 * Popover + `topbar-close-menus` coordination so only one dropdown is
 * ever open.
 *
 * WorkingDirChips supplies the same project and machine access as its
 * additional folders. A worktree choice belongs to this pane only.
 */
export function ProjectBadge({
  project,
  sessionId,
  chatKey: activeChatKey,
  folderHere,
  gitMachine,
  onAddFolder,
}: {
  project: Project | undefined;
  sessionId: string | null;
  chatKey: string | null;
  folderHere: boolean;
  /** The machine that keeps the folder and whose git reads it. */
  gitMachine?: string;
  onAddFolder: (path: string) => void;
}) {
  const { text } = useTranslation();
  // The simple view reads no Git state for the folder.
  const simple = useSimpleView();
  const [open, setOpen] = useState(false);
  const setPendingProject = useSessionStore((s) => s.setPendingProject);
  const { openOn, pickFolder, dialogs, dialogOpen } = useOpenFolderOn();
  const label = project?.name ?? text("Project", "项目");
  const missing = project?.path_missing === true;
  const gitPath = project && !project.is_default && !missing && project.path ? project.path : null;

  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);

  useEffect(() => {
    void ensureMachines();
  }, []);

  function onOpenChange(next: boolean) {
    // The headless-host fallback and the remote folder browser are portaled
    // outside the Popover. Keep this menu mounted while that modal owns focus
    // so the pending create/relocate operation can resume after the choice.
    if (!next && dialogOpen) return;
    if (next) {
      window.dispatchEvent(new Event("topbar-close-menus"));
    }
    setOpen(next);
  }

  return (
    <>
    <FolderEditorMenu path={folderHere && !missing ? project?.path : null}>
    <span
      className={
        FOLDER_PILL +
        " runtime-badge project-badge" +
        (missing ? " project-badge-missing" : "")
      }
    >
    <Popover open={open} onOpenChange={onOpenChange}>
      <HoverTip
        label={
          missing ? (
            <TipBody
              title={text(`Project folder missing: ${label}`, `项目目录缺失：${label}`)}
              detail={text("Click to locate the folder.", "点击重新定位目录。")}
            />
          ) : (
            <TipBody
              title={text(`Project: ${label}`, `项目：${label}`)}
              detail={
                <>
                  {project?.is_default
                    ? text("Ad-hoc chats, stored in your home folder", "随手聊，保存在主目录")
                    : project?.path}
                  <br />
                  {sessionId
                    ? text("Main folder, fixed for this conversation", "主目录，本对话已固定")
                    : text("Click to choose the project folder", "点击选择项目目录")}
                </>
              }
            />
          )
        }
      >
        <PopoverTrigger asChild>
          <span id="projectBadge" role="button" tabIndex={0} className="folder-pill-seg">
          <span className="project-icon" aria-hidden="true">
            {/* Warning triangle replaces the folder icon when the bound
                directory is gone — the menu then offers the repair. */}
            {missing ? (
              <SolarIcon name="danger-triangle" size={16} fit="fill" />
            ) : (project?.logo_url || project?.icon) ? (
              <FillIcon crop={false}>
                <ProjectIcon
                  logoUrl={project?.logo_url}
                  icon={project?.icon}
                  size={16}
                  radius="sm"
                  fallback={<SolarIcon name="folder-open" size={16} fit="fill" motionPreset="none" />}
                />
              </FillIcon>
            ) : (
              <SolarIcon name="folder-open" size={16} fit="fill" />
            )}
          </span>
          {/* Always show the project name — "Default" for the unbound
              project, the folder name once a real one is selected. */}
          <span className="badge-short">{label}</span>
          </span>
        </PopoverTrigger>
      </HoverTip>
      <PopoverContent
        side="top"
        align="start"
        sideOffset={10}
        className="w-auto border-0 bg-transparent p-0 shadow-none"
      >
        <ProjectMenu
          key={sessionId ?? activeChatKey}
          machineId={project ? projectMachineId(project) : undefined}
          onClose={() => setOpen(false)}
          pickFolder={pickFolder}
          openOn={openOn}
        />
      </PopoverContent>
    </Popover>
    <GitChip
      // Git runs where the folder is: here, or on the machine that keeps it.
      path={!simple && (folderHere || gitMachine) ? gitPath : null}
      machineId={gitMachine}
      order={0}
      onUseFolder={moveOntoWorktree}
      useFolderLabel={sessionId ? {
        en: "This conversation's main folder is fixed; another worktree is added as a working folder.",
        zh: "本对话的主目录已固定；其他 worktree 会作为额外工作目录加入。",
      } : undefined}
    />
    </span>
    </FolderEditorMenu>
    {dialogs}
    </>
  );

  // Draft: the worktree becomes this chat's project. Started chat: the
  // main folder is frozen, so the worktree joins as a working folder.
  async function moveOntoWorktree(path: string) {
    if (sessionId) {
      onAddFolder(path);
      return;
    }
    const created = await wsRequest<{ ok: boolean; project?: Project | null; error?: string | null }>(
      "create_project", { path, session_id: "", ...(gitMachine ? { machine_id: gitMachine } : {}) }, "project_created",
      undefined, 30_000,
    );
    if (!created?.ok || !created.project?.id) {
      throw new Error(created?.error ?? text("Couldn't open this worktree as a project.", "无法把该 worktree 作为项目打开。"));
    }
    forgetProjectLists();
    if (activeChatKey) setPendingProject(activeChatKey, created.project.id);
    notifyProjectChanged();
  }
}
