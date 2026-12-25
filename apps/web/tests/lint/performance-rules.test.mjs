import { describe, it } from "node:test";
import { RuleTester } from "eslint";
import tsParser from "@typescript-eslint/parser";

import plugin, { words } from "../../scripts/lint/plugin.mjs";

RuleTester.describe = describe;
RuleTester.it = it;
RuleTester.itOnly = it.only;

const tester = new RuleTester({
  languageOptions: {
    parser: tsParser,
    ecmaVersion: "latest",
    sourceType: "module",
    parserOptions: { ecmaFeatures: { jsx: true } },
  },
});
const rule = (name) => plugin.rules[name];

tester.run("no-shell-route-subscription", rule("no-shell-route-subscription"), {
  valid: [
    `function usePathname() { return "/"; } function Nav() { usePathname(); return null; }`,
    `import { usePathname } from "next/navigation";
     function Leaf() {
       // shell-route: the active link is drawn from the route
       const pathname = usePathname();
       return pathname;
     }`,
    `import { useSearchParams as q } from "next/navigation"; function A() { q(); /* shell-route: query picks the pane */ }`,
    `import { useAppRouter } from "@/lib/nav/use-app-router"; function Menu() { return useAppRouter(); }`,
  ],
  invalid: [
    {
      code: `import { usePathname } from "next/navigation"; function Sidebar() { const p = usePathname(); return p; }`,
      errors: [{ messageId: "route", data: { name: "usePathname" } }],
    },
    {
      code: `import { useSearchParams as q, useSelectedLayoutSegments } from "next/navigation";
             function A() { q(); useSelectedLayoutSegments(); }`,
      errors: [{ messageId: "route" }, { messageId: "route" }],
    },
    {
      code: `import { usePathname } from "next/navigation";
             // shell-route:
             function A() { usePathname(); }`,
      errors: [{ messageId: "route" }],
    },    {
      code: `import { useRouter } from "next/navigation"; function Menu() { const router = useRouter(); return router; }`,
      errors: [{ messageId: "router" }],
    },
  ],
});

tester.run("one-language", words.rules["one-language"], {
  valid: [
    `showToast(translateText("Stopped.", "已停止。"));`,
    `const kinds = [{ id: "a", label: "Notes", zh: "笔记" }, ["b", "Files", "文件"]];`,
    `const view = <Row title={zh ? "设置" : "Settings"}><kbd>Esc</kbd>{text("Loading", "正在加载")}</Row>;`,
    `const row = { label: "Codex" }; // one language: a product's name`,
    `const error = new Error("no such row"); const state = { status: "still running" };`,
  ],
  invalid: [
    { code: `showToast("Stopped.");`, errors: [{ messageId: "half", data: { text: "Stopped." } }] },
    { code: `const view = <button aria-label="Close panel">Close</button>;`, errors: [{ messageId: "half" }, { messageId: "half" }] },
    { code: `showToast(failed ? "It failed" : translateText("Done", "完成"), { tone: "error" });`, errors: [{ messageId: "half" }] },
    { code: "const row = { title: `${n} files` };", errors: [{ messageId: "half", data: { text: "… files" } }] },
  ],
});

tester.run("own-format", words.rules["own-format"], {
  valid: [
    `const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;`,
    `function Row({ at }) { const { text } = useTranslation(); return <time>{dateText(text, at, "time")}</time>; }`,
    `const label = text("Before the change", "改动之前");`,
  ],
  invalid: [
    {
      code: `const format = new Intl.DateTimeFormat("en", { hour: "2-digit" });`,
      errors: [{ messageId: "format", data: { name: "Intl.DateTimeFormat" } }],
    },
    { code: `const whole = Intl.NumberFormat("en-US").format(n);`, errors: [{ messageId: "format" }] },
    {
      code: `function when(at) { return new Date(at).toLocaleTimeString([], { hour: "2-digit" }); }`,
      errors: [{ messageId: "format", data: { name: "toLocaleTimeString()" } }],
    },
    { code: `function Row({ n }) { return n.toLocaleString(); }`, errors: [{ messageId: "format" }] },
    { code: "const age = text(`${n} min ago`, `${n} 分钟前`);", errors: [{ messageId: "ago" }, { messageId: "ago" }] },
  ],
});

tester.run("no-layout-read-in-layout-effect", rule("no-layout-read-in-layout-effect"), {
  valid: [
    `function A() { useEffect(() => { el.getBoundingClientRect(); }, []); }`,
    `function A() { useLayoutEffect(() => { el.style.width = "1px"; el.scrollTop = 0; }, []); }`,
    `function A() { useLayoutEffect(() => { el.offsetWidth = 3; }, []); }`,
    `function A() {
       // layout-read: the popover must open at the anchor before the first paint
       useLayoutEffect(() => {
         const rect = anchor.getBoundingClientRect();
         place(rect, anchor.offsetHeight);
       }, []);
     }`,
    `function A() { React.useLayoutEffect(() => { const w = el.clientWidth; /* layout-read: caret must be placed before paint */ }); }`,
  ],
  invalid: [
    {
      code: `function A() { useLayoutEffect(() => { setW(el.getBoundingClientRect().width); }, []); }`,
      errors: [{ messageId: "read", data: { name: "getBoundingClientRect()" } }],
    },
    {
      code: `function A() { React.useLayoutEffect(() => { const s = getComputedStyle(el); const h = el.scrollHeight; }); }`,
      errors: [{ messageId: "read" }, { messageId: "read" }],
    },
    {
      code: `function A() { useLayoutEffect(() => { const measure = () => el.offsetWidth + el.clientHeight; measure(); }); }`,
      errors: [{ messageId: "read" }, { messageId: "read" }],
    },
    {
      code: `function A() { useLayoutEffect(() => { window.getComputedStyle(el); el.getClientRects(); /* layout-read: */ }); }`,
      errors: [{ messageId: "read" }, { messageId: "read" }],
    },
  ],
});

tester.run("no-local-storage-write", rule("no-local-storage-write"), {
  valid: [
    `const v = localStorage.getItem("k");`,
    `const n = window.localStorage.length; const k = localStorage.key(0);`,
    `if (typeof localStorage !== "undefined") read();`,
    `function f(localStorage) { localStorage.setItem("k", "v"); }`,
    `const o = { localStorage: 1 }; o.localStorage = 2;`,
    `let s: typeof localStorage | null = null;`,
    `import { writeLocal } from "@/lib/storage/local-storage"; writeLocal("k", "v");`,
  ],
  invalid: [
    {
      code: `localStorage.setItem("k", "v");`,
      errors: [{ messageId: "write", data: { name: "setItem" } }],
    },
    {
      code: `window.localStorage.removeItem("k"); globalThis.localStorage.clear();`,
      errors: [{ messageId: "write", data: { name: "removeItem" } }, { messageId: "write", data: { name: "clear" } }],
    },
    {
      code: `(localStorage as Storage).setItem("k", "v"); localStorage["setItem"]("k", "v");`,
      errors: [{ messageId: "write" }, { messageId: "write" }],
    },
    {
      code: `let storage; storage = window.localStorage; persist({ storage: createJSONStorage(() => localStorage) });`,
      errors: [{ messageId: "alias" }, { messageId: "alias" }],
    },
  ],
});
