// Focused tests for Round 2 Wave 2 Domain R2-06 (History, Projects, Memory & Settings):
// - DATA-01: RoutingOverview mounts an outer @container wrapper for @container / @max-[560px] rules
// - DATA-04: Token Usage resolveCategoryIndex() maps sub-kinds (memory:organize -> memory) & neutral fallback
// - DATA-07: ChatsPage Organize bar disables bulk Move at 0 selected, toggles Select all / Deselect all, concentric rounded-2xl
// - DATA-10: ProviderCard CredentialRow has zero nested interactive buttons & keeps fix/open sibling actions isolated
// - DATA-12: MachinesSettings machineSummaries() disambiguates identical remote device names + endpoints with short ID
// - DATA-13: PairingCode surfaces fetch error with Retry button; AddDeviceDialog unifies Back + Submit in one DialogFooter
// - DATA-06 / DATA-08 / DATA-09 / DATA-17 / DATA-18 / DATA-20 / SHL2-05 / SHL2-11 / SHL2-13 / DATA-23 / DATA-26 contracts
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";
import { STATES, UI_STUBS, fakeFetch, settle } from "../_support/provider-fixtures.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "import { createElement as h } from 'react'; export default ({ href, children, prefetch, ...p }) => h('a', { href, ...p }, children);",
    "next/navigation": "export const useRouter = () => ({ push() {} }); export const useSearchParams = () => new URLSearchParams(); export const usePathname = () => '/history';",
    "@tanstack/react-query": "export * from '@tanstack/query-core'; export const queryOptions = (x) => x; export const useQueryClient = () => ({ invalidateQueries() {} }); export const useQuery = () => ({ data: null, isLoading: false, isFetching: false, isError: false, refetch: async () => {} });",
  },
  replace: {
    ...UI_STUBS,
    "/components/ui/dialog.tsx": `import { createElement as h } from "react";
      export const Dialog = ({ open, children }) => (open ? h("div", { role: "dialog" }, children) : null);
      export const DialogContent = ({ children, ...p }) => h("div", p, children);
      export const DialogHeader = ({ children, ...p }) => h("div", { "data-slot": "dialog-header", ...p }, children);
      export const DialogTitle = ({ children, ...p }) => h("h2", p, children);
      export const DialogDescription = ({ children, ...p }) => h("p", p, children);
      export const DialogFooter = ({ children, ...p }) => h("div", { "data-slot": "dialog-footer", ...p }, children);`,
    "/components/ui/toggle-group.tsx": `import { createElement as h, createContext, useContext } from "react";
      const Group = createContext(null);
      export const ToggleGroup = ({ value, onValueChange, children, className, type, variant, size, spacing, ...p }) =>
        h(Group.Provider, { value: { value, onValueChange } }, h("div", { role: "group", className, ...p }, children));
      export const ToggleGroupItem = ({ value, children, className }) => {
        const g = useContext(Group);
        return h("button", { type: "button", className, "aria-pressed": String(g.value === value), onClick: () => g.onValueChange?.(value) }, children);
      };`,
    "/components/ui/select.tsx": `import { createElement as h } from "react";
      export const SimpleSelect = ({ value, options = [], onValueChange, disabled, "aria-label": label }) =>
        h("select", { "aria-label": label, value, disabled: Boolean(disabled), onChange: (e) => onValueChange?.(e.target.value) },
          options.map((o) => h("option", { key: o.value, value: o.value }, o.label)));`,
    "/components/ui/qr-code.tsx": `import { createElement as h } from "react"; export const QrCode = ({ value, label }) => h("div", { "data-qr": value, "aria-label": label });`,
    "/components/ui/copy-button.tsx": `import { createElement as h } from "react"; export const CopyButton = ({ value, label }) => h("button", { type: "button", "aria-label": label, "data-copy": value }, "Copy");`,
    "/components/ui/checkbox.tsx": `import { createElement as h } from "react"; export const Checkbox = ({ checked, onCheckedChange, ...p }) => h("input", { type: "checkbox", checked: Boolean(checked), onChange: (e) => onCheckedChange?.(e.target.checked), ...p });`,
    "/components/ui/confirm-dialog.tsx": `export const ConfirmDialog = () => null; export const confirmAction = async () => true;`,
    "/lib/net/fetch-client.ts": `export class HttpError extends Error {} export const jsonFetch = async (url, init) => {
      const r = await globalThis.fetch(url, init);
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    };`,
    "/lib/net/ws/ws-request.ts": `export const wsRequest = async () => ({ ok: true }); export const wsFire = () => true; export const wsListen = () => () => {};`,
    "/lib/session-store/index.ts": `const store = {
        conversations: {
          c1: { id: "c1", title: "First chat", updated_at: 1000, created_at: 1000 },
          c2: { id: "c2", title: "Second chat", updated_at: 900, created_at: 900 },
        },
        runningTasks: {},
        archivedLoaded: true,
        hasMoreSessions: false,
        setComposerInputFor() {},
      };
      export const useSessionStore = (sel) => sel(store);
      useSessionStore.getState = () => store;
      useSessionStore.subscribe = () => () => {};
      export const selectRow = () => null;`,
    "/lib/session-store/conversation-table.ts": `export const conversationRows = (map) => Object.values(map ?? {});`,
    "/lib/session-store/conversation-views.ts": `export const activityTs = (c) => c.updated_at ?? 0; export const createdTs = (c) => c.created_at ?? 0; export const sortByActivityDesc = (a, b) => (b.updated_at ?? 0) - (a.updated_at ?? 0);`,
    "/lib/tabs/center-tabs-store.ts": `export const useCenterTabs = { getState: () => ({ openSessionTab: () => {} }) };`,
    "/lib/nav/shallow-nav.ts": `export const pushPath = () => {};`,
    "/lib/net/ws/session-list-requests.ts": `export const requestMoreSessions = () => {};`,
    "/lib/runtime-bridge/session/session-load.ts": `export const sendRuntimeCommand = () => true; export const exclusiveSessionRead = () => false; export const cancelViewReads = () => {}; export const requestSessionLoad = async () => null;`,
    "/lib/tabs/navigation/open-session.ts": `export const openSession = () => {}; export const openNewChat = () => "draft";`,
    "/lib/format-utils/toast.ts": `export const showToast = () => {};`,
    "/lib/format-utils/clipboard.ts": `export const copyText = async () => true;`,
  },
});
installDom();

