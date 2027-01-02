import { create } from "zustand";

import { jsonFetch as jsonReq } from "@/lib/net/fetch-client";
import { answered, readKept, retrySoon } from "./kept-read";

const SKILLS_KEY = "/api/skills";
const readSkills = async (key = SKILLS_KEY) => {
  const skills = await jsonReq<Skill[]>(key);
  return Array.isArray(skills) ? skills : [];
};

/** Which skill a request is about besides its name: the project it is of,
 *  and its source, which tells two skills of one name apart. */
export interface SkillScope {
  projectId?: string;
  source?: string;
}

/** `scope` as a query string, `""` when it says nothing. */
export function skillQuery({ projectId, source }: SkillScope): string {
  const params = new URLSearchParams();
  if (projectId) params.set("project_id", projectId);
  if (source) params.set("source", source);
  const query = params.toString();
  return query ? `?${query}` : "";
}

/** The page of one skill. */
export function skillHref(name: string, scope: SkillScope = {}): string {
  return `/skills/${encodePath(name)}${skillQuery(scope)}`;
}

export interface Skill {
  name: string;
  description: string;
  category: string;
  optional: boolean;
  allowed_tools: string[];
  triggers: Record<string, unknown>;
  version: string;
  source: string;
  path: string;
  enabled: boolean;
  /** False for one shown here only: a project's skill the person has not
   *  trusted, or an installed one whose text changed. */
  trusted?: boolean;
  aliases?: string[];
  path_segments?: string[];
  leaf?: string;
}

export interface SkillCompletion {
  name: string;
  leaf: string;
  parent: string;
  description: string;
  source: string;
  match: "prefix" | "alias" | "leaf" | "suffix" | "substring" | "all";
}

export interface SkillDetail extends Skill {
  body: string;
  resources: string[];
  /** Of the text shown; trusting the skill names it. */
  sha256?: string;
  /** The whole SKILL.md, for a skill that is not trusted. */
  text?: string;
  /** Why no trust can be read or given at all; empty when it can. */
  problem?: string;
  /** Why it is not trusted: what the check of its files found at its install. */
  held?: { what: string; file: string; line: number; snippet: string }[];
}

export interface InvokeTraceEntry {
  ts: number;
  skill: string;
  source: string;
  md_hash: string;
}

export interface DiscoverySuggestion {
  url: string;
  label: string;
  slug?: string;
  description: string;
  added: boolean;
}

export interface CatalogEntry {
  name: string;
  description: string;
  path: string;
  files: string[];
  // Optional rich metadata — populated when the upstream source exposes
  // it (today only ClawHub does). The UI uses these to render a card
  // grid sorted by downloads/stars/etc.
  display_name?: string;
  version?: string;
  stars?: number;
  downloads?: number;
  installs?: number;
  updated_at?: number;  // unix ms
  tags?: string[];
  content_hash?: string;
}

interface SkillsState {
  skills: Skill[];
  selected: string | null;
  detail: SkillDetail | null;
  discoverySources: string[];
  discoverySuggested: DiscoverySuggestion[];
  /** The list has come from the server at least once. */
  ready: boolean;
  /** The project whose skills the list has besides; "" for none. */
  projectId: string;
  /** Counts the server's notices that a skill changed. */
  changes: number;
  setProject: (projectId: string) => void;
  skillsChanged: () => void;
  setSelected: (n: string | null) => void;
  fetchSkills: () => Promise<void>;
  fetchDetail: (name: string) => Promise<void>;
  toggleSkill: (name: string, enabled?: boolean) => Promise<void>;
  createSkill: (body: { name: string; description: string; category?: string; body: string }) => Promise<void>;
  deleteSkill: (name: string) => Promise<void>;
  fetchDiscoverySources: () => Promise<void>;
  fetchDiscoverySuggested: () => Promise<void>;
  addDiscoverySource: (url: string) => Promise<void>;
  removeDiscoverySource: (url: string) => Promise<void>;
  pullDiscovery: (url: string, namespace?: string) => Promise<string[]>;
  browseDiscovery: (url: string) => Promise<CatalogEntry[]>;
  installFromDiscovery: (url: string, name: string, namespace?: string) => Promise<string>;
  fetchInvokeTrace: (name: string, limit?: number) => Promise<InvokeTraceEntry[]>;
}

// Encode each path segment but preserve "/" between them so FastAPI's
// {name:path} converter still receives a slash-delimited path.
function encodePath(name: string): string {
  return name.split("/").map(encodeURIComponent).join("/");
}


