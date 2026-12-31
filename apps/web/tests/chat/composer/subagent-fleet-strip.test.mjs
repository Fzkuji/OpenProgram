// Unit & DOM tests for the sticky active Sub-Agent Fleet Strip above the composer:
// 1. Completely invisible (0 DOM nodes / 0 height) when no sub-agents are running
//    or only completed / manual / external-reference cards exist.
// 2. Renders active count, each agent's role/name, StepOrbit, and live `doing` status
//    when 1+ sub-agents (explorer, verifier, background jobs) are running.
// 3. Collapsible via MotionDrawer with `.op-disclosure-chev`.
// 4. Click-to-inspect/jump reveals and expands the matching transcript step row.
// 5. Cancel button dispatches `sendExecutionCancel` and disables while cancelling.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": "const t = (key) => key; const text = (en) => en; const value = { t, text, locale: 'en' }; export const useTranslation = () => value; export const translateText = text;",
    "@/lib/runtime-bridge/session/session-load": "export const sendRuntimeCommand = (payload) => { (globalThis.__fleetRuntimeCommands ??= []).push(payload); return true; };",
    "@/lib/runtime-bridge/session/checkout": "export const checkoutBranch = async (...args) => { (globalThis.__fleetCheckouts ??= []).push(args); return { ok: true }; };",
    "@/lib/runtime-bridge/session/conversations": "export const openSessionAtBranch = async (...args) => { (globalThis.__fleetOpenedSessions ??= []).push(args); };",
    "@/lib/chat/transcript/sub-agent-transcripts": [
      "export const subAgentChatKey = (sid, key) => `${sid}::sub::${key}`;",
      "export const loadSubAgentTranscript = async (_sid, _key, opts) => opts?.headId || null;",
    ].join("\n"),
  },
  replace: {
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
  },
});
installDom({ pathname: "/chat" });

const { createElement: h } = await import("react");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const {
  collectActiveSubAgents,
  hasActiveSubAgents,
} = await import("../../../components/chat/composer/subagent-fleet-model.ts");
const { SubAgentFleetStrip } = await import("../../../components/chat/composer/subagent-fleet-strip.tsx");
const { inspectSubAgent } = await import("../../../components/chat/composer/inspect-sub-agent.ts");
const { applyChatWsMessage } = await import("../../../lib/net/ws/chat-stream.ts");
const { rowToShow } = await import("../../../lib/chat/history/row-to-show.ts");

let view;
function resetSession(sid) {
  const prevOrder = { ...useSessionStore.getState().messageOrder };
  const prevRows = { ...useSessionStore.getState().rowsByView };
  for (const key of Object.keys(prevOrder)) {
    if (key === sid || key.startsWith(`${sid}::sub::`)) delete prevOrder[key];
  }
  for (const key of Object.keys(prevRows)) {
    if (key === sid || key.startsWith(`${sid}::sub::`)) delete prevRows[key];
  }
  useSessionStore.setState({ messageOrder: prevOrder, rowsByView: prevRows });
}

afterEach(async () => {
  await view?.unmount();
  view = undefined;
  resetSession("s-fleet");
  globalThis.__fleetRuntimeCommands = [];
  globalThis.__fleetCheckouts = [];
  globalThis.__fleetOpenedSessions = [];
  for (const el of [...document.querySelectorAll(".tl, .tl-step, [data-fleet-fixture]")]) el.remove();
});