const { createElement: h } = await import("react");
const { resolveCategoryIndex, catColor } = await import("../../components/settings/token-usage/index.tsx");
const { RoutingOverview } = await import("../../components/settings/providers/routing-overview.tsx");
const { CompanyCard } = await import("../../components/settings/providers/status/provider-card.tsx");
const { companyGroups } = await import("../../components/settings/providers/status/model.ts");
const { machineSummaries } = await import("../../components/settings/machines-settings.tsx");
const { PairingCode } = await import("../../components/settings/devices/pairing-code.tsx");
const { AddDeviceDialog } = await import("../../components/settings/devices/add-device-dialog.tsx");
const { ChatsPage } = await import("../../components/chats/chats-page.tsx");
const { SearchProvidersSection } = await import("../../components/settings/search-providers/index.tsx");
const { setCachedSettings } = await import("../../lib/prefs/settings-cache.ts");
const { SEARCH_PROVIDERS_URL } = await import("../../lib/settings/settings-urls.ts");

const read = (rel) => readFileSync(new URL(`../../${rel}`, import.meta.url), "utf8");
const enText = (en) => en;

afterEach(() => {
  document.body.innerHTML = "";
});

describe("DATA-01: RoutingOverview container-query ancestor", () => {
  test("wraps content in an outer @container element so @max-[560px] and @container rules fire", async () => {
    fakeFetch({
      "GET /api/routing/overview": {
        now: 1700000000,
        window: "live",
        sessions: [],
        idle_sessions: 0,
        models: [],
        accounts: {},
        events: [],
        stats: { requests: 0, reroutes: 0, live: 0 },
      },
    });
    const view = await render(h(RoutingOverview, { providers: [], onSelectProvider: () => {} }));
    try {
      await settle(view);
      const outer = view.container.firstElementChild;
      assert.ok(outer.className.includes("@container"), "outer wrapper establishes container-type: inline-size");
      const inner = outer.firstElementChild;
      assert.ok(inner.className.includes("@max-[560px]:px-3"), "inner root queries its @container ancestor");
      assert.ok(inner.querySelector('[role="note"]').className.includes("@max-[560px]:flex"));
    } finally {
      await view.unmount();
    }
  });
});

