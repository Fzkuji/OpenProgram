/**
 * Outside agents (Codex) a conversation can run in instead of OpenProgram's
 * own engine: the listing the composer's Harness chip, model menu, effort
 * pill, Agent chip and permission chip read, and a branch's switch.
 *
 * The listing is read by harness-listing.ts. A branch's harness is its `harness` run setting
 * (`null` is OpenProgram); a harness's models pin the provider
 * `<harness>-harness`, and `openprogram:<provider>/<model>` runs one of
 * OpenProgram's models in it.
 */
export interface HarnessModel {
  id: string;
  label: string;
  default: boolean;
  efforts: string[];
  default_effort?: string | null;
  images?: boolean;
  /** Takes a personality (`personality:*` agents). */
  personality?: boolean;
}

export interface HarnessAgent {
  id: string;
  label: string;
  kind: "default" | "profile" | "personality" | "agent";
  default?: boolean;
}

export interface Harness {
  id: string;
  provider: string;
  label: string;
  installed: boolean;
  version: string;
  signedIn: boolean;
  plan?: string;
  models: HarnessModel[];
  agents: HarnessAgent[];
  /** The newest release, when the installed one is older. */
  latest?: string;
  /** Its installer is known, so OpenProgram can run the update. */
  updatable?: boolean;
  /** Models Codex offers that only a newer Codex lists. */
  newModels?: { id: string; label: string }[];
  /** Why it could not be read: `not_started` when it is installed but would not start. */
  error?: string;
  /** Antigravity's currently active permission preset (read-only). */
  permissionPreset?: string | null;
}

/** OpenProgram's own engine, as the Harness chip names it. */
export const OPENPROGRAM_HARNESS = "openprogram";
/** A harness's model run through OpenProgram's own providers. */
export const GATEWAY_PREFIX = "openprogram:";

/** The provider id of each harness's models. */
const PROVIDERS: Record<string, string> = {
  codex: "codex-harness", "claude-code": "claude-code-harness", "deepseek-harness": "deepseek-harness",
  "gemini-cli": "gemini-cli-harness", antigravity: "antigravity-harness",
  hermes: "hermes-harness", cursor: "cursor-harness",
  grok: "grok-harness", opencode: "opencode-harness", pi: "pi-harness", goose: "goose-harness",
  copilot: "copilot-harness",
};
/** An ACP agent the person added: harness `acp-<id>`, provider `acp-<id>-harness`
 *  (runtime/harnesses/acp/agents.py). */
const ADDED = /^acp-.+$/;
const ADDED_PROVIDER = /^(acp-.+)-harness$/;
/** The provider whose logo a harness shows. */
const MARKS: Record<string, string> = {
  "codex-harness": "openai", codex: "openai", "claude-code-harness": "anthropic", "claude-code": "anthropic",
  "deepseek-harness": "deepseek", "gemini-cli-harness": "google", "gemini-cli": "google",
  antigravity: "google", "antigravity-harness": "google", cursor: "cursor", hermes: "hermes",
  "hermes-harness": "hermes", "cursor-harness": "cursor",
  grok: "xai", "grok-harness": "xai", "opencode-harness": "opencode", "pi-harness": "pi", "goose-harness": "goose",
  copilot: "github-copilot", "copilot-harness": "github-copilot",
};

export function isHarnessProvider(provider: string | null | undefined): boolean {
  return !!provider && (Object.values(PROVIDERS).includes(provider) || ADDED_PROVIDER.test(provider));
}

export function harnessProvider(harness: string): string | undefined {
  return PROVIDERS[harness] ?? (ADDED.test(harness) ? `${harness}-harness` : undefined);
}

/** The harness setting a provider's models belong to (`codex-harness` → `codex`). */
export function harnessOf(provider: string | null | undefined): string | null {
  return Object.entries(PROVIDERS).find(([, id]) => id === provider)?.[0]
    ?? provider?.match(ADDED_PROVIDER)?.[1] ?? null;
}

/** The agent's own logo for a harness or its provider: the Harness chip,
 *  its menu and the sidebar's mark of a conversation running there. */
const AGENT_LOGOS: Record<string, string> = {
  // Codex lives in the ChatGPT app now, so it shows ChatGPT's mark.
  codex: "openai", "codex-harness": "openai",
  "claude-code": "anthropic", "claude-code-harness": "anthropic",
  // OpenProgram's own engine: its small mark, not the App's icon, which blurs at 16 px.
  [OPENPROGRAM_HARNESS]: "openprogram",
  "deepseek-harness": "deepseek", "gemini-cli-harness": "google", "gemini-cli": "google",
  antigravity: "google", "antigravity-harness": "google", cursor: "cursor", hermes: "hermes",
  "hermes-harness": "hermes", "cursor-harness": "cursor",
  grok: "xai", "grok-harness": "xai", opencode: "opencode", "opencode-harness": "opencode",
  pi: "pi", "pi-harness": "pi", goose: "goose", "goose-harness": "goose",
  copilot: "github-copilot", "copilot-harness": "github-copilot",
};
/** Agent names as people know them, for marks, hover cards and the
 *  History page's Source filter. */
