// The Memory page: the writer's failure is announced above the sections,
// Core shows the injected MEMORY.md with its token budget, Recent shows how
// many records the view keeps, and the Timeline opens on its newest month.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "next/link": "import { createElement } from 'react'; export default ({ href, children, prefetch, ...props }) => createElement('a', { href, ...props }, children);",
  },
  replace: {
    "/components/memory/document.tsx": [
      "import { createElement as h } from 'react';",
      "export const MemoryDocument = ({ title, meta, url, onSaved, onDelete, onRemovedChange }) => h('article', { 'data-document': url }, title, ' ', (meta ?? []).join(' '),",
      "  onSaved && h('button', { type: 'button', 'data-stub': 'saved', onClick: onSaved }, 'saved'),",
      "  onRemovedChange && h('button', { type: 'button', 'data-stub': 'removed', onClick: onRemovedChange }, 'removed'),",
      "  onDelete && h('button', { type: 'button', 'data-stub': 'delete', onClick: () => onDelete() }, 'delete'),",
      "  onDelete && h('button', { type: 'button', 'data-stub': 'delete-removed', onClick: () => onDelete({ removed: true }) }, 'delete removed'));",
    ].join("\n"),
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => true;",
    "/components/ui/select.tsx": [
      "import { createElement as h } from 'react';",
      "export const SimpleSelect = ({ value, onValueChange, options = [], disabled, className, ...rest }) =>",
      "  h('div', { 'data-select': rest['aria-label'] ?? '', 'data-value': value ?? '' },",
      "    options.map((o) => h('button', { key: o.value, type: 'button', 'data-option': o.value, disabled: disabled || o.disabled, onClick: () => onValueChange?.(o.value) }, o.label)));",
    ].join("\n"),
    "/components/ui/toggle-group.tsx": [
      "import { createElement as h, createContext, useContext } from 'react';",
      "const Group = createContext(null);",
      "export const ToggleGroup = ({ value, onValueChange, children, type, variant, size, spacing, className, ...rest }) => h(Group.Provider, { value: { value, onValueChange } }, h('div', { role: 'group', ...rest }, children));",
      "export const ToggleGroupItem = ({ value, children }) => { const group = useContext(Group); return h('button', { type: 'button', 'aria-pressed': String(group.value === value), onClick: () => group.onValueChange(value) }, children); };",
    ].join("\n"),
  },
});
installDom();

const { createElement: h } = await import("react");
const { MemoryPage } = await import("../../../components/memory/index.tsx");
const { writerFailureText } = await import("../../../components/memory/writer-health.tsx");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const reply = (body, headers = {}) => ({ ok: true, status: 200, json: async () => body, headers: { get: (name) => headers[name] ?? null } });

function memoryFetch(overrides = {}) {
  const urls = [];
  const routes = {
    "/api/memory/status": () => reply({ writer: { last_outcome: "success", last_success_at: null, last_failure: null } }),
    "/api/memory/topics": () => reply([]),
    "/api/memory/timeline": () => reply([]),
    "/api/memory/recent": () => reply([]),
    "/api/memory/core": () => reply({ injected_content: "", injected_tokens: 0, budget_tokens: 2000, injection_enabled: true }),
    ...overrides,
  };
  globalThis.fetch = async (url, init) => {
    urls.push(init?.method && init.method !== "GET" ? `${init.method} ${url}` : url);
    const path = url.split("?")[0];
    const route = routes[path] ?? Object.entries(routes).find(([prefix]) => path.startsWith(`${prefix}/`))?.[1];
    if (!route) throw new Error(`unexpected fetch ${url}`);
    return route(url, init);
  };
  return urls;
}

async function renderPage() {
  const view = await render(h(MemoryPage, { embedded: true }));
  await view.act(settle);
  return view;
}
// A rail row's text also holds its trailing count, so match its label span.
const railButton = (view, label) =>
  [...view.container.querySelectorAll("button, a")].find((el) =>
    el.textContent.trim() === label || el.querySelector(".labelText")?.textContent.trim() === label);
async function openTab(view, label) {
  await view.act(async () => { railButton(view, label).click(); await settle(); });
}

afterEach(() => { document.body.innerHTML = ""; });