describe("DATA-04: Token Usage prefix-based category color matching", () => {
  test("matches exact categories, colon-delimited sub-kinds, and returns -1 for unknown rows", () => {
    const categories = ["chat", "memory", "agent"];
    assert.equal(resolveCategoryIndex("chat", categories), 0);
    assert.equal(resolveCategoryIndex("memory:organize", categories), 1);
    assert.equal(resolveCategoryIndex("memory:write", categories), 1);
    assert.equal(catColor(resolveCategoryIndex("memory:organize", categories)), catColor(1));
    assert.equal(resolveCategoryIndex("unknown:task", categories), -1);
    assert.equal(resolveCategoryIndex("", categories), -1);
    const css = read("components/settings/token-usage/usage.module.css");
    assert.match(css, /\.barFill\s*\{[^}]*background:\s*var\(--text-muted\)/);
  });
});

describe("DATA-07: ChatsPage bulk Organize bar controls & concentric geometry", () => {
  test("disables Move to project at 0 selected, toggles Select all / Deselect all, and uses concentric rounded-2xl p-2", async () => {
    const view = await render(
      h(ChatsPage, {
        embedded: true,
        rail: false,
        projectId: "p1",
        projects: [
          { id: "p1", name: "Alpha" },
          { id: "p2", name: "Beta" },
        ],
      }),
    );
    try {
      await settle(view);

      const findBtn = (label) => [...view.container.querySelectorAll("button")].find((b) => b.textContent.trim() === label);
      await view.act(() => findBtn("Organize").click());

      const countSpan = [...view.container.querySelectorAll("span")].find((s) => s.textContent.trim() === "0 selected");
      const bar = countSpan?.parentElement;
      assert.ok(bar, "organize bar renders");
      assert.ok(bar.className.includes("rounded-2xl") && bar.className.includes("p-2"), "organize bar uses concentric rounded-2xl p-2");

      const moveSelect = bar.querySelector('select[aria-label="Move to project"]');
      assert.ok(moveSelect, "Move to project select renders");
      assert.equal(moveSelect.disabled, true, "Move to project is disabled with 0 selected");
      assert.equal(findBtn("Archive").disabled, true);
      assert.equal(findBtn("Delete").disabled, true);

      await view.act(() => findBtn("Select all").click());
      assert.ok(bar.textContent.includes("2 selected"));
      assert.equal(moveSelect.disabled, false, "Move to project enables once chats are selected");
      const deselectBtn = findBtn("Deselect all");
      assert.ok(deselectBtn, "Select all toggles to Deselect all when all chats are selected");

      await view.act(() => deselectBtn.click());
      assert.ok(bar.textContent.includes("0 selected"));
      assert.equal(moveSelect.disabled, true, "Move to project disables again after Deselect all");
    } finally {
      await view.unmount();
    }
  });
});

describe("DATA-10: ProviderCard CredentialRow has zero nested buttons", () => {
  test("fix button and row open button are siblings and invoke independent handlers", async () => {
    const opened = [];
    const [group] = companyGroups([STATES.signedOut]);
    const view = await render(
      h(CompanyCard, {
        group,
        now: 1700000000,
        onOpen: (id, fix, cred) => opened.push([id, fix ?? null, cred ?? null]),
        onConnect: () => {},
        onAddCredential: () => {},
      }),
    );
    const card = view.container.firstElementChild;
    assert.equal(card.querySelectorAll("button button, [role=button] button").length, 0, "no button nested inside another interactive control");
    const credRow = card.querySelector("[data-cred-row]");
    assert.equal(credRow.tagName, "DIV", "split row container with fix button is a non-interactive div");
    assert.equal(credRow.getAttribute("role"), null);
    const buttons = [...credRow.querySelectorAll(":scope > button, :scope > [data-tip] > button")];
    assert.equal(buttons.length, 2, "row open button and fix button are siblings");

    await view.act(() => buttons[0].click());
    assert.deepEqual(opened, [["google", null, null]]);

    await view.act(() => buttons[1].click());
    assert.deepEqual(opened, [["google", null, null], ["google", "sign_in", "google-key"]]);
    await view.unmount();
  });
});

