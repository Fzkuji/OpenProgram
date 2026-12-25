/** The person's own paired computers (openprogram/operations/own_computers):
 *  the same setup on both, and conversations that move between them. */
import { HttpError, jsonFetch } from "../net/fetch-client.ts";
import { onChanged, onReconnected } from "../net/ws/change-bus.ts";
import { useOwnComputers } from "./own-computers-state.ts";

export * from "./own-computers-state.ts";

export const OWN_COMPUTERS_URL = "/api/own-computers";

export type Text = (en: string, zh: string) => string;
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
  refused: { code: string; message: string } | null;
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
    .catch((error: unknown) => useOwnComputers.setState({ failure: error instanceof Error ? error.message : String(error) }))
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

/** Why an item stays on its computer. */
export function reasonWords(reason: string | undefined, message: string | undefined, name: string, text: Text): string {
  const words: Record<string, string> = {
    key_inside: text("Holds a key; it goes along once keys are shared", "含有密钥；共享密钥后才会一起同步"),
    project_only: text("Belongs to projects of its computer", "属于所在电脑上的项目"),
    paired_sign_in: text("Uses the sign-in of its computer", "使用所在电脑的登录状态"),
    local_service: text("Is a service that runs on its computer", "是在所在电脑上运行的服务"),
    too_large: text("Is too large", "过大"),
    unreadable: text("Cannot be read", "无法读取"),
    program_missing: text("Its program is not on the other computer", "另一台电脑上没有它的程序"),
    folder_missing: text("Its folder is not on the other computer", "另一台电脑上没有它的文件夹"),
    bad_name: text("Its name is not allowed on the other computer's system", "另一台电脑的系统不允许这个名称"),
    name_taken: text("Its name is used by something else there", "这个名称在另一台电脑上已被其他内容使用"),
    invalid: text("The other version does not accept it", "另一台电脑的版本不接受它"),
    unknown: text("Only the newer version of the two has this setting", "只有两台中较新的版本才有这个设置"),
    apart: text("Kept different by you", "由你保留为不同"),
    changed: text("Changed meanwhile; it waits for the next time", "期间有改动，等待下一次同步"),
    failed: text("Could not be written", "无法写入"),
  };
  const said = words[reason ?? ""] ?? reason ?? "";
  return message && ["program_missing", "folder_missing", "invalid", "failed"].includes(reason ?? "") ? `${said}: ${message}` : said || name;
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

/** A refusal or a computer that is away, by its code; the Worker's own words where there is no better one. */
export function errorWords(code: string | null | undefined, message: string | null | undefined, name: string, text: Text): string {
  const words: Record<string, string> = {
    gone: text("It is no longer there.", "它已不存在。"),
    unpaired: text(`This computer is no longer paired with ${name}. Pair it again in Settings > Devices.`, `这台电脑与 ${name} 不再配对。请在“设置 > 设备”中重新配对。`),
    not_asked: text(`Is ${name} yours? Answer that in Settings > Devices first. If nothing is asked there, pair the two again.`,
      `${name} 是你的吗？请先在“设置 > 设备”中回答。如果那里没有提问，请重新配对这两台电脑。`),
    not_mine: text(`${name} is connected with this computer only and is not one of your devices. If it is yours, add it to them in Settings > Devices, or pair the two again.`,
      `${name} 只连接了这台电脑，不在你的设备中。如果它是你的，请在“设置 > 设备”中把它加入，或重新配对。`),
    moving: text("It is on its way to another computer already. Wait for that, or cancel it in Settings > Devices.", "它正在移动到另一台电脑。请等待完成，或在“设置 > 设备”中取消。"),
    unknown: text(`${name} cannot be reached, so it is not known whether the conversation is there already. Cancel it when that computer is on.`,
      `无法连接 ${name}，因此不确定会话是否已在那里。请在那台电脑开启后再取消。`),
    changed: text("The project was changed there meanwhile. Choose again.", "那里的项目期间有改动。请重新选择。"),
    in_the_way: text("A file there that is in no commit, such as one Git ignores, would be replaced, so nothing was changed. Choose a worktree or a new folder.",
      "那里有一个未提交的文件（例如被 Git 忽略的文件）会被替换，因此没有改动任何内容。请选择 worktree 或新文件夹。"),
    switched_off: text(`${name} is switched off in Settings > Devices.`, `${name} 已在“设置 > 设备”中关闭。`),
    offline: text(`${name} cannot be reached. It is off, asleep or in another network.`, `无法连接 ${name}。它可能已关机、休眠或在另一个网络中。`),
    revoked: text(`${name} revoked this computer. Pair it again.`, `${name} 已吊销这台电脑。请重新配对。`),
    old: text(`The OpenProgram on ${name} needs an update first.`, `请先更新 ${name} 上的 OpenProgram。`),
    not_encrypted: text(`${name} is reached without encryption.`, `与 ${name} 的连接没有加密。`),
    no_answer: text(`${name} did not answer.`, `${name} 没有响应。`),
    other_side: text(`${name} already keeps its setup the same as this computer's. Turn it off there first, or leave it to that computer.`,
      `${name} 已经在保持与这台电脑相同的配置。请先在那台电脑上关闭，或由那台电脑继续同步。`),
    private: text("A private conversation is not stored, so it cannot be moved.", "私密会话不会保存，因此无法移动。"),
    running: text("It is working. Stop it or wait until it has answered, then move it.", "它正在工作。请停止它或等它回答完，再移动。"),
    channel: text("It answers messages from a chat app that arrive at its computer, so it stays there.", "它回复的聊天应用消息会送达它所在的电脑，因此不能移动。"),
    empty: text("It has no messages yet. Start a new conversation on the other computer.", "它还没有消息。请在另一台电脑上新建会话。"),
    no_room: text("The disk it goes to has no room for it.", "目标磁盘空间不足。"),
    damaged: text("A file arrived damaged. Try again.", "有文件在传输中损坏。请重试。"),
    folder_taken: text("That folder is already there and not empty. Choose another one.", "该文件夹已存在且不为空。请选择其他文件夹。"),
    bad_folder: text("Enter the whole path of the new folder.", "请输入新文件夹的完整路径。"),
    project_gone: text("The project is no longer on that computer.", "该项目已不在那台电脑上。"),
    too_large: text("The project is larger than 4 GB. Clone it on the other computer first, and let Git ignore large files; or move the conversation alone.",
      "项目超过 4 GB。请先在另一台电脑上克隆它，并让 Git 忽略大文件；或仅移动会话。"),
    arrived: text("The conversation is on the other computer already. Try again, so that this one is marked.",
      "会话已在另一台电脑上。请重试，以便标记这一份。"),
  };
  return words[code ?? ""] ?? (message || text("That did not work.", "操作未成功。"));
}

export function failureWords(error: unknown, name: string, text: Text): string {
  if (error instanceof HttpError) {
    // A refusal the other computer gave its own reason for.
    let reason = "";
    try { reason = String((JSON.parse(error.body ?? "{}") as { reason?: string }).reason ?? ""); } catch { /* no JSON */ }
    return errorWords(reason || error.code, error.message, name, text);
  }
  return error instanceof Error ? error.message : String(error);
}

/** One line on how it stands with a computer. */
export function standingWords(computer: OwnComputer, ago: (at: number) => string, text: Text): string {
  const last = computer.last;
  const parts: string[] = [];
  if (computer.waiting) {
    parts.push(text(`${computer.waiting} ${computer.waiting === 1 ? "item waits" : "items wait"} for your choice`, `${computer.waiting} 项等待你选择`));
  }
  if (last?.error && computer.on) parts.push(errorWords(last.error, last.message, computer.name, text));
  else if (last?.worked_at && computer.on) parts.push(text(`Same setup · checked ${ago(last.checked_at ?? last.worked_at)}`, `配置相同 · ${ago(last.checked_at ?? last.worked_at)}检查过`));
  if (!computer.on) parts.unshift(last ? text("Off. What was shared stays on both.", "已关闭。已共享的内容保留在两台电脑上。") : text("Not shared", "未共享"));
  if (computer.on) parts.push(...(last?.notices ?? []).filter((notice) => notice.startsWith("unreadable")).map((notice) => noticeWords(notice, computer.name, text)));
  if (last?.refused?.length) parts.push(text(`${last.refused.length} could not be written`, `${last.refused.length} 项无法写入`));
  return parts.join(" · ");
}
