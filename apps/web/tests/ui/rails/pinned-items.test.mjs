import assert from "node:assert/strict";
import test from "node:test";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";
import { parseHTML } from "linkedom";

import { installLoader } from "../../_support/load.mjs";
import { scratchDir } from "../../scratch-dir.mjs";

installLoader();

const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));

const {
  APP_PIN_PREFIX,
  appPinKey,
  appIdFromPin,
  formatWorkflowLabel,
  hasPinnedEntries,
  mergeReorderedKeys,
  resolvePinnedEntries,
} = await import("../../../lib/abilities/pinned-items.ts");

test("workflow display labels humanize snake_case / kebab-case and preserve acronyms", () => {
  assert.equal(formatWorkflowLabel("goal"), "Goal");
  assert.equal(formatWorkflowLabel("weekly_report"), "Weekly Report");
  assert.equal(formatWorkflowLabel("pdf-to-json_export"), "PDF To JSON Export");
  assert.equal(formatWorkflowLabel("api"), "API");
  assert.equal(formatWorkflowLabel("CustomFlow"), "CustomFlow");
  assert.equal(appPinKey("browser"), `${APP_PIN_PREFIX}browser`);
  assert.equal(appIdFromPin("app:browser"), "browser");
  assert.equal(appIdFromPin("weekly_report"), null);
});

test("resolvePinnedEntries unifies enabled applications and available workflows in pin order", () => {
  const functions = [
    { name: "goal", category: "meta", description: "Run Goal agent", params: [], params_detail: [] },
    { name: "weekly_report", category: "user", description: "Generate weekly digest", params: [], params_detail: [] },
  ];
  const appRows = [
    {
      key: "builtin:browser",
      id: "browser",
      title: "Browser",
      description: "Web browser",
      icon: "browser",
      version: "",
      scope: "global",
      builtin: true,
      enabled: true,
      source: "",
      builtinTab: "browser",
    },
    {
      key: "app:disabled_app",
      id: "disabled_app",
      title: "Disabled App",
      description: "",
      version: "1.0.0",
      scope: "global",
      builtin: false,
      enabled: false,
      source: "/tmp/disabled",
      definition: {
        id: "disabled_app",
        title: "Disabled App",
        digest: "d",
        version: "1.0.0",
        source: "/tmp/disabled",
        scope: "global",
        enabled: false,
        ui: { root: "ui", entry: "index.html" },
      },
    },
  ];

  const resolved = resolvePinnedEntries(
    ["app:browser", "weekly_report", "app:disabled_app", "missing_fn", "weekly_report", "goal"],
    functions,
    appRows,
  );
  assert.deepEqual(
    resolved.map((entry) => [entry.key, entry.kind, entry.label]),
    [
      ["app:browser", "application", "Browser"],
      ["weekly_report", "workflow", "Weekly Report"],
      ["goal", "workflow", "Goal"],
    ],
  );
  assert.equal(resolved[1].tip, "weekly_report — Generate weekly digest");
  assert.equal(hasPinnedEntries(["app:disabled_app"], functions, appRows), false);
  assert.equal(hasPinnedEntries(["app:browser"], functions, appRows), true);
  assert.deepEqual(
    mergeReorderedKeys(["goal", "app:browser"], ["app:browser", "app:disabled_app", "goal"]),
    ["goal", "app:browser", "app:disabled_app"],
  );
});