test("a failed background write is announced with its reason, and a healthy writer shows nothing", async () => {
  memoryFetch();
  let view = await renderPage();
  assert.equal(view.container.querySelector('[role="alert"]'), null);
  await view.unmount();

  memoryFetch({
    "/api/memory/status": () => reply({ writer: { last_outcome: "failure", last_success_at: null, pending_turns: 3, last_failure: { at: "x", reason_code: "MODEL_TIMEOUT", retryable: true } } }),
  });
  view = await renderPage();
  const banner = view.container.querySelector('[role="alert"]');
  assert.match(banner.textContent, /Conversations are not reaching memory: the writer model timed out; retrying on its own/);
  assert.match(banner.textContent, /nothing written yet · 3 turns waiting/);
  await view.unmount();
});

test("the number of waiting turns is a lower bound while some conversations are not counted", async () => {
  const detail = async (writer) => {
    memoryFetch({
      "/api/memory/status": () => reply({ writer: { last_outcome: "failure", last_success_at: null, last_failure: { at: "x", reason_code: "MODEL_TIMEOUT", retryable: true }, ...writer } }),
    });
    const view = await renderPage();
    const shown = view.container.querySelector(".writerBannerDetail").textContent;
    await view.unmount();
    return shown;
  };
  assert.equal(await detail({ pending_turns: 3, pending_turns_unknown: 2 }), "nothing written yet · at least 3 turns waiting");
  assert.equal(await detail({ pending_turns: 3, pending_turns_unknown: 0 }), "nothing written yet · 3 turns waiting");
  assert.equal(await detail({ pending_turns: null }), "nothing written yet");
  assert.equal(await detail({ pending_turns: 0, pending_turns_unknown: 2 }), "nothing written yet");
});

test("Topic files that are not text are named in one row", async () => {
  memoryFetch({
    "/api/memory/status": () => reply({ writer: { last_outcome: "success", last_success_at: null, last_failure: null, not_text: ["topics/career/a.md", "topics/career/b.md", "topics/career/c.md", "topics/career/d.md"] } }),
  });
  const view = await renderPage();
  const rows = [...view.container.querySelectorAll('[role="alert"]')];
  assert.equal(rows.length, 1);
  assert.match(rows[0].textContent, /4 topic files are not text and stay out of memory/);
  assert.match(rows[0].textContent, /career\/a\.md, career\/b\.md, career\/c\.md and 1 more/);
  await view.unmount();
});

