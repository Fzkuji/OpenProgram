"use client";

import { useCallback, useEffect, useState, useSyncExternalStore } from "react";

import { HoverTip, TipBody } from "@/components/ui/tooltip";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { buttonVariants } from "@/components/ui/button";
import { MachineIcon, useMachineName } from "@/components/machines/machine-icon";
import {
  MachineChoiceLabel,
  MachineChoiceRows,
  compactMachineWhere,
  useOpenFolderOn,
} from "@/components/machines/open-folder-on";
import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import {
  LOCAL_ID,
  ensureMachines,
  environmentMachines,
  findMachine,
  machineOnline,
  projectMachineId,
  usableAsEnvironment,
  useMachines,
  type MachineInfo,
} from "@/lib/machines/store";
import { wsRequest } from "@/lib/net/ws/ws-request";
import {
  forgetProjectLists,
  listSessionProjects,
  peekSessionProjects,
  subscribeSessionProjects,
} from "@/lib/projects/list-projects";
import { locationProblem } from "@/lib/projects/project-location";
import { cn } from "@/lib/utils";
import { useBoundChat } from "../../../top-bar/bound-chat";
import { useChatProject } from "../../../top-bar/use-chat-project";
import type { Project } from "../../../top-bar/menus/project-menu";
import {
  GROUP_LABEL,
  ITEM_TWO_LINE,
  MENU_NOTE,
  MENU_NOTE_ERROR,
  MENU_PANEL,
  MENU_SEPARATOR,
  itemCls,
} from "@/components/ui/menu/menu-styles";
import { MenuCheck } from "@/components/ui/menu/menu-check";

interface ProjectListing {
  projects: Project[] | null;
  current_project_id: string | null;
  session_id: string | null;
}

const NO_PROJECTS: Project[] = [];
const NO_WSL: string[] = [];

function notifyProjectChanged() {
  window.dispatchEvent(new Event("project-changed"));
}

/** Pick the best existing project on `machineId` when switching devices on a draft:
 *  the default home project for this computer, else the first available non-hidden project. */
function defaultProjectOn(projects: Project[], machineId: string): Project | null {
  const onMachine = projects.filter((p) => !p.hidden && projectMachineId(p) === machineId);
  if (machineId === LOCAL_ID) {
    return onMachine.find((p) => p.is_default) ?? onMachine.find((p) => locationProblem(p) === null) ?? onMachine[0] ?? null;
  }
  return onMachine.find((p) => locationProblem(p) === null) ?? onMachine[0] ?? null;
}

/** Environment chip — the device this conversation runs its commands and
 *  file tools on. Sits in the env-chip row's leading slot (before the
 *  project/folder chip) so a draft conversation picks the device first,
 *  then picks or opens a folder directly on that device.
 *
 *  - **Draft session** (no `sessionId` yet): opens a device switcher listing
 *    available environments (this computer, SSH hosts, Docker, WSL) plus any
 *    connected paired computers with projects, and "Add device…". Switching
 *    to a device selects an existing project on it, or opens the folder
 *    picker directly on that device when it has no projects yet.
 *  - **Active session** (has turns): the project and its device are frozen,
 *    so the menu shows the bound device read-only and which project set it. */
