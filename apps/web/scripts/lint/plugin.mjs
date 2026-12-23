/**
 * The performance lint rules of
 * docs/reference/design/ui/performance-architecture.html. Each one is held
 * by the ratchet in ./ratchet.mjs: today's violations are recorded per file
 * in ./baseline.json and may only fall.
 */
import noIntlInRender from "./rules/no-intl-in-render.mjs";
import noLayoutReadInLayoutEffect from "./rules/no-layout-read-in-layout-effect.mjs";
import noLocalStorageWrite from "./rules/no-local-storage-write.mjs";
import noShellRouteSubscription from "./rules/no-shell-route-subscription.mjs";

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
    "no-intl-in-render": noIntlInRender,
    "no-layout-read-in-layout-effect": noLayoutReadInLayoutEffect,
    "no-local-storage-write": noLocalStorageWrite,
  },
};

export default plugin;