test("writing paused for every conversation says why in its own row", async () => {
  memoryFetch({
    "/api/memory/status": () => reply({ writer: { last_outcome: "success", last_success_at: null, last_failure: null, paused: { scope: "credential", reason_code: "MODEL_AUTHENTICATION", reason: "401" } } }),
  });
  const view = await renderPage();
  const rows = [...view.container.querySelectorAll('[role="alert"]')];
  assert.equal(rows.length, 1);
  assert.match(rows[0].textContent, /Writing paused: the writer model's sign-in is no longer valid/);
  await view.unmount();
});

test("the not-text row follows a save or delete of a topic in the editor", async () => {
  for (const action of ["saved", "delete"]) {
    let unreadable = ["topics/career/a.md"];
    memoryFetch({
      "/api/memory/status": () => reply({ writer: { last_outcome: "success", last_success_at: null, last_failure: null, not_text: unreadable } }),
      "/api/memory/topics": () => reply([{ path: "career/a.md", title: "Applications", type: "", size: 1, mtime: 0 }]),
    });
    const view = await renderPage();
    assert.match(view.container.querySelector('[role="alert"]').textContent, /career\/a\.md/);
    await view.act(async () => { railButton(view, "Applications").click(); await settle(); });

    // The person replaces (or deletes) the file; it is text again.
    unreadable = [];
    const control = view.container.querySelector(`[data-stub="${action}"]`);
    assert.ok(control, `the page hears when a ${action} lands`);
    await view.act(async () => { control.click(); await settle(); await settle(); });

    assert.equal(view.container.querySelector('[role="alert"]'), null, action);
    await view.unmount();
  }
});

test("a save that removes a title-only topic, or brings it back, refreshes the topic list", async () => {
  let pages = [{ path: "career/a.md", title: "Applications", type: "", size: 1, mtime: 0 }];
  const urls = memoryFetch({ "/api/memory/topics": () => reply(pages) });
  const view = await renderPage();
  await view.act(async () => { railButton(view, "Applications").click(); await settle(); });
  const listed = () => urls.filter((url) => url.split("?")[0] === "/api/memory/topics").length;
  const before = listed();

  // The server removed the file; the editor stays open on what was typed.
  pages = [];
  await view.act(async () => { view.container.querySelector('[data-stub="removed"]').click(); await settle(); });

  assert.equal(listed(), before + 1);
  assert.equal(railButton(view, "Applications"), undefined);
  assert.ok(view.container.querySelector("[data-document]"));
  await view.unmount();
});

test("deleting a topic its save already removed closes it without asking the server", async () => {
  let pages = [{ path: "career/a.md", title: "Applications", type: "", size: 1, mtime: 0 }];
  const urls = memoryFetch({ "/api/memory/topics": () => reply(pages) });
  const view = await renderPage();
  await view.act(async () => { railButton(view, "Applications").click(); await settle(); });
  pages = [];

  // The file is already gone; a DELETE would answer 404 and leave the editor open.
  await view.act(async () => { view.container.querySelector('[data-stub="delete-removed"]').click(); await settle(); });

  assert.deepEqual(urls.filter((url) => url.startsWith("DELETE ")), []);
  assert.equal(view.container.querySelector("[data-document]"), null);
  await view.unmount();
});

test("an empty personal memory points to Memory settings", async () => {
  memoryFetch();
  const view = await renderPage();
  assert.match(view.container.textContent, /No topics yet/);
  assert.equal(railButton(view, "Open Memory settings").getAttribute("href"), "/settings/memory");
  await view.unmount();
});

test("Core shows the injected MEMORY.md with its token budget, and Source records opens core.md", async () => {
  memoryFetch({
    "/api/memory/core": () => reply({ injected_content: "# Core\n\nAlways answer in English.", injected_tokens: 2500, budget_tokens: 2000, injection_enabled: false, rendered_mtime: 1, mtime: 1, size: 10 }),
  });
  const view = await renderPage();
  await openTab(view, "Core");
  const meter = view.container.querySelector('[role="progressbar"]');
  assert.equal(meter.getAttribute("aria-valuenow"), "2500");
  assert.equal(meter.getAttribute("aria-valuemax"), "2000");
  assert.match(view.container.textContent, /Injection disabled/);
  assert.match(view.container.textContent, /Always answer in English\./);
  assert.equal(railButton(view, "MEMORY.md as injected").getAttribute("aria-pressed"), "true");

  await view.act(() => railButton(view, "Source records").click());
  const document_ = view.container.querySelector("[data-document]");
  assert.equal(document_.getAttribute("data-document"), "/api/memory/core");
  assert.match(document_.textContent, /topics\/core\.md/);
  await view.unmount();
});

test("Core with nothing injected says so", async () => {
  memoryFetch();
  const view = await renderPage();
  await openTab(view, "Core");
  assert.match(view.container.textContent, /No Core memory is currently injected/);
  assert.match(view.container.textContent, /Injection enabled/);
  await view.unmount();
});

test("Recent counts its records against the limit the server reports", async () => {
  memoryFetch({
    "/api/memory/recent": () => reply([
      { memory_id: "a", when: "today", topic_path: "people/ana.md", content: "Ana prefers mornings." },
      { memory_id: "b", when: "today", topic_path: "", content: "Ship on Friday." },
    ], { "X-Memory-Recent-Limit": "25" }),
  });
  const view = await renderPage();
  await openTab(view, "Recent");
  assert.match(view.container.textContent, /2 \/ 25 records/);
  assert.match(view.container.textContent, /today · people\/ana\.md/);
  assert.match(view.container.textContent, /Ship on Friday\./);
  await view.unmount();
});

test("the Timeline opens on the newest year and month, and a day loads its record", async () => {
  const urls = memoryFetch({
    "/api/memory/timeline": (url) => url === "/api/memory/timeline"
      ? reply([
        { date: "2026-08-15", size: 30, mtime: 3 },
        { date: "2026-07-02", size: 20, mtime: 2 },
        { date: "2025-12-31", size: 10, mtime: 1 },
      ])
      : reply({ content: "Met Ana." }),
  });
  const view = await renderPage();
  await openTab(view, "Timeline");
  const expanded = (label) => railButton(view, label)?.getAttribute("aria-expanded");
  assert.equal(expanded("2026"), "true");
  assert.equal(expanded("August"), "true");
  assert.equal(expanded("July"), "false");
  assert.equal(expanded("2025"), "false");
  assert.equal(railButton(view, "December"), undefined, "a closed year hides its months");

  const day = [...view.container.querySelectorAll("button")].find((el) => el.querySelector(".labelText")?.textContent.startsWith("15 "));
  await view.act(async () => { day.click(); await settle(); });
  assert.equal(urls.at(-1), "/api/memory/timeline/2026-08-15");
  assert.match(view.container.textContent, /Met Ana\./);
  await view.unmount();
});

test("writerFailureText maps all 30 MemoryWriteFailureCode values to specific copy", () => {
  const allCodes = [
    "MISSING_SESSION_ID", "SESSION_NODES_UNAVAILABLE", "WRITER_NO_PROGRESS",
    "WRITER_PRECONDITION_FAILED", "MEMORY_PROVIDER_RESOLUTION_FAILED",
    "MODEL_TRANSPORT", "MODEL_RATE_LIMIT", "MODEL_PROVIDER_INTERNAL",
    "MODEL_AUTHENTICATION", "MODEL_AUTHORIZATION", "MODEL_INVALID_REQUEST",
    "MODEL_CONTEXT_LENGTH", "MODEL_CONTENT_POLICY", "MODEL_TIMEOUT",
    "MODEL_FAILURE_UNKNOWN", "APPEND_ONLY_REQUIRED", "COMMIT_REJECTED",
    "CONCURRENT_UPDATE", "EMBEDDING_UNAVAILABLE", "GIT_COMMIT_FAILED",
    "INVALID_ARGUMENT", "INVALID_TOPIC_FORMAT", "MISSING_SOURCE",
    "OUTSIDE_FILE_READ_ONLY", "SOURCE_NOT_ALLOWED", "PATCH_CONFLICT",
    "PATH_OUTSIDE_WORKSPACE", "READ_ONLY_PATH", "TRANSACTION_FAILURE_UNKNOWN",
    "WRITER_FAILURE_UNKNOWN",
  ];
  for (const code of allCodes) {
    const text = writerFailureText(code);
    assert.notEqual(text, "an unexpected error", `${code} fell back to generic text`);
  }
});

test("Core shows dropped blocks, map truncation warning, and Pin/Unpin controls", async () => {
  const pinCalls = [];
  memoryFetch({
    "/api/memory/core": () => reply({
      injected_content: "# Core\n\nAlways reply concisely.",
      injected_tokens: 3400,
      core_injected_tokens: 1800,
      master_tokens: 2400,
      budget_tokens: 2000,
      injection_enabled: true,
      dropped_blocks: ["blk0002"],
      pinned_blocks: ["blk0001"],
      core_blocks: [
        { memory_id: "blk0001", headings: ["Rules"], preview: "Always reply concisely.", tokens: 10, kept: true, pinned: true },
        { memory_id: "blk0002", headings: ["Notes"], preview: "Overflow fact dropped by budget.", tokens: 12, kept: false, pinned: false },
      ],
      map_bytes: 6500,
      map_budget_bytes: 6000,
      map_truncated: true,
      dropped_sections: ["Archive"],
      rendered_mtime: 1,
      mtime: 1,
      size: 20,
    }),
    "/api/memory/core/pin": (_url, init) => {
      pinCalls.push(JSON.parse(init.body));
      return reply({ ok: true, pinned_blocks: ["blk0001", "blk0002"], dropped_blocks: [] });
    },
  });
  const view = await renderPage();
  await openTab(view, "Core");
  const meter = view.container.querySelector('[role="progressbar"]');
  assert.equal(meter.getAttribute("aria-valuenow"), "1800");
  assert.match(view.container.textContent, /1,800 \/ 2,000 tokens/);
  assert.match(view.container.textContent, /1 dropped/);
  assert.match(view.container.textContent, /Map truncated/);
  assert.match(view.container.textContent, /MEMORY\.md map exceeds 6,000 bytes/);

  const toggleItems = [...view.container.querySelectorAll("button")].find((b) => /Core items/.test(b.textContent));
  assert.ok(toggleItems);
  await view.act(async () => { toggleItems.click(); await settle(); });

  const pinBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent.trim() === "Pin");
  assert.ok(pinBtn, "Pin button rendered for unpinned Core block");
  await view.act(async () => { pinBtn.click(); await settle(); await settle(); });
  assert.deepEqual(pinCalls, [{ block_id: "blk0002", pinned: true }]);
  await view.unmount();
});

