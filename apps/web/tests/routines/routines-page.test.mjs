// Routines on the Skills page: the list and what is done with one, a run with
// other inputs, a schedule, and the message that saves a chat as a routine.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const seen = { opened: [], drafts: [], queued: [], confirms: [], agreed: true, paths: [] };
globalThis.__routines = seen;
const pass = "({children})=>children";
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/tabs/navigation/open-session": `
      export const openSession = (id) => globalThis.__routines.opened.push(id);
      export const openNewChat = (options) => { globalThis.__routines.drafts.push(options); return "draft-1"; };`,
    "@/lib/chat/composer-inbox": "export const queueComposerPrompt = (key, prompt) => globalThis.__routines.queued.push([key, prompt]);",
    "@/lib/chat/send/send-queue": `
      export const enqueueMessage = (id, message) => globalThis.__routines.queued.push([id, message.text, "after the run"]);
      export const useSendQueue = { getState: () => ({ drain: (id) => globalThis.__routines.queued.push([id, "drain"]) }) };`,
    "@/lib/nav/navigate": "export const navigate = (path) => globalThis.__routines.paths.push(path);",
    "@/lib/session-store": "export const useSessionStore = { getState: () => ({ runningTasks: { busy: {} } }) };",
    "@/lib/abilities/skills-store": `
      const state = { changes: 0, toggleSkill: async (...args) => { globalThis.__routines.queued.push(args); } };
      export const useSkills = (pick) => pick(state);`,
    "@/lib/abilities/kept-read": `
      export const answered = () => {}; export const readKept = (_key, read) => read(); export const retrySoon = () => {};
      export const isPermanent = (cause) => cause.status === 403;`,
    "@/lib/format-utils/toast": "export const showToast = (message) => globalThis.__routines.queued.push(['toast', message]);",
    "./show-once": "export const ShowOnceButton = () => null;",
    "../chat/recording/saved-recordings": "export const SavedRecordingsSection = () => null;",
  },
  replace: {
    "/components/ui/dialog.tsx": `export const Dialog=({open,children})=>open?children:null; export const DialogContent=${pass}; export const DialogHeader=DialogContent, DialogTitle=DialogContent, DialogDescription=DialogContent, DialogFooter=DialogContent;`,
    "/components/ui/dropdown-menu.tsx": `
      import { createElement } from "react";
      export const DropdownMenu=${pass}; export const DropdownMenuTrigger=${pass}; export const DropdownMenuContent=${pass}; export const DropdownMenuSeparator=()=>null;
      export const DropdownMenuItem=({children,onSelect,asChild})=>asChild?children:createElement("button",{onClick:onSelect},children);`,
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async (asked) => { globalThis.__routines.confirms.push(asked); return globalThis.__routines.agreed; };",
    "/components/ui/select.tsx": "export const SimpleSelect=()=>null;",
    "/components/ui/switch.tsx": "export const Switch=()=>null;",
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children; export const Tooltip = HoverTip, TooltipTrigger = HoverTip; export const TooltipContent = () => null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { RoutinesList } = await import("../../components/routines/routines-list.tsx");
const { useRoutines, saveAsRoutine, openRoutines } = await import("../../lib/routines/routines.ts");

const REPORT = {
  slug: "weekly-report", name: "routines/weekly-report", title: "Weekly report", description: "The numbers of a client.",
  inputs: [{ name: "client", description: "Whose numbers", default: "" }, { name: "week", description: "", default: "last" }],
  step_count: 3, path: "/skills/routines/weekly-report/SKILL.md", enabled: true,
  schedule: { task_id: "t", cron: "0 9 * * 1", enabled: true, inputs: { client: "Ada" }, missing: [], in_conversation: false, next: null },
};
const BACKUP = { ...REPORT, slug: "backup", name: "routines/backup", title: "Backup", description: "Copies.", inputs: [], schedule: null };

let requests = [];
let refuse = null;
let list = 200;
let detail = null;
globalThis.fetch = async (url, init = {}) => {
  const method = init.method ?? "GET";
  requests.push([method, String(url), init.body ? JSON.parse(init.body) : undefined]);
  if (refuse && method !== "GET") return new Response(JSON.stringify(refuse), { status: 400, headers: { "Content-Type": "application/json" } });
  if (list !== 200) return new Response(JSON.stringify({ error: "forbidden" }), { status: list, headers: { "Content-Type": "application/json" } });
  const body = detail && /weekly-report(\/restore)?$/.test(String(url)) ? detail : String(url).endsWith("/run") ? { message: "/routine run weekly-report client=Bo" } : { routines: globalThis.__list };
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
};

afterEach(() => {
  requests = [];
  refuse = null;
  list = 200;
  detail = null;
  for (const key of ["opened", "drafts", "queued", "confirms", "paths"]) seen[key].length = 0;
  document.body.innerHTML = "";
});

const settle = () => new Promise((resolve) => setTimeout(resolve, 10));
const button = (view, label) => [...view.container.querySelectorAll("button")].find((node) =>
  (node.getAttribute("aria-label") ?? node.textContent.trim()) === label);
const press = (view, label) => view.act(async () => {
  const found = button(view, label);
  assert.ok(found, `a button named ${label}`);
  found.dispatchEvent(new window.Event("click", { bubbles: true }));
  await settle();
});
async function open(list, props = {}) {
  globalThis.__list = list;
  const view = await render(h(RoutinesList, { importing: false, onImport() {}, ...props }));
  await view.act(settle);
  return view;
}

test("without a routine the page says what one is and how to get it", async () => {
  let importing = false;
  const view = await open([], { onImport: (on) => { importing = on; } });
  assert.match(view.container.textContent, /No routines yet.*Save as routine/s);
  await press(view, "Import a routine");
  assert.equal(importing, true);
  await view.unmount();
});

test("the list shows schedules, finds by words, and runs one without inputs at once", async () => {
  const view = await open([REPORT, BACKUP, { ...REPORT, slug: "gap", title: "Gap", schedule: { ...REPORT.schedule, missing: ["client"] } }]);
  assert.match(view.container.textContent, /Every Monday at 09:00/);
  assert.match(view.container.textContent, /Scheduled without client/);
  await press(view, "Run Backup");
  assert.deepEqual(requests.at(-1), ["POST", "/api/routines/backup/run", { inputs: {} }]);
  assert.deepEqual(seen.drafts, [{ fresh: true }]);
  assert.deepEqual(seen.queued, [["draft-1", { text: "/routine run weekly-report client=Bo", autoSend: true }]]);
  await view.unmount();
  const found = await open([REPORT, BACKUP], { query: "copies" });
  assert.ok(button(found, "Run Backup") && !button(found, "Run Weekly report"));
  await found.unmount();
});

test("a run asks for the inputs, and says why the Worker refused it", async () => {
  const view = await open([REPORT]);
  await press(view, "Run Weekly report");
  const submit = [...view.container.querySelectorAll("button[type=submit]")].at(-1);
  assert.equal(submit.disabled, true, "client has no default");
  const field = view.container.querySelector("form input");
  const props = field[Object.keys(field).find((key) => key.startsWith("__reactProps"))];
  await view.act(async () => { props.onChange({ target: { value: "Bo" } }); });
  assert.equal(submit.disabled, false);
  refuse = { error: "This routine is switched off." };
  const send = () => view.act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await settle();
  });
  await send();
  assert.match(view.container.querySelector("[role=alert]").textContent, /switched off/);
  refuse = null;
  await send();
  assert.deepEqual(requests.at(-1), ["POST", "/api/routines/weekly-report/run", { inputs: { client: "Bo" } }]);
  assert.equal(view.container.querySelector("form"), null);
  await view.unmount();
});

test("deleting asks first and names the schedule that goes with it", async () => {
  const view = await open([REPORT]);
  seen.agreed = false;
  await press(view, "Delete");
  assert.match(seen.confirms[0].description, /schedule/);
  assert.ok(!requests.some(([method]) => method === "DELETE"));
  seen.agreed = true;
  await press(view, "Delete");
  assert.ok(requests.some(([method, url]) => method === "DELETE" && url === "/api/routines/weekly-report"));
  await view.unmount();
});

test("a device that may not see routines is told so", async () => {
  list = 403;
  const view = await open([REPORT]);
  assert.match(view.container.textContent, /not available here.*Only the owner/s);
  await view.unmount();
  useRoutines.setState({ refused: "" });
});

test("the last change is taken back, and a routine the switch turned off says that its schedule does nothing", async () => {
  detail = { ...REPORT, steps: ["One"], checks: [], corrections: [], other: "", unread: [], secrets: [], text: "# x", sha256: "1", file: "x", previous: true };
  useRoutines.getState().setAsked({ slug: "weekly-report" });
  const view = await open([{ ...REPORT, enabled: false }]);
  assert.match(view.container.textContent, /scheduled runs do nothing/);
  detail = { ...detail, steps: ["The older step"], previous: true };
  await press(view, "Take the last change back");
  assert.ok(requests.some(([method, url]) => method === "POST" && url === "/api/routines/weekly-report/restore"));
  assert.ok([...view.container.querySelectorAll("textarea")].some((field) => field.value === "The older step"));
  await view.unmount();
});

test("a chat is asked to save itself, at once or after its run", () => {
  saveAsRoutine("idle");
  saveAsRoutine("busy");
  assert.deepEqual(seen.queued, [
    ["idle", { text: "/routine save", autoSend: true }], ["busy", "/routine save", "after the run"], ["busy", "drain"],
  ]);
  assert.deepEqual(seen.opened, ["idle", "busy"]);
  openRoutines("backup");
  assert.deepEqual([useRoutines.getState().asked, seen.paths], [{ slug: "backup" }, ["/skills"]]);
  useRoutines.getState().setAsked(null);
});
