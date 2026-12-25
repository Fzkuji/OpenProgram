import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";
import nextTs from "eslint-config-next/typescript";
import perf, { SHELL_FILES, words } from "./scripts/lint/plugin.mjs";

const eslintConfig = defineConfig([
  ...nextVitals,
  ...nextTs,
  {
    // The React Compiler diagnostics and the performance rules are errors.
    // Their existing violations are recorded per file in
    // scripts/lint/baseline.json; scripts/lint/ratchet.mjs fails a change
    // that adds one (docs/reference/design/ui/performance-architecture.html).
    plugins: { perf },
    rules: {
      "react-hooks/immutability": "error",
      "react-hooks/purity": "error",
      "react-hooks/refs": "error",
      "react-hooks/set-state-in-effect": "error",
      "react-hooks/preserve-manual-memoization": "error",
      "perf/no-layout-read-in-layout-effect": "error",
      "perf/no-local-storage-write": "error",
      // Tests load a built file, or a second copy of a module, as `module`.
      "@next/next/no-assign-module-variable": "off",
      // The app is a static export with `images.unoptimized`, so next/image
      // adds nothing; its <img> sources are blob/data URLs, screenshots and
      // favicons.
      "@next/next/no-img-element": "off",
      // A leading underscore marks a parameter or destructured field that is
      // dropped on purpose (`({ onSelect: _onSelect, ...item }) => item`).
      "@typescript-eslint/no-unused-vars": ["warn", {
        argsIgnorePattern: "^_",
        varsIgnorePattern: "^_",
        caughtErrorsIgnorePattern: "^_",
        destructuredArrayIgnorePattern: "^_",
        ignoreRestSiblings: true,
      }],
    },
  },
  {
    // A timer or handle declared first so the cleanup closure above its
    // assignment can read it (`let timer; const finish = () =>
    // clearTimeout(timer); timer = setTimeout(finish)`) cannot be const.
    files: ["**/*.ts", "**/*.tsx"],
    rules: { "prefer-const": ["error", { ignoreReadBeforeAssign: true }] },
  },
  {
    // Parts that stay mounted across routes do not follow the route.
    files: SHELL_FILES,
    rules: { "perf/no-shell-route-subscription": "error" },
  },
  {
    // One module words dates, numbers and "ago" (docs/reference/design/ui/reader-language.html).
    files: ["app/**", "components/**", "lib/**"],
    ignores: ["lib/i18n/format.ts"],
    plugins: { words },
    rules: { "words/one-language": "error", "words/own-format": "error" },
  },
  {
    // The one module that writes localStorage.
    files: ["lib/storage/local-storage.ts"],
    rules: { "perf/no-local-storage-write": "off" },
  },
  {
    // Unit tests drive hooks directly against a stubbed React to assert
    // what they send; there is no component to call them from.
    files: ["tests/**"],
    rules: { "react-hooks/rules-of-hooks": "off" },
  },
  // Override default ignores of eslint-config-next.
  globalIgnores([
    // Default ignores of eslint-config-next:
    ".next/**",
    "out/**",
    "build/**",
    "next-env.d.ts",
    // These are generated third-party PDF assets, not application sources.
    "public/document-assets/**",
    // Temporary bundles a test run writes and removes; an interrupted run
    // can leave one behind.
    ".resources-test-*/**",
  ]),
]);

export default eslintConfig;