const AGENT_NAMES: Record<string, string> = {
  codex: "Codex", "claude-code": "Claude Code", "deepseek-harness": "DeepSeek Harness",
  "gemini-cli": "Gemini CLI", antigravity: "Antigravity",
  cursor: "Cursor", hermes: "Hermes",
  grok: "Grok Build", opencode: "OpenCode", pi: "Pi", goose: "Goose", copilot: "GitHub Copilot CLI",
};

/** The agents whose own apps' conversations are synced here, by the
 *  `source` their conversations carry. */
export const SYNCED_SOURCES = ["codex", "claude-code", "deepseek-harness", "antigravity", "cursor", "hermes"];

/** The outside agent a chat belongs to for the Source filters: the one it runs in,
 *  else the one its app's conversation was synced or imported from. */
export function outsideAgent(conv: { harness?: string | null; source?: string | null; origin?: string | null }): string | undefined {
  if (conv.harness) return conv.harness;
  if (conv.source && SYNCED_SOURCES.includes(conv.source)) return conv.source;
  return conv.origin && SYNCED_SOURCES.includes(conv.origin) ? conv.origin : undefined;
}

export function agentLogo(id: string | null | undefined): string | undefined {
  return id ? AGENT_LOGOS[id] : undefined;
}

export function agentName(id: string | null | undefined): string | undefined {
  if (!id) return undefined;
  const harness = harnessOf(id) ?? id;
  // An added agent's own name is in the harness listing; its id is made from that name.
  return AGENT_NAMES[harness] ?? (ADDED.test(harness) ? harness.slice(4) : undefined);
}

/** The provider whose logo stands for `id` (a harness or its provider). */
export function harnessMark(id: string | undefined): string | undefined {
  return id ? MARKS[id] ?? id : id;
}

/** `openprogram:<provider>/<model>` → its provider and model, else null. */
export function gatewayModel(model: string | null | undefined): { provider: string; model: string } | null {
  if (!model?.startsWith(GATEWAY_PREFIX)) return null;
  const rest = model.slice(GATEWAY_PREFIX.length);
  const slash = rest.indexOf("/");
  return slash > 0 && slash < rest.length - 1 ? { provider: rest.slice(0, slash), model: rest.slice(slash + 1) } : null;
}

export function gatewayRef(provider: string, model: string): string {
  return `${GATEWAY_PREFIX}${provider}/${model}`;
}

/** Why a harness cannot be picked on that machine, or null. */
export function unavailable(harness: Harness): "not_installed" | "not_started" | "not_signed_in" | "no_models" | null {
  // As the server refuses a switch (routes/execution/harnesses.py `_unavailable`).
  if (!harness.installed) return "not_installed";
  if (harness.error === "not_started") return "not_started";
  if (!harness.signedIn) return "not_signed_in";
  if (!harness.models?.length) return "no_models";
  return null;
}

/** The listed model `id` is, or the one listed alias a full id names
 *  (Claude Code lists `opus`; a synced transcript says `claude-opus-5-5`). */
export function listedModel(harness: Harness | undefined, id: string | null | undefined): HarnessModel | undefined {
  const models = harness?.models ?? [];
  const exact = models.find((m) => m.id === id);
  if (exact || !id) return exact;
  const tokens = new Set(id.toLowerCase().split(/[-[\]]/));
  const named = models.filter((m) => tokens.has(m.id.toLowerCase()));
  return named.length === 1 ? named[0] : undefined;
}

export function defaultModel(harness: Harness | undefined): HarnessModel | undefined {
  return harness?.models.find((m) => m.default) ?? harness?.models[0];
}

/** The agent rows the Agent chip lists for a harness: its default and
 *  profiles always, personalities only for a model that takes one. */
export function agentChoices(harness: Harness | undefined, model: string | undefined): HarnessAgent[] {
  const listed = harness?.models.find((m) => m.id === model);
  const agents = (harness?.agents ?? []).filter((a) => a.kind !== "personality" || !!listed?.personality);
  // A harness read without its agents still runs with its own default.
  return agents.length || !harness ? agents : [{ id: "default", label: "Default", kind: "default", default: true }];
}

/** The query the harness listing of the machine `sessionId` runs on is kept under. */
export function harnessQueryKey(sessionId: string | null): readonly unknown[] {
  return ["harnesses", sessionId ?? ""] as const;
}