describe("DATA-12: MachinesSettings duplicate remote device disambiguation", () => {
  test("appends short ID only when two remote machines collide on name and summary", () => {
    const m1 = {
      id: "aaa11111bbbb",
      name: "Omen",
      connection: { kind: "openprogram", label: "OpenProgram", known: true, where: "http://192.168.0.105:18100" },
    };
    const m2 = {
      id: "ccc22222dddd",
      name: "Omen",
      connection: { kind: "openprogram", label: "OpenProgram", known: true, where: "http://192.168.0.105:18100" },
    };
    const unique = {
      id: "eee33333ffff",
      name: "Studio",
      connection: { kind: "openprogram", label: "OpenProgram", known: true, where: "http://192.168.0.108:18100" },
    };
    const map = machineSummaries([m1, m2, unique], [], "en", enText);
    assert.notEqual(map.get(m1.id), map.get(m2.id));
    assert.match(map.get(m1.id), /#aaa11111$/);
    assert.match(map.get(m2.id), /#ccc22222$/);
    assert.doesNotMatch(map.get(unique.id), /#eee33333/);
  });
});

describe("DATA-13 & PROD-10: PairingCode error recovery & AddDeviceDialog unified footer", () => {
  test("PairingCode surfaces pairing fetch failure with Retry button instead of an empty void", async () => {
    let attempts = 0;
    globalThis.fetch = async () => {
      attempts += 1;
      if (attempts === 1) return { ok: false, status: 503, json: async () => ({}) };
      return {
        ok: true,
        status: 200,
        json: async () => ({
          code: "ABCD1234",
          expires_at: Date.now() / 1000 + 600,
          origins: ["http://192.168.1.5:18100"],
          links: { "http://192.168.1.5:18100": "http://192.168.1.5:18100/#pair=ABCD1234" },
        }),
      };
    };
    const view = await render(h(PairingCode, {}));
    await settle(view);
    const alert = view.container.querySelector('[role="alert"]');
    assert.ok(alert, "error banner renders on pairing failure");
    assert.match(alert.textContent, /HTTP 503/);
    const retry = [...alert.querySelectorAll("button")].find((b) => b.textContent.trim() === "Retry");
    assert.ok(retry, "Retry button renders on pairing failure");

    await view.act(() => retry.click());
    await settle(view);
    assert.equal(view.container.querySelector('[role="alert"]'), null);
    assert.ok(view.container.querySelector("[data-qr]"), "QR code renders after retry succeeds");
    await view.unmount();
  });

  test("AddDeviceDialog uses kit Button for manual setup and one unified DialogFooter on substeps", async () => {
    globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({ hosts: [] }) });
    const view = await render(
      h(AddDeviceDialog, {
        ways: null,
        change: async () => "",
        onManual: () => {},
        onClose: () => {},
      }),
    );
    const manualBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent.trim() === "Set up by hand");
    assert.ok(manualBtn);
    assert.equal(manualBtn.dataset.variant, "ghost", "Set up by hand uses shared kit Button");

    // Step into SSH server -> Back and Add share a single DialogFooter
    const sshChoice = [...view.container.querySelectorAll("button")].find((b) => b.textContent.includes("Server over SSH"));
    await view.act(() => sshChoice.click());
    await settle(view);
    const footers = view.container.querySelectorAll('[data-slot="dialog-footer"]');
    assert.equal(footers.length, 1, "only one DialogFooter renders on SSH step");
    const footerLabels = [...footers[0].querySelectorAll("button")].map((b) => b.textContent.trim());
    assert.deepEqual(footerLabels, ["Back", "Add"], "Back and Add sit together in the unified DialogFooter");

    // Return and open Another computer -> segmented toggle uses 2-column grid for 390px safety
    await view.act(() => footers[0].querySelector("button").click());
    const compChoice = [...view.container.querySelectorAll("button")].find((b) => b.textContent.includes("Another computer with OpenProgram"));
    await view.act(() => compChoice.click());
    const group = view.container.querySelector('[role="group"]');
    assert.ok(group.className.includes("grid-cols-2"), "direction toggle uses non-overflowing 2-column grid");
    const compFooters = view.container.querySelectorAll('[data-slot="dialog-footer"]');
    assert.equal(compFooters.length, 1);
    assert.deepEqual([...compFooters[0].querySelectorAll("button")].map((b) => b.textContent.trim()), ["Back", "Connect"]);
    await view.unmount();
  });
});