test("Recall tester runs POST /api/memory/recall, shows scores/filtered hits, and jumps to Topic", async () => {
  const recallPayloads = [];
  memoryFetch({
    "/api/memory/topics": () => reply([{ path: "deploy.md", title: "Deploy", type: "", size: 10, mtime: 1 }]),
    "/api/memory/recall": (_url, init) => {
      recallPayloads.push(JSON.parse(init.body));
      return reply({
        query: "Frankfurt",
        method: "auto",
        resolved_method: "hybrid",
        embedding_model: "all-minilm",
        multilingual: false,
        cjk_bypassed: false,
        results: [
          {
            path: "topics/deploy.md",
            event_id: "dep0001",
            content: "Production deploys to Frankfurt.",
            matched_by: ["bm25", "embedding"],
            final_score: 0.9123,
            coverage: 1.0,
            passed_recall: true,
          },
        ],
        filtered_out: [
          {
            path: "topics/misc.md",
            event_id: "misc01",
            content: "Unrelated low score hit.",
            coverage: 0.1,
            passed_recall: false,
            filter_reason: "coverage 0.10 < 0.35",
          },
        ],
      });
    },
  });
  const view = await renderPage();
  await openTab(view, "Recall");

  const input = view.container.querySelector('input[aria-label="Recall test query"]');
  assert.ok(input);
  const inputPropsKey = Object.keys(input).find((k) => k.startsWith("__reactProps"));
  await view.act(async () => {
    input[inputPropsKey].onChange({ target: { value: "Frankfurt" } });
    await settle();
  });

  const form = view.container.querySelector("form");
  assert.ok(form);
  const formPropsKey = Object.keys(form).find((k) => k.startsWith("__reactProps"));
  await view.act(async () => {
    await form[formPropsKey].onSubmit({ preventDefault() {} });
    await settle();
    await settle();
  });

  assert.equal(recallPayloads.length, 1);
  assert.equal(recallPayloads[0].query, "Frankfurt");
  assert.equal(recallPayloads[0].explain, true);
  assert.match(view.container.textContent, /Production deploys to Frankfurt\./);
  assert.match(view.container.textContent, /1 recalled · 1 filtered out/);

  // Clicking the matched topic link switches to Topics tab and opens deploy.md.
  const topicLink = [...view.container.querySelectorAll("button")].find((b) => b.textContent.includes("topics/deploy.md"));
  assert.ok(topicLink);
  await view.act(async () => { topicLink.click(); await settle(); });
  assert.equal(view.container.querySelector("[data-document]")?.getAttribute("data-document"), "/api/memory/topics/deploy.md");
  await view.unmount();
});

