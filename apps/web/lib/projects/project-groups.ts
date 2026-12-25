export interface ProjectGroupSource {
  id: string;
  name: string;
  path: string;
  is_default: boolean;
  hidden?: boolean;
  icon?: string;
  logo_url?: string;
  logo_version?: string;
  session_ids?: readonly string[];
  /** The machine its folder is on; none for this computer. */
  machine_id?: string | null;
  /** What the server calls that machine, where Settings does not list it. */
  machine_name?: string | null;
  /** How many of its chats are not archived, those not read yet included. */
  unarchived_session_count?: number;
}

/** How many chats a project has, when the page has read ``loaded`` of them. */
export function projectChatCount(project: ProjectGroupSource | undefined, loaded: number): number {
  return Math.max(loaded, project?.unarchived_session_count ?? 0);
}

export type ProjectSort = "recency" | "oldest" | "name" | "manual";

export interface ProjectGroupItem {
  archived?: boolean;
  id: string;
  updated_at?: number;
  created_at?: number;
}

export interface ProjectGroup<T extends ProjectGroupItem> {
  key: string;
  name: string;
  path: string;
  items: T[];
}

/** The project of each session the registry lists; the first one that
 *  lists it owns it. Any other session is the default project's. */
export function projectOwners(projects: readonly ProjectGroupSource[]): Map<string, string> {
  const owners = new Map<string, string>();
  for (const project of projects) {
    for (const sessionId of project.session_ids || []) {
      if (!owners.has(sessionId)) owners.set(sessionId, project.id);
    }
  }
  return owners;
}

export interface ProjectOrder {
  /** The manual order, project ids. */
  order?: readonly string[];
  sort?: ProjectSort;
  pinned?: readonly string[];
  includeHidden?: boolean;
  /** When the project last had activity (epoch seconds; 0 = never). */
  latest: (projectId: string) => number;
}

/** The registry's projects as a list shows them: pinned first, then by `sort`. */
export function orderProjects<P extends ProjectGroupSource>(projects: readonly P[], o: ProjectOrder): P[] {
  const pinned = new Set(o.pinned);
  const order = o.order ?? [];
  const rank = new Map(order.map((id, index) => [id, index]));
  return projects.filter(project => o.includeHidden || !project.hidden)
    .sort((a, b) => {
      const pinDelta = Number(pinned.has(b.id)) - Number(pinned.has(a.id));
      if (pinDelta) return pinDelta;
      if (o.sort === "recency" || o.sort === "oldest") {
        const delta = o.latest(b.id) - o.latest(a.id);
        if (delta) return o.sort === "oldest" ? -delta : delta;
      } else if (o.sort !== "name") {
        const delta = (rank.get(a.id) ?? order.length) - (rank.get(b.id) ?? order.length);
        if (delta) return delta;
      }
      if (o.sort === "name") return a.name.localeCompare(b.name);
      if (a.is_default !== b.is_default) return a.is_default ? -1 : 1;
      return a.name.localeCompare(b.name);
    });
}

/** Join visible sessions to registry projects and omit every empty group. */
export function projectGroups<T extends ProjectGroupItem>(
  projects: readonly ProjectGroupSource[],
  items: readonly T[],
  order: readonly string[] = [],
  options: { sort?: ProjectSort; pinned?: readonly string[]; includeEmpty?: boolean; includeHidden?: boolean } = {},
): ProjectGroup<T>[] {
  const owner = projectOwners(projects);
  const defaultId = projects.find((project) => project.is_default)?.id ?? null;
  const byProject = new Map<string, T[]>();
  const activity = new Map<string, number>();
  for (const item of items) {
    const projectId = owner.get(item.id) ?? defaultId;
    if (!projectId) continue;
    const timestamp = item.updated_at || item.created_at || 0;
    activity.set(projectId, Math.max(activity.get(projectId) ?? 0, Number.isFinite(timestamp) ? timestamp : 0));
    if (item.archived && !options.includeEmpty) continue;
    const groupItems = byProject.get(projectId);
    if (groupItems) groupItems.push(item);
    else byProject.set(projectId, [item]);
  }
  return orderProjects(projects, { ...options, order, latest: (id) => activity.get(id) ?? 0 })
    .map((project) => ({
      key: project.id,
      name: project.name,
      path: project.path,
      items: byProject.get(project.id) ?? [],
    }))
    .filter((group) => options.includeEmpty || group.items.length > 0);
}

/** Move one project without changing the relative order of any other project. */
export function moveProject(order: readonly string[], source: string, target: string, side: "before" | "after"): string[] {
  if (source === target || !order.includes(source) || !order.includes(target)) return [...order];
  const next = order.filter((id) => id !== source);
  next.splice(next.indexOf(target) + (side === "after" ? 1 : 0), 0, source);
  return next;
}

const PROJECT_REGISTRY_ID_RE =
  /^(?:default|proj_[0-9a-z_-]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i;

export function isProjectRegistryId(value: string): boolean {
  return PROJECT_REGISTRY_ID_RE.test(value.trim());
}

/** Whether a session is in the project `selection` names. Registry ids keep
 *  a filter stable after renames; an older preference holds the name. */
export function inProject(
  projects: readonly ProjectGroupSource[], owners: ReadonlyMap<string, string>, selection: string,
): (item: { id: string; project?: string | null }) => boolean {
  if (!selection || selection === "all") return () => true;
  // Before the project registry hydrates (empty `projects`), never compare
  // display names (`item.project`) against an unhydrated project ID/UUID and
  // silently blank out 100% of active conversations.
  if (projects.length === 0) {
    return () => true;
  }
  const project = projects.find(p => p.id === selection) ?? projects.find(p => p.name === selection);
  if (!project) {
    // If a stored registry ID/UUID points to a project deleted from the
    // registry, fall back cleanly instead of comparing `item.project` (human
    // display name) against the UUID and hiding every conversation.
    if (isProjectRegistryId(selection)) return () => true;
    return item => item.project === selection;
  }
  const fallback = projects.find(p => p.is_default)?.id;
  return item => (owners.get(item.id) ?? fallback) === project.id;
}