export function EnvironmentChip() {
  const { text } = useTranslation();
  const { sessionId, chatKey } = useBoundChat();
  const frozen = sessionId !== null;
  const project = useChatProject();
  const envId = projectMachineId(project);
  const machines = useMachines((s) => s.items);
  const wsl = useMachines((s) => s.wsl) ?? NO_WSL;
  const loaded = useMachines((s) => s.loaded);
  const setPendingProject = useSessionStore((s) => s.setPendingProject);
  const machineName = useMachineName();
  const { openOn, dialogs, dialogOpen } = useOpenFolderOn();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const subscribe = useCallback(
    (notify: () => void) => subscribeSessionProjects(sessionId, notify),
    [sessionId],
  );
  const snapshot = () => peekSessionProjects<ProjectListing>(sessionId);
  const listing = useSyncExternalStore(subscribe, snapshot, snapshot);
  const listedProjects = listing?.projects ?? NO_PROJECTS;

  useEffect(() => {
    void ensureMachines();
  }, []);

  useEffect(() => {
    const close = () => {
      if (!dialogOpen) setOpen(false);
    };
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, [dialogOpen]);

  // Connected paired OpenProgram computers that have projects
  // are selectable alongside shell environments so the user can switch to them
  // here before picking one of their projects.
  const envList = environmentMachines(machines);
  const envIds = new Set(envList.map((m) => m.id));
  const extraMachines: MachineInfo[] = [];
  const seenExtra = new Set<string>();
  for (const p of listedProjects) {
    if (p.hidden) continue;
    const mid = projectMachineId(p);
    if (envIds.has(mid) || seenExtra.has(mid)) continue;
    seenExtra.add(mid);
    const known = findMachine(machines, mid);
    if (known) {
      if (known.enabled !== false && machineOnline(known)) extraMachines.push(known);
    } else if (p.machine_name) {
      extraMachines.push({
        id: mid,
        name: p.machine_name,
        enabled: true,
        status: { state: "connected" },
        connection: { kind: "openprogram", label: "", where: "", known: true },
      });
    }
  }
  const env = findMachine(machines, envId) ?? extraMachines.find((m) => m.id === envId) ?? null;
  const missingEnv = !env && loaded;
  const hasOtherDevices = envList.length + extraMachines.length > 1 || wsl.length > 0;

  const label = machineName(env, envId);
  const projectName = project?.name ?? "";
  const setBy = text(`Set by project ${projectName}`, `由项目 ${projectName} 决定`);

  // The link to the worker reconnects by itself; the chip does not narrate
  // it. Only what the user can act on colours the icon.
  const iconColor = missingEnv ? "var(--accent-red)" : undefined;

  const where = env && env.id !== LOCAL_ID ? env.connection?.where ?? "" : "";
  const shortWhere = compactMachineWhere(where);
  const detail = [
    where,
    env
      ? frozen
        ? text("Where commands and files run.", "命令和文件在这里执行。")
        : text("Where commands and files run. Click to switch device.", "命令和文件在这里执行。点击切换设备。")
      : text("This project's device was removed; its tools cannot run.",
             "这个项目的设备已被删除，工具无法运行。"),
    frozen && projectName ? setBy : "",
  ].filter(Boolean).join("\n");

  const tip = (
    <TipBody
      title={text(`Environment: ${label}`, `运行环境：${label}`)}
      detail={<span className="whitespace-pre-line">{detail}</span>}
    />
  );

  function onOpenChange(next: boolean) {
    if (!next && dialogOpen) return;
    if (next) {
      setErr(null);
      window.dispatchEvent(new Event("topbar-close-menus"));
      void ensureMachines();
      if (!frozen) void listSessionProjects<ProjectListing>(null);
    }
    setOpen(next);
  }

  async function pickMachine(machine: MachineInfo) {
    if (frozen || busy) return;
    setErr(null);
    if (machine.id === envId) {
      setOpen(false);
      return;
    }
    setBusy(true);
    try {
      const current = peekSessionProjects<ProjectListing>(null)
        ?? await listSessionProjects<ProjectListing>(null);
      const projects = current?.projects ?? NO_PROJECTS;
      const targetProject = defaultProjectOn(projects, machine.id);
      if (targetProject) {
        if (chatKey) setPendingProject(chatKey, targetProject.id);
        notifyProjectChanged();
        setOpen(false);
        return;
      }
      if (!usableAsEnvironment(machine)) {
        setOpen(false);
        return;
      }
      const chosen = await openOn(machine);
      if (!chosen) return;
      const created = await wsRequest<{
        ok: boolean;
        project?: Project | null;
        error?: string | null;
      }>(
        "create_project",
        { path: chosen.path, machine_id: chosen.machineId, session_id: "" },
        "project_created",
        undefined,
        30_000,
      );
      if (created?.ok && created.project?.id) {
        forgetProjectLists();
        if (chatKey) setPendingProject(chatKey, created.project.id);
        notifyProjectChanged();
        setOpen(false);
      } else {
        setErr(created?.error ?? text("Couldn't add this project.", "无法添加此项目。"));
      }
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      setErr(text(`Couldn't choose a folder: ${msg}`, `无法选择文件夹：${msg}`));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <Popover open={open} onOpenChange={onOpenChange}>
        <HoverTip label={tip}>
          <PopoverTrigger asChild>
            <button
              type="button"
              className={cn(
                buttonVariants({ variant: "elevated", size: "sm" }),
                "status-badge cursor-pointer",
              )}
              data-environment-chip=""
              // In simple view, tuck away this chip only when this computer is
              // the sole available device; keep it visible whenever another
              // device can be chosen or is active/missing.
              data-technical={envId === LOCAL_ID && !missingEnv && !hasOtherDevices ? "" : undefined}
            >
              <MachineIcon machine={env} fill style={{ color: iconColor }} />
              <span className="badge-short">{label}</span>
            </button>
          </PopoverTrigger>
        </HoverTip>
        <PopoverContent
          side="top"
          align="start"
          /* 10 = the environment row's band gap, as the project / folder /
             git popovers beside it. */
          sideOffset={10}
          className="w-auto border-0 bg-transparent p-0 shadow-none"
        >
          <div className={MENU_PANEL}>
            <div className={GROUP_LABEL}>{text("Environment", "运行环境")}</div>
            {frozen ? (
              <>
                <div
                  className={cn(itemCls(false), shortWhere && ITEM_TWO_LINE, "cursor-default")}
                  aria-disabled="true"
                  data-frozen-machine={envId}
                >
                  <MachineIcon machine={env} fill className={shortWhere ? "mt-0.5" : undefined} />
                  <MachineChoiceLabel name={label} where={where} />
                  <span className={cn("inline-flex shrink-0 items-center", shortWhere && "h-5")}>
                    <MenuCheck />
                  </span>
                </div>
                {projectName ? (
                  <>
                    <div className={MENU_SEPARATOR} />
                    <div className={MENU_NOTE}>{setBy}</div>
                  </>
                ) : null}
              </>
            ) : (
              <>
                <MachineChoiceRows
                  selectedId={envId}
                  extraMachines={extraMachines}
                  fillIcons
                  showWhere
                  onPick={(machine) => { void pickMachine(machine); }}
                  onAddMachine={() => setOpen(false)}
                />
                {missingEnv ? (
                  <div className={cn(MENU_NOTE, MENU_NOTE_ERROR)}>
                    {text(
                      "This project's device was removed; choose another device above.",
                      "这个项目的设备已被删除，请在上方选择其他设备。",
                    )}
                  </div>
                ) : null}
                {err ? (
                  <div className={cn(MENU_NOTE, MENU_NOTE_ERROR)} role="alert">
                    {err}
                  </div>
                ) : null}
              </>
            )}
          </div>
        </PopoverContent>
      </Popover>
      {dialogs}
    </>
  );
}
