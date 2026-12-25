/** The person's own paired computers (openprogram/operations/own_computers):
 *  the same setup on both, and conversations that move between them. */
import { agoText, type Text } from "../i18n/format.ts";
import { jsonFetch } from "../net/fetch-client.ts";
import { onChanged, onReconnected } from "../net/ws/change-bus.ts";
import { useOwnComputers } from "./own-computers-state.ts";

export * from "./own-computers-state.ts";

export const OWN_COMPUTERS_URL = "/api/own-computers";

export type { Text };
export type ItemKind = "settings" | "skills" | "commands" | "mcp" | "instructions" | "models" | "keys";
/** In the order they are shown. */
export const ITEM_KINDS: readonly ItemKind[] = ["settings", "skills", "commands", "mcp", "instructions", "models", "keys"];
/** What a person says of one item: this computer's, the other's, or a different one on each. */
export type ItemChoice = "here" | "there" | "apart";

export interface Refusal { id: string; label: string; label_zh?: string; reason: string; message?: string }
export interface LastRun {
  at: number;
  /** When something was last carried over. */
  worked_at?: number;
  /** When the two were last compared. */
  checked_at?: number;
  run?: string;
  sent?: number;
  fetched?: number;
  waiting?: string[];
  removals?: number;
  refused?: Refusal[];
  notices?: string[];
  undone?: number;
  error?: string;
  message?: string;
  message_zh?: string;
}
export interface OwnComputer {
  id: string;
  name: string;
  enabled: boolean;
  on: boolean;
  kinds: ItemKind[];
  last: LastRun | null;
  /** Items that wait for a choice. */
  waiting: number;
  /** Items kept different. */
  apart: number;
}
export interface SetupRun {
  id: string;
  machine_id: string;
  name: string;
  at: number;
  undone: boolean;
  sent: number;
  fetched: number;
  /** The other computer carried it out here. */
  from_there: boolean;
  items: { label: string; label_zh?: string; removed?: boolean }[];
}
export type MoveState = "running" | "done" | "failed" | "cancelled" | "interrupted";
export interface Move {
  id: string;
  session_id: string;
  machine_id: string;
  name: string;
  way: MoveWay;
  title: string;
  state: MoveState;
  stage: "packing" | "sending" | "arriving" | "leaving" | "done";
  done: number;
  total: number;
  at: number;
  error?: string | null;
  message?: string | null;
  message_zh?: string | null;
  new_session_id?: string;
  /** False: it went on where it was meanwhile, so it is on both. */
  archived?: boolean;
  /** The files changed after they were sent, in a move that a restart completed. */
  files_changed?: boolean;
  /** The person went on with the copy it came from after all. */
  used_again?: boolean;
  project?: { name: string; folder: string; how: string; branch?: string; ignored?: { written: string[]; kept: string[] } } | null;
}
/** To the paired computer, or from there to this one. */
export type MoveWay = "there" | "here";
export interface OwnComputersState {
  /** The paired computers that are the person's own. */
  computers: OwnComputer[];
  /** Paired ones of which nobody has said yet whose they are. */
  not_asked?: { id: string; name: string }[];
  runs: SetupRun[];
  moves: Move[];
  gives_keys: boolean;
}

export interface CompareRow {
  id: string;
  kind: ItemKind;
  name: string;
  label: string;
  label_zh?: string;
  action: "send" | "fetch" | "choose" | "stay";
  here: string;
  there: string;
  on_here: boolean;
  on_there: boolean;
  secrets: string[];
  reason?: string;
  reason_text?: string;
  reason_text_zh?: string;
  message?: string;
}
export interface Comparison { name: string; kinds: ItemKind[]; rows: CompareRow[]; same: number; notices: string[]; other_side: boolean }