describe("R2W2 static contracts across owned settings, projects, workbenches & memory files", () => {
  test("DATA-06, DATA-08, DATA-09, DATA-18, DATA-20, SHL2-11, SHL2-13, DATA-23 & DATA-26 invariants hold", () => {
    const appSection = read("components/settings/sections/application-section.tsx");
    assert.doesNotMatch(appSection, /bg-accent\s+updateProgressIndeterminate|bg-accent\s+transition-\[width\]/);
    assert.match(appSection, /bg-primary/);

    const settingsCss = read("components/settings/settings-page.module.css");
    assert.match(settingsCss, /\.swatchCustom:has\(:focus-visible\)/);

    const wbCss = read("components/workbench/project-workbenches.module.css");
    assert.doesNotMatch(wbCss, /--status-error/);
    assert.doesNotMatch(wbCss, /translateY/);

    const projSettingsCss = read("components/sidebar/projects/project-settings.module.css");
    assert.doesNotMatch(projSettingsCss, /translateY/);
    assert.doesNotMatch(projSettingsCss, /\.iconOption:focus-visible/);

    const projOpDialog = read("components/sidebar/projects/project-operation-dialog.tsx");
    assert.doesNotMatch(projOpDialog, /border-border-active/);
    assert.match(projOpDialog, /ToggleGroup/);
    assert.match(projOpDialog, /size="sm"/);
    assert.doesNotMatch(projOpDialog, /flex-wrap/);
    assert.match(projOpDialog, /useFolderPicker/);

    const addCustom = read("components/settings/providers/add-custom-provider.tsx");
    assert.match(addCustom, /data-embedded=\{embedded \? "" : undefined\}/);

    const providerPaneCss = read("components/settings/providers/provider-pane.module.css");
    assert.match(providerPaneCss, /container:\s*providers-pane\s*\/\s*inline-size;/);
    assert.match(providerPaneCss, /@container\s+providers-pane\s*\(max-width:\s*640px\)/);
    assert.match(providerPaneCss, /\.providersLayout\[data-mobile-view="detail"\]\s+\.providersSidebar\s*\{\s*display:\s*none;/);
    assert.match(providerPaneCss, /\.providersLayout\[data-mobile-view="list"\]\s+\.detail\s*\{\s*display:\s*none;/);
    assert.match(providerPaneCss, /\.providersLayout\s+\.mobileBackBar\s*\{\s*display:\s*flex;/);
    assert.match(providerPaneCss, /\.addCustomForm\[data-embedded\]\s*\{\s*margin-top:\s*0;/);

    const projMenu = read("components/sidebar/projects/project-menu.tsx");
    assert.match(projMenu, /HEADER_ACTION_BUTTON/);
    assert.match(projMenu, /data-tip=/);

    const addAccount = read("components/settings/channels/add-account-dialog.tsx");
    assert.doesNotMatch(addAccount, /type="password"/);
    assert.match(addAccount, /<SecretInput/);

    const accessList = read("components/settings/channels/access-list.tsx");
    assert.match(accessList, /confirmAction\(/);

    const harnessesCss = read("components/settings/third-party-harnesses/harnesses.module.css");
    assert.match(harnessesCss, /\.selectionBar\s*\{[^}]*border-radius:\s*var\(--radius-2xl\)/s);

    const memoryCss = read("components/memory/memory-page.module.css");
    assert.doesNotMatch(memoryCss, /var\(--muted-foreground\)/);
    assert.match(memoryCss, /\.textarea:focus-visible/);

    const memoryDoc = read("components/memory/document.tsx");
    assert.match(memoryDoc, /current === "history" \? "preview" : "history"/);
  });

  test("DATA-22: SearchProvidersSection toggles data-mobile-view between list and detail via named container layout", async () => {
    setCachedSettings(SEARCH_PROVIDERS_URL, {
      default: "duckduckgo",
      providers: [
        {
          id: "duckduckgo",
          name: "DuckDuckGo",
          available: true,
          is_default: true,
          priority: 1,
          tier: "Free",
          needs_key: false,
          description: "Zero-config search",
          setup_steps: [],
        },
        {
          id: "tavily",
          name: "Tavily",
          available: false,
          is_default: false,
          priority: 2,
          tier: "API key",
          needs_key: true,
          description: "API search",
          setup_steps: [],
        },
      ],
    });
    const view = await render(h(SearchProvidersSection));
    try {
      await settle(view);
      const layout = view.container.querySelector("[data-mobile-view]");
      assert.ok(layout, "providersLayout carries data-mobile-view");
      assert.equal(layout.getAttribute("data-mobile-view"), "list");

      const tavilyRow = [...view.container.querySelectorAll("button")].find((b) => b.textContent.includes("Tavily"));
      assert.ok(tavilyRow, "Tavily backend row renders");
      await view.act(() => tavilyRow.click());
      assert.equal(layout.getAttribute("data-mobile-view"), "detail");

      const backBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent.includes("Backends"));
      assert.ok(backBtn, "Backends back button renders in mobileBackBar");
      await view.act(() => backBtn.click());
      assert.equal(layout.getAttribute("data-mobile-view"), "list");
    } finally {
      await view.unmount();
    }
  });
});
