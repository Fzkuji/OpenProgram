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
import { translateText } from "../i18n/index.ts";

export interface HarnessModelVariant {
  id: string;
  label: string;
  default?: boolean;
  provider?: string;
}

export interface HarnessModel {
  id: string;
  label: string;
  default: boolean;
  efforts: string[];
  default_effort?: string | null;
  /** Maker logo provider for this model row (e.g. "google" vs "anthropic" in Antigravity). */
  provider?: string;
  /** Concrete resolved model id for alias-based harnesses (e.g. Claude Code "opus" -> "claude-opus-5-6"). */
  resolved_model?: string;
  /** Submenu variants (e.g. Antigravity's Orchestrator presets). */
  variants?: HarnessModelVariant[];
  images?: boolean;
  /** Takes a personality (`personality:*` agents). */
  personality?: boolean;
}

/** How an agent gets onto the machine of a conversation's project. */
export interface HarnessSetup {
  /** The machine's name; "" is this computer. */
  machine: string;
  /** The command that opens a terminal there; "" for this computer. */
  connect: string;
  /** "" where its documentation (`url`) says how. */
  install: string;
  /** Its documentation. */
  url: string;
  signIn: string;
  /** What to enter once `signIn` has started, or "". */
  then: string;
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
  /** The general ACP engine runs it (runtime/harnesses/acp). */
  acp?: boolean;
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
  /** Why it could not be read: `not_started` when it is installed but would not start,
   *  `unreachable` when the machine did not answer (`detail` says why), `this_computer_only`
   *  for an agent that does not run on another machine. */
  error?: string;
  detail?: string;
  /** What to run in a terminal to install it or sign in, on the machine it is listed for. */
  setup?: HarnessSetup;
  /** Whether it reaches OpenProgram's own models from there. */
  gateway?: boolean;
  /** An ACP agent: what it last said of its sign-in, and the command that signs in. */
  signIn?: { state: "authenticated" | "unauthenticated" | "unknown"; command: string; then: string };
  /** Whether an ACP agent lists its own conversations; null before it was asked. */
  listsSessions?: boolean | null;
  /** An added agent's environment variables whose value is not on that computer. */
  missingEnv?: string[];
  /** Why an ACP agent's server did not start the last time it was asked or ran a turn. */
  checkError?: string | null;
  /** What a private chat did in it stays in it after the chat ended. */
  keepsPrivateCopy?: boolean;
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

/** Agents that take no MCP server for a session, so they are given none of OpenProgram's tools,
 *  the search of the knowledge collections among them (runtime/harnesses/host_tools.py). */
export const withoutHostTools = (harness: string | null | undefined): boolean =>
  harness === "cursor" || harness === "antigravity" || harness === "pi";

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

/** The names of added agents as last listed; an id alone does not tell one with Chinese letters. */
const addedNames = new Map<string, string>();

export function rememberAddedNames(rows: readonly { id: string; label?: string }[]): void {
  for (const row of rows) if (ADDED.test(row.id) && row.label) addedNames.set(row.id, row.label);
}

/** Whether `harness` is an ACP agent the person added. */
export function isAddedAgent(harness: string | null | undefined): boolean {
  return !!harness && ADDED.test(harness);
}

export function agentLogo(id: string | null | undefined): string | undefined {
  return id ? AGENT_LOGOS[id] : undefined;
}

export function agentName(id: string | null | undefined): string | undefined {
  if (!id) return undefined;
  const harness = harnessOf(id) ?? id;
  return AGENT_NAMES[harness] ?? (ADDED.test(harness) ? addedNames.get(harness) ?? harness.slice(4) : undefined);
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

export type Unavailable =
  "this_computer_only" | "unreachable" | "not_installed" | "not_started" | "not_signed_in" | "no_models";

/** Whether its commands say how to make it usable: what an unusable row opens instead of being picked. */
export function canSetUp(harness: Harness): boolean {
  const why = unavailable(harness);
  return !!harness.setup && (why === "not_installed" || why === "not_signed_in" || why === "no_models" || why === "not_started");
}

/** An added agent whose command is not found on this computer: its row opens its form in Settings. */
export function canEdit(harness: Harness): boolean {
  return isAddedAgent(harness.id) && !harness.installed && !harness.error && !harness.setup;
}

/** Where an added agent's form is open. */
export function editAddress(id: string): string {
  return `/settings/harnesses?edit=${encodeURIComponent(id)}`;
}

/** Whether the chat's Harness menu lists this agent: installed, or the one this conversation already uses.
 *  An agent that is not installed stays in Settings, with the commands to install it. */
export function listedInChat(harness: Harness, current: string | null): boolean {
  return harness.installed || harness.id === current;
}

/** Why a harness cannot be picked on that machine, or null. */
export function unavailable(harness: Harness): Unavailable | null {
  // As the server refuses a switch (routes/execution/harnesses.py `_unavailable`).
  if (harness.error === "this_computer_only" || harness.error === "unreachable") return harness.error;
  if (!harness.installed) return "not_installed";
  if (harness.error === "not_started") return "not_started";
  // An ACP agent is picked signed out: the chat then shows how to sign in (HarnessSignInNotice).
  if (!harness.signedIn && !harness.signIn) return "not_signed_in";
  if (!harness.models?.length) return "no_models";
  return null;
}

/** What the chat's agent still needs before a message, or null. On another machine also why it cannot
 *  run there: the chat's project may have been chosen after the agent. */
export function harnessNeeds(
  harness: Harness | undefined,
): "variables" | "sign_in" | "setup" | "command" | "start" | "unreachable" | "this_computer_only" | null {
  if (harness?.error === "this_computer_only" || harness?.error === "unreachable") return harness.error;
  if (harness && canSetUp(harness)) return "setup";
  // An added agent's program: how to install it is not known here, and its command can be changed.
  if (harness && !harness.installed) return isAddedAgent(harness.id) ? "command" : null;
  if (!harness) return null;
  if (harness.missingEnv?.length) return "variables";
  if (harness.checkError) return "start";
  return harness.signIn && !harness.signedIn ? "sign_in" : null;
}

/** Why the agents of a project's machine could not be listed: what `asked_about` says
 *  (runtime/harnesses/machine.py). `code` is "" for an answer this page has no words for. */
export class MachineListingError extends Error {
  readonly code: string;
  readonly machine: string;

  constructor(message: string, code = "", machine = "") {
    super(message);
    this.code = code;
    this.machine = machine;
  }
}

/** That reason in the interface language. */
export function machineProblem(error: unknown, text: (en: string, zh: string) => string): string {
  const said = error instanceof Error ? error.message : String(error);
  if (!(error instanceof MachineListingError)) return said;
  const name = error.machine;
  switch (error.code) {
    case "removed":
      return text(`This project is on the machine ${name}, which was removed. Add it again in Settings → Devices.`,
        `这个项目在机器 ${name} 上，但该机器已被移除。请在“设置 → 设备”中重新添加。`);
    case "switched_off":
      return text(`This project is on ${name}, which is switched off. Turn it on in Settings → Devices.`,
        `这个项目在 ${name} 上，但该机器已停用。请在“设置 → 设备”中启用。`);
    case "no_commands":
      return text(`This project is on ${name}, which runs no commands. Change it in Settings → Devices.`,
        `这个项目在 ${name} 上，但该机器不能运行命令。请在“设置 → 设备”中修改。`);
    case "no_agents":
      return text(`Third-party agents do not run on ${name}. Choose OpenProgram.`,
        `第三方 Agent 不能在 ${name} 上运行。请选择 OpenProgram。`);
    default:
      return said;
  }
}

/** Why an ACP agent's server did not start, in the interface language; the agent's own words stay as they are. */
export function startProblem(harness: Harness, text: (en: string, zh: string) => string): string {
  const said = harness.checkError ?? "";
  const why = said.replace(/^.{0,80}? did not start: /, "");
  if (why === said) return said;
  const silent = why.match(/^(`[^]+`) runs, but does not answer as an Agent Client Protocol server\.$/)?.[1];
  return text(said, `${harness.label} 未能启动：${silent ? `${silent} 在运行，但没有作为 Agent Client Protocol 服务应答。` : why}`);
}

const EFFORT_SUFFIX_RE = /^(.+?)(?:-tiered)?-(minimal|low|medium|high|xhigh|max)$/i;
const DISPLAY_EFFORT_RE = /^(.+?)\s*\((minimal|low|medium|high|xhigh|extra\s+high|max)\)$/i;

/** Split an effort-suffixed harness model id (e.g. ``gemini-4-neon-xhigh``,
 *  ``gemini-4-hydrogen-tiered-high``, or legacy display form ``Gemini Neon (XHigh)``). */
export function splitEffortModelId(id: string | null | undefined): { base: string; effort: string | null } {
  const raw = (id ?? "").trim();
  const match = raw.match(EFFORT_SUFFIX_RE);
  if (match) return { base: match[1], effort: match[2].toLowerCase() };
  const display = raw.match(DISPLAY_EFFORT_RE);
  if (display) {
    const rawEffort = display[2].toLowerCase().replace(/\s+/g, " ");
    return { base: display[1].trim(), effort: rawEffort === "extra high" ? "xhigh" : rawEffort };
  }
  return { base: raw, effort: null };
}

/** The listed model `id` is, or the one listed alias a full id names
 *  (Claude Code lists `opus`; a synced transcript says `claude-opus-5-5`;
 *  Antigravity lists `gemini-4-neon` with `efforts` or `Orchestrator` with `variants`). */
export function listedModel(harness: Harness | undefined, id: string | null | undefined): HarnessModel | undefined {
  const models = harness?.models ?? [];
  if (!id) return undefined;
  const exact = models.find((m) => m.id === id);
  if (exact) return exact;
  const byVariant = models.find((m) => m.variants?.some((v) => v.id === id));
  if (byVariant) return byVariant;
  const byResolved = models.find((m) => m.resolved_model === id && m.id !== "default")
    ?? models.find((m) => m.resolved_model === id);
  if (byResolved) return byResolved;
  const aliasOf = (raw: string) => raw.trim().toLowerCase().replace(/^gemini-4-/, "gemini-");
  const byAlias = models.find((m) => aliasOf(m.id) === aliasOf(id));
  if (byAlias) return byAlias;
  const { base, effort } = splitEffortModelId(id);
  if (effort) {
    const byBase = models.find((m) =>
      m.id === base || aliasOf(m.id) === aliasOf(base) || m.label.toLowerCase() === base.toLowerCase(),
    );
    if (byBase) return byBase;
    const baseLower = base.toLowerCase();
    const byNormalizedLabel = models.find((m) =>
      m.label.toLowerCase().replace(/\s+/g, " ") === baseLower.replace(/^gemini\s+4\s+/, "gemini "),
    );
    if (byNormalizedLabel) return byNormalizedLabel;
  }
  const byLabel = models.find((m) => m.label.toLowerCase() === id.trim().toLowerCase());
  if (byLabel) return byLabel;
  const tokens = new Set(id.toLowerCase().split(/[-[\]]/));
  const named = models.filter((m) => tokens.has(m.id.toLowerCase()));
  return named.length === 1 ? named[0] : undefined;
}

/** The matching variant on `model` for `id`, if `model` exposes submenu variants. */
export function listedModelVariant(model: HarnessModel | undefined, id: string | null | undefined): HarnessModelVariant | undefined {
  if (!model?.variants?.length || !id) return undefined;
  return model.variants.find((v) => v.id === id)
    ?? (id === model.id ? model.variants.find((v) => v.default) ?? model.variants[0] : undefined);
}

/** Effort label matching Antigravity's native model menu ("Extra High" instead of "XHigh"). */
export function antigravityEffortLabel(value: string | null | undefined): string {
  const raw = (value ?? "").trim();
  if (!raw) return "";
  if (raw.toLowerCase() === "xhigh") return "Extra High";
  return raw[0].toUpperCase() + raw.slice(1);
}

/** Resolve the effective thinking effort for an effort-bearing harness model. */
export function activeHarnessEffort(
  model: HarnessModel | undefined,
  currentModel: string | null | undefined,
  currentThinking: string | null | undefined,
  active: boolean,
): string {
  const efforts = (model?.efforts ?? []).filter((lv) => lv && lv !== "off" && lv !== "none");
  if (!efforts.length) return "";
  const defaultEffort = (model?.default_effort && efforts.includes(model.default_effort))
    ? model.default_effort
    : efforts[Math.floor(efforts.length / 2)];
  if (!active) return defaultEffort;
  if (currentThinking && efforts.includes(currentThinking)) return currentThinking;
  const embedded = splitEffortModelId(currentModel).effort;
  if (embedded && efforts.includes(embedded)) return embedded;
  return defaultEffort;
}

/** Display name for a harness model id (combining parent + non-default variant, e.g. "Orchestrator · Gemini Neon"). */
export function listedModelLabel(harness: Harness | undefined, id: string | null | undefined): string | undefined {
  const model = listedModel(harness, id);
  if (!model) return undefined;
  const variant = listedModelVariant(model, id);
  if (variant && !variant.default && variant.id !== model.id) {
    return `${model.label} · ${variant.label}`;
  }
  return model.label;
}

/** Brand logo provider for a harness model id, falling back to the harness's own mark. */
export function listedModelProvider(
  harness: Harness | undefined,
  id: string | null | undefined,
  fallback: string | undefined,
): string | undefined {
  const model = listedModel(harness, id);
  if (!model) return fallback;
  const variant = listedModelVariant(model, id);
  return variant?.provider ?? model.provider ?? fallback;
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
  return agents.length || !harness ? agents : [{ id: "default", label: translateText("Default", "默认"), kind: "default", default: true }];
}

/** The query the harness listing of a machine is kept under; null is this computer.
 *  With `only`, that of the one harness a chat runs in. */
export function harnessQueryKey(machineId: string | null, only?: string): readonly unknown[] {
  return ["harnesses", machineId ?? "", ...(only ? [only] : [])] as const;
}