export interface ProjectChoice {
  how: "forward" | "worktree" | "new" | "none";
  project_id?: string;
  name?: string;
  path?: string;
  tree?: string;
  /** Uncommitted changes in the project there. */
  changes?: number;
  /** Files that go along although Git ignores them. */
  ignored?: string[];
}
export interface MovePlan {
  session_id: string;
  machine_id: string;
  way: MoveWay;
  title: string;
  name: string;
  size: number;
  refused: { code: string; message: string; message_zh: string } | null;
  project: { kind: string; project?: string; folder?: string; branch?: string; changed?: number; untracked?: number; files?: number; bytes?: number };
  /** Single files Git ignores, which can go along; none where the connection is not encrypted. */
  ignored_files?: { path: string; size: number }[];
  choices: ProjectChoice[];
  notes: { code: string; text: string; text_zh: string }[];
}

const send = <T>(path: string, method: string, body?: unknown): Promise<T> =>
  jsonFetch<T>(`${OWN_COMPUTERS_URL}${path}`, { method, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
const machine = (id: string) => `/machines/${encodeURIComponent(id)}`;

export const compareSetup = (id: string, kinds?: ItemKind[]) => send<Comparison>(`${machine(id)}/compare`, "POST", { kinds });
export const itemDifference = (id: string, item: string) => send<{ here: string; there: string }>(`${machine(id)}/difference`, "POST", { item });
export const sameSetup = (id: string, body: { kinds?: ItemKind[]; choices?: Record<string, ItemChoice>; on?: boolean } = {}) =>
  send<LastRun>(`${machine(id)}/sync`, "POST", body);
export const keepSameSetup = (id: string, on: boolean) => send<OwnComputersState>(machine(id), "PATCH", { on });
export const undoSetupRun = (run: string) => send<{ undone: number; kept: string[] }>(`/runs/${run}/undo`, "POST");
export const planMove = (sessionId: string, machineId: string, way: MoveWay) =>
  send<MovePlan>("/moves/plan", "POST", { session_id: sessionId, machine_id: machineId, way });
export const startMove = (sessionId: string, machineId: string, way: MoveWay, choice: ProjectChoice | null) =>
  send<Move>("/moves", "POST", { session_id: sessionId, machine_id: machineId, way, choice });
export const moveAgain = (id: string) => send<Move>(`/moves/${id}/again`, "POST");
export const cancelMove = (id: string) => send<Move>(`/moves/${id}/cancel`, "POST");
export const stayHere = (sessionId: string) => send<{ session_id: string }>("/stay", "POST", { session_id: sessionId });

// --- what the pages show -----------------------------------------------------------

let reading: Promise<void> | null = null;
let again = false;
let following = false;

/** Reads the state, and from then on whenever the Worker says that it changed. */
export function loadOwnComputers(): Promise<void> {
  if (!following) {
    following = true;
    onChanged("own.computers", () => void loadOwnComputers());
    onReconnected(() => void loadOwnComputers());
  }
  if (reading) { again = true; return reading; }
  reading = jsonFetch<OwnComputersState>(OWN_COMPUTERS_URL)
    .then((state) => useOwnComputers.setState({ state, failure: "" }))
    .catch((error: unknown) => useOwnComputers.setState({ failure: failureWords(error) }))
    .finally(() => {
      reading = null;
      if (again) { again = false; void loadOwnComputers(); }
    });
  return reading;
}

/** Follow one move until it is over. */
export const moveOf = (state: OwnComputersState | null, id: string | undefined): Move | undefined =>
  id ? state?.moves.find((move) => move.id === id) : undefined;

export const isOver = (move: Move): boolean => move.state !== "running";

export function movePercent(move: Move): number {
  if (move.stage === "packing") return 0;
  if (move.stage !== "sending") return 100;
  return move.total ? (100 * move.done) / move.total : 0;
}

// --- in words ---------------------------------------------------------------------------

export function kindWords(kind: ItemKind, text: Text): string {
  return {
    settings: text("Settings", "设置"), skills: text("Skills", "技能"), commands: text("Commands", "命令"),
    mcp: text("MCP servers", "MCP 服务器"), instructions: text("Instructions", "指令"),
    models: text("Model services", "模型服务"), keys: text("Keys", "密钥"),
  }[kind];
}

/** Why an item stays on its computer; what is missing or was refused there follows. */
export function reasonWords(row: CompareRow, text: Text): string {
  const reason = row.reason_text ?? "";
  const words = text(reason.charAt(0).toUpperCase() + reason.slice(1), row.reason_text_zh ?? "") || row.reason || "";
  return row.message ? `${words}: ${row.message}` : words;
}

export function noticeWords(notice: string, name: string, text: Text): string {
  if (notice === "keys_off") {
    return text(`${name} does not give out its keys. Allow it there in Settings > Security: “Let my paired computers copy the keys here”.`,
      `${name} 不提供它的密钥。请在那台电脑的“设置 > 安全”中打开“允许我配对的电脑复制这里的密钥”。`);
  }
  if (notice === "not_mine_there") {
    return text(`Keys are left out: this computer is not among your devices on ${name}. Say there in Settings > Devices that it is yours.`,
      `未包含密钥：在 ${name} 上，这台电脑不在你的设备中。请在那台电脑的“设置 > 设备”中确认它是你的。`);
  }
  if (notice === "not_encrypted") {
    return text(`Keys are left out: ${name} is reached without encryption. Switch on Anywhere there in Settings > Devices, and pair again.`,
      `未包含密钥：与 ${name} 的连接没有加密。请在那台电脑的“设置 > 设备”中打开“任何地方”，然后重新配对。`);
  }
  const [what, kind] = notice.split(":");
  if (kind && (what === "unreadable_here" || what === "unreadable_there")) {
    const words = kindWords(kind as ItemKind, text) ?? kind;
    return what === "unreadable_here"
      ? text(`${words}: the file on this computer is damaged, so nothing of it is changed on either one.`, `${words}：这台电脑上的文件已损坏，因此两台电脑上都不会改动。`)
      : text(`${words}: the file on ${name} is damaged, so nothing of it is changed on either one.`, `${words}：${name} 上的文件已损坏，因此两台电脑上都不会改动。`);
  }
  return notice;
}

/** The Worker's sentence about a refusal or a computer that is away. */
export const said = ({ message, message_zh }: { message?: string | null; message_zh?: string | null }, text: Text): string =>
  text(message ?? "", message_zh || message || "");

/** Paired computers of which nobody has said yet whose they are: nothing is asked of them, so the Worker has said nothing. */
export const notAskedWords = (names: string, text: Text): string =>
  text(`Is ${names} yours? Answer that in Settings > Devices first. If nothing is asked there, pair the two again.`,
    `${names} 是你的吗？请先在“设置 > 设备”中回答。如果那里没有提问，请重新配对这两台电脑。`);

/** A refused request brings its sentence in the page's language. */
export const failureWords = (error: unknown): string => error instanceof Error ? error.message : String(error);

/** One line on how it stands with a computer. */
export function standingWords(computer: OwnComputer, text: Text): string {
  const last = computer.last;
  const parts: string[] = [];
  if (computer.waiting) {
    parts.push(text(`${computer.waiting} ${computer.waiting === 1 ? "item waits" : "items wait"} for your choice`, `${computer.waiting} 项等待你选择`));
  }
  if (last?.error && computer.on) parts.push(said(last, text));
  else if (last?.worked_at && computer.on) parts.push(text(`Same setup · checked ${agoText(text, last.checked_at ?? last.worked_at)}`, `配置相同 · ${agoText(text, last.checked_at ?? last.worked_at)}检查过`));
  if (!computer.on) parts.unshift(last ? text("Off. What was shared stays on both.", "已关闭。已共享的内容保留在两台电脑上。") : text("Not shared", "未共享"));
  if (computer.on) parts.push(...(last?.notices ?? []).filter((notice) => notice.startsWith("unreadable")).map((notice) => noticeWords(notice, computer.name, text)));
  if (last?.refused?.length) parts.push(text(`${last.refused.length} could not be written`, `${last.refused.length} 项无法写入`));
  return parts.join(" · ");
}
