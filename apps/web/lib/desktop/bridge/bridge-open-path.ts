// Folders and files opened with "Open with OpenProgram" in the Explorer menu
// (apps/desktop/main/windows/open-path.js). Each starts a new chat: a folder
// as its project, a file in the project that holds it, or else in its own
// folder, with the file open beside the chat and named in the message box.
// The Explorer also shows the folders of a WSL distribution
// (`\\wsl.localhost\Ubuntu\home\me`): where that distribution is one of the
// devices, the chat's project is the folder there, not a second one on this
// computer for the same folder.

import { queueComposerPrompt } from "@/lib/chat/composer-inbox";
import { openLocalFile } from "@/lib/files/open-local-file";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { LOCAL_ID, ensureMachines, environmentMachines, projectMachineId, useMachines, wslDistribution } from "@/lib/machines/store";
import { getSocket } from "@/lib/net/ws/socket";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { listSessionProjects } from "@/lib/projects/list-projects";
import { useSessionStore } from "@/lib/session-store";
import { openNewChat } from "@/lib/tabs/navigation/open-session";
import type { DesktopBridge, OpenPathPayload } from "./bridge-api";
import { showCenterSurface } from "./bridge-events";

interface OpenedProject {
  id: string;
  path: string;
  machine_id?: string | null;
  is_default?: boolean;
  hidden?: boolean;
}

/** `path` below `root` with forward slashes, or null when it is elsewhere. Windows names ignore letter case. */
export function pathInside(root: string, path: string): string | null {
  const base = `${root.replace(/\\/g, "/").replace(/\/+$/, "")}/`;
  const full = path.replace(/\\/g, "/");
  const windows = /^([A-Za-z]:|\/\/)/.test(full);
  const starts = windows ? full.toLowerCase().startsWith(base.toLowerCase()) : full.startsWith(base);
  return starts && full.length > base.length ? full.slice(base.length) : null;
}

/** The folder a file is in; a drive keeps the separator of its root. */
export function folderOf(path: string): string {
  const cut = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  const folder = path.slice(0, cut);
  return !folder || /^[A-Za-z]:$/.test(folder) ? path.slice(0, cut + 1) : folder;
}

/** The device a path is on, and its path there: this computer, or the WSL
 *  distribution whose network folder the path names. */
export async function placeOf(path: string): Promise<{ machineId: string; path: string }> {
  const share = /^[\\/]{2}(?:wsl\.localhost|wsl\$)[\\/]([^\\/]+)([\\/].*)?$/i.exec(path);
  if (share) {
    await ensureMachines();
    const machine = environmentMachines(useMachines.getState().items)
      .find((each) => wslDistribution(each)?.toLowerCase() === share[1].toLowerCase());
    if (machine) return { machineId: machine.id, path: (share[2] ?? "/").replace(/\\/g, "/") };
  }
  return { machineId: LOCAL_ID, path };
}

/** The innermost project on a machine that holds a file. The default
 *  project is left out: it stands for chats without a folder of their own. */
export function projectHolding<T extends OpenedProject>(projects: readonly T[], path: string, machineId = LOCAL_ID): T | null {
  let found: T | null = null;
  for (const project of projects) {
    if (project.is_default || project.hidden || projectMachineId(project) !== machineId) continue;
    if (!project.path || pathInside(project.path, path) === null) continue;
    if (!found || project.path.length > found.path.length) found = project;
  }
  return found;
}

function connected(): Promise<void> {
  if (getSocket()?.readyState === WebSocket.OPEN) return Promise.resolve();
  return new Promise((resolve) => {
    const onConnection = (event: Event) => {
      if (!(event as CustomEvent<{ connected?: boolean }>).detail?.connected) return;
      window.removeEventListener("op:browser-connection", onConnection);
      resolve();
    };
    window.addEventListener("op:browser-connection", onConnection);
  });
}

async function addProject(folder: string, machineId: string): Promise<OpenedProject> {
  const there = machineId !== LOCAL_ID;
  const created = await wsRequest<{ ok: boolean; project?: OpenedProject | null; error?: string | null }>(
    "create_project", { path: folder, ...(there ? { machine_id: machineId } : {}), session_id: "" }, "project_created",
    // A stopped distribution starts first.
    undefined, there ? 30_000 : undefined,
  );
  if (!created?.ok || !created.project?.id) throw new Error(created?.error || "");
  return created.project;
}

export async function openPathFromSystem(target: OpenPathPayload): Promise<void> {
  try {
    await connected();
    const place = await placeOf(target.path);
    let project: OpenedProject | null = null;
    if (target.kind === "file") {
      const list = await listSessionProjects<{ session_id?: string | null; projects?: OpenedProject[] }>(null);
      project = projectHolding(list?.projects ?? [], place.path, place.machineId);
    }
    const added = project === null;
    project ??= await addProject(target.kind === "file" ? folderOf(place.path) : place.path, place.machineId);
    const draftId = openNewChat({ fresh: true });
    useSessionStore.getState().setPendingProject(draftId, project.id);
    window.dispatchEvent(new Event("project-changed"));
    if (target.kind === "file") {
      // The new project's folder is the file's, even where the worker spells it another way (a link).
      const relative = pathInside(project.path, place.path)
        ?? (added && !project.is_default ? place.path.split(/[\\/]/).pop()! : null);
      const named = relative ?? place.path;
      // As the message box writes a mention: quoted when the path has a space.
      queueComposerPrompt(draftId, { text: /\s/.test(named) ? `@"${named}" ` : `@${named} `, autoSend: false });
      openLocalFile(relative === null ? place.path : `${project.path.replace(/[\\/]+$/, "")}/${relative}`, draftId, project);
    }
    showCenterSurface();
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    showToast(
      `${translateText(`Couldn't open ${target.path}`, `无法打开 ${target.path}`)}${reason ? `: ${reason}` : ""}`,
      { tone: "error" },
    );
  }
}

export function subscribeOpenPath(bridge: DesktopBridge): void {
  bridge.onOpenPath?.((target) => {
    if (!target?.path || (target.kind !== "folder" && target.kind !== "file")) return;
    void openPathFromSystem(target);
  });
}
