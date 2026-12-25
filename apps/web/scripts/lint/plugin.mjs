/**
 * The lint rules of the web page. `perf`: those of
 * docs/reference/design/ui/performance-architecture.html, held by the ratchet
 * in ./ratchet.mjs: today's violations are recorded per file in
 * ./baseline.json and may only fall. `words`: those of
 * docs/reference/design/ui/reader-language.html, which have no violation.
 */
import noLayoutReadInLayoutEffect from "./rules/no-layout-read-in-layout-effect.mjs";
import noLocalStorageWrite from "./rules/no-local-storage-write.mjs";
import noShellRouteSubscription from "./rules/no-shell-route-subscription.mjs";
import oneLanguage from "./rules/one-language.mjs";
import ownFormat from "./rules/own-format.mjs";

/** Parts that stay mounted across routes (see components/app-shell.tsx). */
export const SHELL_FILES = [
  "components/app-shell.tsx",
  "components/app-core.tsx",
  "components/sidebar/**",
  "components/center-tabs/**",
  "components/right-sidebar/**",
  "components/files/explorer/**",
  "components/files/tree/**",
  "components/layout/**",
  "components/command-palette.tsx",
  "components/control-tips.tsx",
  "components/user-menu-footer.tsx",
];

const plugin = {
  meta: { name: "perf" },
  rules: {
    "no-shell-route-subscription": noShellRouteSubscription,
    "no-layout-read-in-layout-effect": noLayoutReadInLayoutEffect,
    "no-local-storage-write": noLocalStorageWrite,
  },
};

export const words = { meta: { name: "words" }, rules: { "one-language": oneLanguage, "own-format": ownFormat } };

export default plugin;