test("FavoritesList renders mixed pinned apps and workflows, launches built-in app, and unpins without triggering click", async () => {
  const dir = scratchDir(web, "pinned-list-render");
  const { window } = parseHTML("<html><body></body></html>");
  window.location = { pathname: "/settings", search: "", hash: "", href: "http://localhost/settings", origin: "http://localhost" };
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  const postedMeta = [];
  Object.assign(globalThis, {
    window,
    document: window.document,
    HTMLElement: window.HTMLElement,
    Node: window.Node,
    requestAnimationFrame: (fn) => setTimeout(fn, 0),
    cancelAnimationFrame: clearTimeout,
    IS_REACT_ACT_ENVIRONMENT: true,
    openedTabs: [],
    pushedRoutes: [],
    openedFunctions: [],
    fetch: async (url, init = {}) => {
      if (url === "/api/programs/meta" && init.method === "POST") {
        postedMeta.push(JSON.parse(init.body));
      }
      return new Response("{}");
    },
  });

  await build({
    absWorkingDir: web,
    stdin: {
      contents: [
        "export { FavoritesList } from './components/sidebar/sessions/favorites-list';",
        "export { useFunctions } from './lib/abilities/functions-store';",
      ].join("\n"),
      resolveDir: web,
    },
    bundle: true,
    format: "esm",
    platform: "node",
    packages: "external",
    jsx: "automatic",
    outfile: join(dir, "bundle.mjs"),
    tsconfig: join(web, "tsconfig.json"),
    loader: { ".css": "empty" },
    plugins: [
      {
        name: "fixtures",
        setup(b) {
          const stubs = {
            "@/lib/nav/use-app-router": "export const useAppRouter = () => ({ push(p) { globalThis.pushedRoutes.push(p); }, replace() {} });",
            "@/lib/tabs/center-tabs-store": "export const useCenterTabs = { getState: () => ({ openBuiltinTab(p) { globalThis.openedTabs.push(p); }, openApplicationTab() {} }) }; export const isDraftSession = () => false; export const sessionWasSent = () => true; export const chatAckIsActive = () => false;",
            "@/lib/abilities/functions-actions": "export const openFunctionForm = async (name) => { globalThis.openedFunctions.push(name); };",
            "@/lib/execution/use-pending-run-function": "export const setPendingRunFunction = () => {};",
            "@/components/applications/use-application-launcher": "export const useApplicationLauncher = () => ({ launch: async () => {}, error: '', dialog: null });",
            "@/components/ui/dropdown-menu": `
              import { createContext, createElement, useContext } from "react";
              const MenuCtx = createContext(false);
              export const DropdownMenu = ({ open, children }) => createElement(MenuCtx.Provider, { value: Boolean(open) }, children);
              export const DropdownMenuTrigger = ({ children }) => children;
              export const DropdownMenuContent = ({ children }) => {
                const open = useContext(MenuCtx);
                return open ? createElement("div", { role: "menu" }, children) : null;
              };
              export const DropdownMenuItem = ({ children, onSelect, className }) =>
                createElement("button", { type: "button", role: "menuitem", className, onClick: () => onSelect?.() }, children);
              export const DropdownMenuSeparator = () => createElement("hr");
            `,
            "@/lib/i18n": "export const getLocale = () => 'en'; export const translateText = (en) => en; export const useTranslation = () => ({ locale: 'en', text: (en) => en, t: (k) => k });",
            "./use-window-globals": `
              import { useFunctions } from "@/lib/abilities/functions-store";
              export function useWindowGlobals() {
                const functions = useFunctions((s) => s.functions);
                const meta = useFunctions((s) => s.meta);
                return {
                  availableFunctions: functions,
                  programsMeta: meta,
                  appRows: [{
                    key: "builtin:browser",
                    id: "browser",
                    title: "Browser",
                    description: "Built-in web browser",
                    icon: "browser",
                    version: "",
                    scope: "global",
                    builtin: true,
                    enabled: true,
                    source: "",
                    builtinTab: "browser",
                  }],
                };
              }
            `,
          };
          b.onResolve({ filter: /.*/ }, (a) => (a.path in stubs ? { path: a.path, namespace: "fixture" } : null));
          b.onLoad({ filter: /.*/, namespace: "fixture" }, (a) => ({ contents: stubs[a.path], resolveDir: web }));
        },
      },
    ],
  });

  const { act, createElement } = await import("react");
  const { createRoot } = await import("react-dom/client");
  const { FavoritesList, useFunctions } = await import(pathToFileURL(join(dir, "bundle.mjs")));

  useFunctions.getState().setFunctions([
    { name: "weekly_report", category: "user", description: "Weekly summary", params: [], params_detail: [] },
  ]);
  useFunctions.getState().setMeta({
    favorites: ["app:browser", "weekly_report"],
    folders: {},
    icons: {},
  });

  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  const settle = async () => {
    for (let i = 0; i < 4; i++) await act(async () => { await Promise.resolve(); });
  };
  try {
    await act(async () => root.render(createElement(FavoritesList)));
    await settle();

    const rows = [...host.querySelectorAll("[data-pinned-key]")];
    assert.deepEqual(
      rows.map((row) => [row.getAttribute("data-pinned-key"), row.getAttribute("data-pinned-kind")]),
      [
        ["app:browser", "application"],
        ["weekly_report", "workflow"],
      ],
    );
    // One row of the nav each, as its links are, and known to what moves them.
    for (const row of rows) assert.ok(row.classList.contains("rail-row"));
    assert.deepEqual(rows.map((row) => row.dataset.flip), ["program:app:browser", "program:weekly_report"]);
    assert.match(rows[0].textContent, /Browser/);
    assert.doesNotMatch(rows[0].textContent, /\bApp\b/);
    assert.match(rows[1].textContent, /Weekly Report/);
    assert.doesNotMatch(rows[1].textContent, /\bFlow\b/);

    // Clicking a pinned built-in application opens its tab and navigates to /chat.
    await act(async () => rows[0].dispatchEvent(new window.Event("click", { bubbles: true })));
    assert.deepEqual(globalThis.openedTabs, ["browser"]);
    assert.deepEqual(globalThis.pushedRoutes, ["/chat"]);

    // Clicking the ⋯ options button opens the menu without triggering row activation, and Unpin removes weekly_report.
    const optionsBtn = host.querySelector('button[aria-label="Options for Weekly Report"]');
    assert.ok(optionsBtn);
    await act(async () => optionsBtn.dispatchEvent(new window.Event("click", { bubbles: true })));
    await settle();

    const menuItems = [...host.querySelectorAll('[role="menuitem"]')];
    assert.ok(menuItems.some((item) => /Run/.test(item.textContent || "")));
    assert.ok(menuItems.some((item) => /View in Programs/.test(item.textContent || "")));
    const unpinItem = menuItems.find((item) => /Unpin/.test(item.textContent || ""));
    assert.ok(unpinItem);
    await act(async () => unpinItem.dispatchEvent(new window.Event("click", { bubbles: true })));
    await settle();

    assert.deepEqual(globalThis.pushedRoutes, ["/chat"]);
    assert.deepEqual(postedMeta.at(-1).favorites, ["app:browser"]);
    assert.deepEqual(
      [...host.querySelectorAll("[data-pinned-key]")].map((row) => row.getAttribute("data-pinned-key")),
      ["app:browser"],
    );
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});
