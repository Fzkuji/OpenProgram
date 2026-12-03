import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const root = new URL("../../", import.meta.url);
const read = (path) => readFileSync(new URL(path, root), "utf8");

const runtimeFiles = [
  "components/app-shell.tsx",
  "components/chat/messages/bubbles/markdown.ts",
  "components/settings/providers/icons/provider-icon.tsx",
  "lib/format-utils/markdown.tsx",
  "lib/net/ws/use-ws.ts",
  "lib/runtime-bridge/session/conversations.ts",
  "lib/runtime-bridge/dom/markdown-render.ts",
  "components/page-shell.tsx",
];
const runtimeSource = runtimeFiles.map((path) => read(path)).join("\n");

assert.doesNotMatch(
  runtimeSource,
  /https?:\/\/(?:cdnjs\.cloudflare\.com|cdn\.jsdelivr\.net|cdn\.simpleicons\.org|models\.dev\/logos|unpkg\.com)/,
  "product runtime source and templates must not load assets from a CDN",
);
assert.doesNotMatch(
  runtimeSource,
  /externalLibsReady|loadExternalLibs/,
  "WebSocket and shell startup must not wait for an external dependency loader",
);
assert.equal(
  existsSync(fileURLToPath(new URL("lib/external-libs.ts", root))),
  false,
  "the runtime CDN loader must be removed",
);
assert.match(
  read("lib/runtime-bridge/dom/markdown-render.ts"),
  /from ["']marked["']/,
  "chat markdown must use the bundled marked dependency",
);
assert.match(
  read("lib/runtime-bridge/dom/markdown-render.ts"),
  /from ["']katex["']/,
  "chat math rendering must use bundled KaTeX",
);
assert.match(
  read("app/layout.tsx"),
  /import ["']katex\/dist\/katex\.min\.css["']/,
  "the root layout must bundle KaTeX CSS",
);

const packageJson = JSON.parse(read("package.json"));
assert.equal(
  typeof packageJson.dependencies?.katex,
  "string",
  "apps/web must declare KaTeX as a production dependency",
);

console.log("local runtime assets contract: ok");

const providerIcons = JSON.parse(read("components/settings/providers/icons/provider-icons.json"));
for (const [provider, icon] of Object.entries(providerIcons)) {
  // The logo and its dark-theme picture, when it has one.
  for (const file of [icon.file, icon.dark].filter((name) => name !== undefined)) {
    assert.match(file, /^[a-z0-9-]+\.svg$/, `${provider}: local SVG filename`);
    const svg = read(`public/images/providers/${file}`);
    assert.match(svg, /<svg\b/, `${provider}: valid SVG asset`);
    assert.doesNotMatch(svg, /<script\b|<foreignObject\b|\bon\w+=|(?:href|src)=["']https?:/i);
  }
}
for (const provider of ["openai", "openai-codex", "anthropic", "google", "deepseek", "openrouter"]) {
  assert.ok(providerIcons[provider], `${provider}: brand logo must be bundled`);
}