export const useSkills = create<SkillsState>((set, get) => ({
  skills: [],
  selected: null,
  detail: null,
  discoverySources: [],
  discoverySuggested: [],
  ready: false,
  projectId: "",
  changes: 0,

  setProject: (projectId) => {
    if (get().projectId === projectId) return;
    set({ projectId });
    void get().fetchSkills();
  },

  skillsChanged: () => {
    set((state) => ({ changes: state.changes + 1 }));
    void get().fetchSkills();
  },

  setSelected: (n) => set({ selected: n }),

  // The page and the composer's slash menu both ask as they mount and share
  // one request. A failed read keeps the last list and asks again shortly.
  fetchSkills: async () => {
    const { projectId } = get();
    const key = SKILLS_KEY + skillQuery({ projectId });
    try {
      const skills = await readKept(key, () => readSkills(key));
      answered(key);
      // The person may have gone to another project meanwhile.
      if (get().projectId === projectId) set({ skills, ready: true });
    } catch (e) {
      retrySoon(key, () => { void get().fetchSkills(); }, e);
    }
  },

  fetchDetail: async (name) => {
    try {
      const detail = await jsonReq<SkillDetail>(`/api/skills/${encodePath(name)}`);
      set({ detail });
    } catch (e) {
      console.warn(`[skills] detail read failed: ${name}`, e);
    }
  },

  toggleSkill: async (name, enabled) => {
    const body = enabled === undefined ? {} : { enabled };
    await jsonReq(`/api/skills/${encodePath(name)}/toggle`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    await get().fetchSkills();
  },

  createSkill: async (body) => {
    await jsonReq("/api/skills", { method: "POST", body: JSON.stringify(body) });
    await get().fetchSkills();
  },

  deleteSkill: async (name) => {
    await jsonReq(`/api/skills/${encodePath(name)}`, { method: "DELETE" });
    if (get().selected === name) set({ selected: null, detail: null });
    await get().fetchSkills();
  },

  fetchDiscoverySources: async () => {
    const sources = await jsonReq<string[]>("/api/skills/discovery/sources");
    set({ discoverySources: sources });
  },

  fetchDiscoverySuggested: async () => {
    const suggested = await jsonReq<DiscoverySuggestion[]>("/api/skills/discovery/suggested");
    set({ discoverySuggested: suggested });
  },

  addDiscoverySource: async (url) => {
    const sources = await jsonReq<string[]>("/api/skills/discovery/sources", {
      method: "POST",
      body: JSON.stringify({ action: "add", url }),
    });
    set({ discoverySources: sources });
    await get().fetchDiscoverySuggested();
  },

  removeDiscoverySource: async (url) => {
    const sources = await jsonReq<string[]>("/api/skills/discovery/sources", {
      method: "POST",
      body: JSON.stringify({ action: "remove", url }),
    });
    set({ discoverySources: sources });
    await get().fetchDiscoverySuggested();
  },

  pullDiscovery: async (url, namespace) => {
    const res = await jsonReq<{ pulled: string[] }>("/api/skills/discovery/pull", {
      method: "POST",
      body: JSON.stringify({ url, ...(namespace ? { namespace } : {}) }),
    });
    await get().fetchSkills();
    return res.pulled;
  },

  browseDiscovery: async (url) => {
    const res = await jsonReq<{ url: string; entries: CatalogEntry[] }>(
      `/api/skills/discovery/browse?url=${encodeURIComponent(url)}`,
    );
    return res.entries;
  },

  installFromDiscovery: async (url, name, namespace) => {
    const res = await jsonReq<{ installed: string }>(
      "/api/skills/discovery/install",
      { method: "POST", body: JSON.stringify({ url, name, ...(namespace ? { namespace } : {}) }) },
    );
    await get().fetchSkills();
    return res.installed;
  },

  fetchInvokeTrace: async (name, limit = 50) => {
    return jsonReq<InvokeTraceEntry[]>(`/api/skills/${encodePath(name)}/invoke-trace`, {
      method: "POST",
      body: JSON.stringify({ limit }),
    });
  },
}));

/** The Skills page's first read, started before the page opens. It is
 *  asked once: a failure only warns, and retrying belongs to a page that
 *  shows the list. */
export function prefetchSkills(): Promise<void> {
  if (useSkills.getState().ready) return Promise.resolve();
  return readKept(SKILLS_KEY, () => readSkills()).then(
    (skills) => { answered(SKILLS_KEY); useSkills.setState({ skills, ready: true }); },
    (cause) => { console.warn("[prefetch] skills", cause); },
  );
}
