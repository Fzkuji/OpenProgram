// UI component reuse guard (docs/reference/design/ui/visual-system/component-methodology.html).
// Feature code must import controls from `components/ui/` rather than pulling
// raw Radix primitives, native `<select>` elements, or retired UI kits.
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { extname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../../", import.meta.url));
const SCAN_DIRS = ["app", "components", "lib"];
const UI_KIT_PREFIX = "components/ui/";
// Framework7 SmartSelect binds to a hidden native <select> element inside the phone composer bar.
const NATIVE_SELECT_EXEMPT = new Set([
  "components/chat/composer/controls/phone-composer-bar.tsx",
]);
const RETIRED_KITS = ["@base-ui-components/react", "react-arborist"];
const imports = (source, name) =>
  new RegExp(`\\b(?:from|import|import\\s*\\()\\s*["']${name}(?:/|["'])`).test(source);

function* walkTsFiles(dir) {
  for (const entry of readdirSync(join(root, dir), { withFileTypes: true })) {
    const rel = relative(root, join(root, dir, entry.name)).replaceAll("\\", "/");
    if (entry.isDirectory()) {
      yield* walkTsFiles(rel);
    } else if ((extname(entry.name) === ".ts" || extname(entry.name) === ".tsx") && !entry.name.endsWith(".d.ts")) {
      yield rel;
    }
  }
}

function stripComments(source) {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:])\/\/.*$/gm, "$1");
}

const files = SCAN_DIRS.flatMap((dir) => [...walkTsFiles(dir)]).sort();
const radixViolations = [];
const selectViolations = [];
const retiredKitViolations = [];

for (const file of files) {
  const source = stripComments(readFileSync(join(root, file), "utf8"));
  const inUiKit = file.startsWith(UI_KIT_PREFIX);

  if (!inUiKit && imports(source, "@radix-ui")) {
    radixViolations.push(file);
  }

  if (!inUiKit && file.endsWith(".tsx") && !NATIVE_SELECT_EXEMPT.has(file) && /<select(?=[\s>])/.test(source)) {
    selectViolations.push(file);
  }

  for (const kit of RETIRED_KITS) {
    if (imports(source, kit)) retiredKitViolations.push(`${file}: ${kit}`);
  }
}

assert.deepEqual(
  radixViolations,
  [],
  "Import Radix controls via @/components/ui/* instead of @radix-ui/* directly (see docs/reference/design/ui/visual-system/component-methodology.html).",
);
assert.deepEqual(
  selectViolations,
  [],
  "Use Select / SimpleSelect from @/components/ui/select instead of native <select> (see docs/reference/design/ui/visual-system/component-methodology.html).",
);
assert.deepEqual(
  retiredKitViolations,
  [],
  "Do not import retired UI kits (@base-ui-components/react, react-arborist); use @/components/ui/* or @pierre/trees.",
);
