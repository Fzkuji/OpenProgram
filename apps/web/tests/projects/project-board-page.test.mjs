// The Board tab: an empty board, the columns and their buttons, a refusal that keeps the form open, a conflict, and undo.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  replace: {
    "/lib/net/fetch-client.ts": [
      "export class HttpError extends Error { constructor(message, status, code) { super(message); this.status = status; this.code = code; } }",
      "export const jsonFetch = async (url, init) => globalThis.boardAnswer(url, init?.body ? JSON.parse(init.body) : undefined, HttpError);",
    ].join("\n"),
    "/lib/nav/shallow-nav.ts": "export const pushPath = (path) => { globalThis.boardOpened.push(path); };",
    "/lib/format-utils/toast.ts": "export const showToast = (message, options) => { globalThis.boardToasts.push({ message, ...options }); };",
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
    "/components/ui/dropdown-menu.tsx": [
      "import { createElement as h } from 'react';",
      "const pass = ({ children }) => children;",
      "export const DropdownMenu = pass; export const DropdownMenuTrigger = pass; export const DropdownMenuContent = pass; export const DropdownMenuSeparator = () => null;",
      "export const DropdownMenuItem = ({ children, disabled, onSelect }) => h('button', { type: 'button', role: 'menuitem', disabled, onClick: onSelect }, children);",
    ].join("\n"),
    "/components/ui/dialog.tsx": [
      "import { createElement as h } from 'react';",
      "const pass = ({ children }) => children;",
      "export const Dialog = ({ children }) => h('div', { role: 'dialog' }, children); export const DialogContent = pass; export const DialogHeader = pass; export const DialogDescription = pass; export const DialogFooter = pass;",
      "export const DialogTitle = ({ children }) => h('h2', null, children);",
    ].join("\n"),
    "/components/ui/select.tsx": "export const SimpleSelect = () => null;",
    "/components/ui/switch.tsx": "export const Switch = () => null;",
    "/components/ui/confirm-dialog.tsx": [
      "import { createElement as h } from 'react';",
      "export const ConfirmDialog = ({ title, description, confirmLabel, alternateLabel, onConfirm, onAlternate, onCancel }) => h('div', { role: 'alertdialog' }, h('h2', null, title), description,",
      " h('button', { type: 'button', onClick: onCancel }, 'Cancel'), alternateLabel && h('button', { type: 'button', onClick: onAlternate }, alternateLabel), h('button', { type: 'button', onClick: onConfirm }, confirmLabel));",
    ].join("\n"),
  },
});
installDom();

const { act, createElement: h } = await import("react");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { ProjectBoard } = await import("../../components/projects/board/project-board.tsx");

const task = (id, over = {}) => ({
  id, title: `Task ${id}`, description: "", state: "ready", group: "todo", agent: "", worktree: true, depends_on: [], waiting_for: [],
  parent_id: null, parts: null, session_id: null, agent_name: null, owner: null, started_at: null, ended_at: null, problem_text: "",
  changes: null, result: "", cost_usd: 0, from_agent: false, ...over,
});
const page = (items, over = {}) => ({
  project: { id: "p", name: "Shop", path: "/shop", worktrees: true }, items, limits: { max_parallel: 3, budget_usd: null, auto_start: false, agent_accepts: false },
  spent_usd: 0, running: 0, held: null, coordinator: null, ...over,
});

let clients = [];
async function open(board, refuse = {}) {
  const asked = [];
  globalThis.boardOpened = [];
  globalThis.boardToasts = [];
  globalThis.boardAnswer = async (url, body, HttpError) => {
    const action = url.split("/board/")[1];
    if (!action) return typeof board === "function" ? board() : board;
    if (action === "agents") return { agents: [{ id: "main", name: "Main", kind: "agent" }, { id: "codex", name: "Codex", kind: "outside" }] };
    if (action.startsWith("tasks/")) return { events: [{ kind: "created", note: "", at: 1 }] };
    asked.push([action, body]);
    if (refuse[action]) throw new HttpError(refuse[action].message, 409, refuse[action].code);
    return { item_id: "new", session_id: "s-new" };
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  const view = await render(h(QueryClientProvider, { client }, h(ProjectBoard, { projectId: "p" })));
  await settle();
  return { ...view, asked };
}
const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 30)); });
const button = (label, within = document.body) => [...within.querySelectorAll("button")].find((one) => one.textContent.trim() === label);
const press = async (label, within) => { const found = button(label, within); assert.ok(found, `no button ${label}`); await act(async () => found.click()); await settle(); };
/** A click on a submit button does not submit a form in this DOM. */
const submit = async () => { await act(async () => document.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }))); await settle(); };
const type = async (field, value) => act(async () => {
  if (field.localName === "input") field.type = "text"; // The browser's default is absent here.
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), "value").set.call(field, value);
  field.dispatchEvent(new window.Event("input", { bubbles: true }));
});