describe("SubAgentFleetStrip visibility, live status, collapse, inspect, and cancel", () => {
  test("renders 0 DOM nodes when no sub-agents are active, ignoring completed and manual attaches", async () => {
    const sid = "s-fleet";
    useSessionStore.setState({
      messageOrder: { ...useSessionStore.getState().messageOrder, [sid]: ["turn-1"] },
      rowsByView: {
        ...useSessionStore.getState().rowsByView,
        [sid]: {
          "turn-1": {
            id: "turn-1",
            role: "assistant",
            attachCards: [
              { id: "c-done", role: "assistant", attach: { label: "explorer", status: "completed", job_id: "j-done" } },
              { id: "c-manual", role: "assistant", attach: { label: "pinned", status: "running", manual: true } },
              { id: "c-ext", role: "assistant", rowKind: "external_reference", attach: { label: "ext", status: "running" } },
            ],
          },
        },
      },
    });

    assert.equal(hasActiveSubAgents(useSessionStore.getState().messageOrder[sid], useSessionStore.getState().rowsByView[sid]), false);
    assert.deepEqual(collectActiveSubAgents(useSessionStore.getState().messageOrder[sid], useSessionStore.getState().rowsByView[sid], sid), []);

    view = await render(h(SubAgentFleetStrip, { sessionId: sid }));
    assert.equal(view.container.innerHTML, "", "completely invisible (0 DOM nodes) when no sub-agents are running");
  });

  test("displays live count, StepOrbit, live doing status, MotionDrawer collapse, inspect jump, and cancel", async () => {
    const sid = "s-fleet";
    const explorerSubKey = `${sid}::sub::job-exp`;
    const verifierSubKey = `${sid}::sub::job-ver`;
    useSessionStore.setState({
      messageOrder: {
        ...useSessionStore.getState().messageOrder,
        [sid]: ["turn-1", "standalone-ver"],
        [explorerSubKey]: ["sub-r1"],
        [verifierSubKey]: ["sub-r2"],
      },
      rowsByView: {
        ...useSessionStore.getState().rowsByView,
        [sid]: {
          "turn-1": {
            id: "turn-1",
            role: "assistant",
            attachCards: [
              {
                id: "card-exp",
                role: "assistant",
                attach: {
                  label: "explorer",
                  status: "running",
                  session_id: sid,
                  job_id: "job-exp",
                  head_id: "head-exp",
                  execution_id: "exec-exp",
                  status_version: 4,
                },
              },
            ],
          },
          "standalone-ver": {
            id: "standalone-ver",
            role: "assistant",
            rowKind: "sub_agent_step",
            attach: {
              label: "verifier",
              status: "cancelling",
              session_id: sid,
              job_id: "job-ver",
              head_id: "head-ver",
              execution_id: "exec-ver",
              status_version: 7,
            },
          },
        },
        [explorerSubKey]: {
          "sub-r1": {
            id: "sub-r1",
            role: "assistant",
            blocks: [{ type: "tool", tool: "grep", input: JSON.stringify({ pattern: "ReviewDiff" }), state: "running" }],
          },
        },
        [verifierSubKey]: {
          "sub-r2": { id: "sub-r2", role: "assistant", blocks: [] },
        },
      },
    });

    assert.equal(hasActiveSubAgents(useSessionStore.getState().messageOrder[sid], useSessionStore.getState().rowsByView[sid]), true);

    view = await render(h(SubAgentFleetStrip, { sessionId: sid }));

    const strip = view.container.querySelector("[data-subagent-fleet]");
    assert.ok(strip);
    assert.equal(strip.getAttribute("data-active-count"), "2");
    assert.match(strip.textContent, /2 active sub-agents/);
    assert.ok(strip.querySelector(".tl-step-orbit"), "renders shared StepOrbit indicator");

    const expRow = strip.querySelector('[data-fleet-agent="job-exp"]');
    const verRow = strip.querySelector('[data-fleet-agent="job-ver"]');
    assert.ok(expRow && verRow);
    assert.match(expRow.querySelector("[data-fleet-doing]").textContent, /Searching|ReviewDiff/i);
    assert.match(verRow.querySelector("[data-fleet-doing]").textContent, /Cancelling/);

    // Cancel dispatches canonical execution.cancel command for running agent; cancelling button is disabled.
    const cancelExp = expRow.querySelector('[aria-label="Cancel explorer"]');
    const cancelVer = verRow.querySelector('[aria-label="Cancelling verifier"]');
    assert.equal(cancelExp.disabled, false);
    assert.equal(cancelVer.disabled, true);
    await view.act(() => cancelExp.click());
    assert.equal(globalThis.__fleetRuntimeCommands.length, 1);
    assert.equal(globalThis.__fleetRuntimeCommands[0].action, "execution.cancel");
    assert.equal(globalThis.__fleetRuntimeCommands[0].execution_id, "exec-exp");
    assert.equal(globalThis.__fleetRuntimeCommands[0].expected_version, 4);

    // Click-to-inspect opens collapsed step row and scrolls it into view.
    let scrolled = false;
    let expandedStep = false;
    const stepFixture = document.createElement("div");
    stepFixture.className = "tl-step";
    stepFixture.setAttribute("data-head-id", "head-exp");
    stepFixture.setAttribute("data-fleet-fixture", "1");
    stepFixture.scrollIntoView = () => { scrolled = true; };
    const stepHead = document.createElement("button");
    stepHead.className = "tl-step-head";
    stepHead.setAttribute("aria-expanded", "false");
    stepHead.addEventListener("click", () => { expandedStep = true; });
    stepFixture.appendChild(stepHead);
    document.body.appendChild(stepFixture);

    await view.act(() => expRow.querySelector('[aria-label="Inspect explorer"]').click());
    assert.equal(scrolled, true, "clicking agent row scrolls its transcript step into view");
    assert.equal(expandedStep, true, "clicking agent row expands collapsed step head");
    assert.equal(stepFixture.classList.contains("dag-flash"), true);

    // Collapsing via header toggles MotionDrawer and shows summary names inline.
    const toggleBtn = strip.querySelector('button[aria-expanded="true"]');
    assert.ok(toggleBtn.querySelector(".op-disclosure-chev"));
    await view.act(() => toggleBtn.click());
    assert.equal(toggleBtn.getAttribute("aria-expanded"), "false");
    assert.equal(strip.querySelector('[data-slot="motion-drawer"]'), null);
    assert.match(toggleBtn.textContent, /explorer, verifier/);
  });

  test("a sub-agent whose transcript was never opened says what it does; one that waits says so; folding is remembered", async () => {
    const sid = "s-fleet";
    const attach = (job, status, prompt) => ({ label: job, status, session_id: sid, job_id: job, prompt });
    useSessionStore.setState({
      messageOrder: { ...useSessionStore.getState().messageOrder, [sid]: ["turn-1"] },
      rowsByView: { ...useSessionStore.getState().rowsByView, [sid]: { "turn-1": { id: "turn-1", role: "assistant", attachCards: [
        { id: "c1", role: "assistant", attach: attach("one", "running", "\nCheck the login page\nand more") },
        { id: "c2", role: "assistant", attach: attach("two", "queued", "Check the settings") },
      ] } } },
    });
    localStorage.removeItem("openprogram.subagent-strip-folded");
    view = await render(h(SubAgentFleetStrip, { sessionId: sid }));
    const doing = (job) => view.container.querySelector(`[data-fleet-agent="${job}"] [data-fleet-doing]`).textContent;
    assert.match(view.container.textContent, /1 active sub-agent · 1 queued/);
    assert.equal(doing("one"), "Check the login page", "its task until it is heard of");
    assert.equal(doing("two"), "Queued");
    assert.match(view.container.querySelector("[data-fleet-rows]").className, /max-h-/);

    const frame = (event) => applyChatWsMessage({ type: "chat_response", data: {
      type: "stream_event", session_id: sid, msg_id: "job-turn", row_id: "job-reply", job_id: "one", event,
    } });
    await view.act(() => frame({ type: "tool_preparing", tool_call_id: "t1", tool: "read", phase: "ready",
      target_hint: "/a/login.py", input: JSON.stringify({ path: "/a/login.py" }) }));
    assert.match(doing("one"), /Reading .*login\.py/);
    await view.act(() => frame({ type: "text", text: "Done" }));
    assert.equal(doing("one"), "Writing the reply");

    await view.act(() => view.container.querySelector('button[aria-expanded="true"]').click());
    await view.unmount();
    view = await render(h(SubAgentFleetStrip, { sessionId: sid }));
    assert.equal(view.container.querySelector("[data-fleet-rows]"), null, "still folded after coming back");
    localStorage.removeItem("openprogram.subagent-strip-folded");
  });

  test("inspectSubAgent waits for collapsed .tl strip to mount step asynchronously, and avoids dangling rowToShow on fallback", async () => {
    // 1. Collapsed `.tl[data-open="0"]` strip opens asynchronously after `.tl-toggle` click.
    const tl = document.createElement("div");
    tl.className = "tl";
    tl.setAttribute("data-open", "0");
    tl.setAttribute("data-subagent-heads", "head-async");
    tl.setAttribute("data-fleet-fixture", "1");
    const toggle = document.createElement("button");
    toggle.className = "tl-toggle";
    let scrolled = false;
    let expandedStep = false;
    toggle.addEventListener("click", () => {
      tl.setAttribute("data-open", "1");
      setTimeout(() => {
        const step = document.createElement("div");
        step.className = "tl-step";
        step.setAttribute("data-head-id", "head-async");
        step.scrollIntoView = () => { scrolled = true; };
        const headBtn = document.createElement("button");
        headBtn.className = "tl-step-head";
        headBtn.setAttribute("aria-expanded", "false");
        headBtn.addEventListener("click", () => { expandedStep = true; });
        step.appendChild(headBtn);
        tl.appendChild(step);
      }, 20);
    });
    tl.appendChild(toggle);
    document.body.appendChild(tl);

    await inspectSubAgent(
      {
        key: "job-async",
        cardId: "card-async",
        anchorId: "turn-async",
        name: "explorer",
        status: "running",
        targetSessionId: "s-fleet",
        headId: "head-async",
        jobId: "job-async",
        executionId: "",
        startedAtMs: null,
        prompt: "",
      },
      "s-fleet",
    );
    assert.equal(scrolled, true, "waited for async drawer render and scrolled step into view");
    assert.equal(expandedStep, true, "expanded step head after collapsed strip opened");
    tl.remove();

    // 2. Off-window fallback checks out branch without leaving dangling rowToShow.subAgent.
    rowToShow.subAgent = null;
    await inspectSubAgent(
      {
        key: "job-off",
        cardId: "card-off",
        anchorId: "turn-off",
        name: "verifier",
        status: "running",
        targetSessionId: "s-fleet",
        headId: "head-off",
        jobId: "job-off",
        executionId: "",
        startedAtMs: null,
        prompt: "",
      },
      "s-fleet",
    );
    assert.equal(rowToShow.subAgent, null, "does not dangle parent-return rowToShow.subAgent on fallback");
    assert.deepEqual(globalThis.__fleetCheckouts, [["s-fleet", "head-off"]]);
  });
});