test("Health bar triggers Write now and Organize now actions, and standalone page lists memory spaces", async () => {
  const urls = memoryFetch({
    "/api/memory/spaces": () => reply({
      personal: { id: "default", kind: "personal", name: "Personal", has_memory: true, topic_files: 2, blocks: 5, core_exists: true },
      projects: [{ id: "proj-1", kind: "project", name: "Alpha", has_memory: true, topic_files: 1, blocks: 3, core_exists: false }],
      agents: [],
    }),
    "/api/memory/flush": () => reply({ ok: true, flushed_sessions: ["s1"], pending_found: 1 }),
    "/api/memory/organize": () => reply({ ok: true, report: { changed_files: ["topics/a.md"] } }),
  });

  const view = await render(h(MemoryPage, { embedded: false }));
  await view.act(settle);
  assert.ok(urls.includes("/api/memory/spaces"));

  const healthToggle = [...view.container.querySelectorAll("button")].find((b) => /Writer health/.test(b.textContent));
  assert.ok(healthToggle);
  await view.act(async () => { healthToggle.click(); await settle(); });

  const writeNow = [...view.container.querySelectorAll("button")].find((b) => b.textContent.trim() === "Write now");
  const organizeNow = [...view.container.querySelectorAll("button")].find((b) => b.textContent.trim() === "Organize now");
  assert.ok(writeNow && organizeNow);

  await view.act(async () => { writeNow.click(); await settle(); await settle(); });
  await view.act(async () => { organizeNow.click(); await settle(); await settle(); });

  assert.ok(urls.includes("POST /api/memory/flush"));
  assert.ok(urls.includes("POST /api/memory/organize"));
  await view.unmount();
});