afterEach(() => { document.body.innerHTML = ""; for (const client of clients) client.clear(); clients = []; });

test("an empty board says what it is and takes the first task", async () => {
  const { asked } = await open(page([]));
  assert.match(document.body.textContent, /No tasks on this board yet/);
  await press("Add task");
  const dialog = document.querySelector("[role=dialog]");
  assert.equal(button("Add", dialog).disabled, true);
  await type(dialog.querySelector("input"), "Cart");
  await press("Add and start", dialog);
  assert.deepEqual(asked.map(([action]) => action), ["add", "start"]);
  assert.equal(asked[0][1].title, "Cart");
  assert.equal(asked[1][1].item_id, "new");
  assert.equal(document.querySelector("[role=dialog]"), null);
});

test("each column shows its tasks, and a card offers what fits its state", async () => {
  const { asked } = await open(page([
    task("a"), task("b", { state: "waiting", waiting_for: ["a"], depends_on: ["a"] }), task("c", { state: "working", group: "working", session_id: "s1" }),
    task("d", { state: "review", group: "attention", session_id: "s2", result: "It adds up.", changes: { files: 1, names: ["cart.ts"], worktree_status: "active", branch: "op/x" } }),
    task("e", { state: "done", group: "done" }),
  ], { running: 1, spent_usd: 1.5 }));
  const column = (name) => document.querySelector(`section[aria-label="${name}"]`);
  assert.match(column("To do").textContent, /Waits for Task a/);
  assert.match(column("Needs you").textContent, /To review.*1 file changed.*It adds up\./);
  assert.match(document.body.textContent, /1 of 3 running · \$1\.50 spent/);
  await press("Start", column("To do"));
  await press("Stop", column("Working"));
  await press("Open conversation", column("Working"));
  await press("Accept and merge", column("Needs you"));
  assert.deepEqual(asked, [["start", { item_id: "a" }], ["stop", { item_id: "c" }], ["accept", { item_id: "d" }]]);
  assert.deepEqual(globalThis.boardOpened, ["/s/s1"]);
  await press("Move down", document.querySelector("[data-task-id=a]"));
  assert.deepEqual(asked.at(-1), ["move", { item_id: "a", before_id: null }]);
});

test("a conflict is explained, and its agent can be asked to resolve it", async () => {
  const { asked } = await open(page([task("d", { state: "review", group: "attention", session_id: "s2", changes: { files: 1, worktree_status: "active" } })]),
    { accept: { message: "cart.ts changed on both sides", code: "merge_conflict" } });
  await press("Accept and merge");
  const said = document.querySelector("[role=alertdialog]");
  assert.match(said.textContent, /Nothing was merged\. cart\.ts changed on both sides/);
  await press("Let its agent resolve it", said);
  const [action, body] = asked.at(-1);
  assert.equal(action, "send_back");
  assert.match(body.note, /resolve the conflicts/);
});

test("a refusal keeps the form with what was typed", async () => {
  await open(page([task("a", { state: "review", group: "attention", session_id: "s" })]), { send_back: { message: "Its conversation is answering now.", code: "busy" } });
  await press("Send back");
  const dialog = document.querySelector("[role=dialog]");
  await type(dialog.querySelector("textarea"), "Round it");
  await submit();
  assert.match(document.querySelector("[role=dialog]").textContent, /is answering now/);
  assert.equal(document.querySelector("[role=dialog] textarea").value, "Round it");
});

test("removing can be undone, and other failures are said", async () => {
  const { asked } = await open(page([task("a")]), { start: { message: "The board has spent its limit.", code: "budget" } });
  await press("Remove");
  assert.equal(asked.at(-1)[0], "remove");
  await act(async () => globalThis.boardToasts.at(-1).action.run());
  await settle();
  assert.equal(asked.at(-1)[0], "restore");
  await press("Start");
  assert.equal(globalThis.boardToasts.at(-1).message, "The board has spent its limit.");
  assert.equal(globalThis.boardToasts.at(-1).tone, "error");
});

test("a board that cannot be read says why and reads again", async () => {
  let away = true;
  await open(() => { if (away) throw new Error("The Worker is away"); return page([task("a")]); });
  assert.match(document.body.textContent, /could not be read.*The Worker is away/);
  away = false;
  await press("Retry");
  assert.match(document.body.textContent, /Task a/);
});
