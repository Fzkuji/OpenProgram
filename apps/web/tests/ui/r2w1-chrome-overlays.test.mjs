import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, describe, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../_support/dom.mjs";

installLoader({
  replace: {
    "/lib/i18n/index.ts": `
      export function useTranslation() {
        const locale = globalThis.__r2w1Locale ?? "en";
        return {
          locale,
          t: (key) => key,
          text: (en, zh) => (locale === "zh" ? zh : en),
        };
      }
    `,
    "/lib/tabs/center-tabs-store.ts": `
      export const useCenterTabs = {
        getState: () => ({ activeId: null, tabs: [] }),
      };
    `,
    "/lib/desktop/bridge/bridge-api.ts": `
      export const desktopBridge = () => globalThis.__r2w1Bridge ?? null;
    `,
    "/components/ui/dialog.tsx": `
      import { createElement as h } from "react";
      export const Dialog = ({ open, children }) => (open ? children : null);
      export const DialogContent = ({ children, showCloseButton = true, ...rest }) => {
        globalThis.__r2w1DialogContentProps = { showCloseButton, ...rest };
        return h("div", { "data-slot": "dialog-content", "data-show-close": String(showCloseButton) }, children);
      };
      export const DialogHeader = ({ children }) => h("div", null, children);
      export const DialogTitle = ({ children }) => h("h2", null, children);
      export const DialogDescription = ({ children }) => h("p", null, children);
      export const DialogFooter = ({ children }) => h("div", null, children);
    `,
  },
});

installDom({
  html: '<!doctype html><html><head></head><body><div class="center-col"></div><div id="root"></div></body></html>',
  media: (query) => query === "(hover: hover)",
});

Object.defineProperty(document.documentElement, "clientWidth", {
  value: 1200,
  configurable: true,
});
Object.defineProperty(window, "innerWidth", { value: 1200, configurable: true });
Object.defineProperty(window, "innerHeight", { value: 700, configurable: true });

const { createElement: h } = await import("react");
const { renderToStaticMarkup } = await import("react-dom/server");
const { ToastHost } = await import("@/components/ui/toast-host");
const { ConnectionBanner } = await import("@/components/ui/connection-banner");
const { showToast } = await import("@/lib/format-utils/toast");
const { default: MenuOverlayLayout } = await import("@/app/menu-overlay/layout");
const { ControlTips, clampTipToViewport } = await import("@/components/control-tips");
const { Avatar } = await import("@/components/avatar/avatar");
const { AvatarPicker, describeSwatchColor } = await import("@/components/avatar/avatar-picker");
const { useFolderPicker } = await import("@/components/ui/folder-picker");
const { ZoomIndicator } = await import("@/components/ui/zoom-indicator");
const { default: ShellLoading } = await import("@/app/(shell)/loading");

const read = (rel) => readFileSync(new URL(`../../${rel}`, import.meta.url), "utf8");
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

afterEach(() => {
  globalThis.__r2w1Locale = "en";
  globalThis.__r2w1Bridge = null;
  globalThis.__r2w1DialogContentProps = null;
  document.documentElement.removeAttribute("data-menu-overlay");
  document.documentElement.style.removeProperty("--connection-banner-offset");
  const col = document.querySelector(".center-col");
  if (col) setRect(col, { left: 0, width: 0, height: 0 });
});

describe("OVLY-01 & OVLY-09: ToastHost + ConnectionBanner collision, solid popover material, hover-pause & role=alert", () => {
  test("ToastHost and ConnectionBanner CSS use solid --popover material, safe-area-inset-top, and coordinated offset with zero glass", () => {
    const toastCss = read("components/ui/toast-host.module.css");
    assert.doesNotMatch(toastCss, /--glass-surface|backdrop-filter/);
    assert.match(toastCss, /background:\s*var\(--popover\)/);
    assert.match(toastCss, /box-shadow:\s*var\(--popover-shadow\)/);
    assert.match(toastCss, /top:\s*calc\(env\(safe-area-inset-top,\s*0px\)\s*\+\s*56px\)/);
    assert.match(toastCss, /transform:\s*translate3d\(-50%,\s*var\(--connection-banner-offset,\s*0px\),\s*0\)/);
    assert.match(toastCss, /transition:\s*transform\s+var\(--motion-medium\)\s+var\(--ease-standard\)/);
    const errorRule = toastCss.match(/\.error\s*\{[^}]*\}/)?.[0] ?? "";
    assert.doesNotMatch(errorRule, /color:\s*var\(--accent-red\)/, "error toast body text must remain bright (--text-bright), not dim --accent-red");

    const bannerCss = read("components/ui/connection-banner.module.css");
    assert.match(bannerCss, /background:\s*var\(--popover\)/);
    assert.match(bannerCss, /border-radius:\s*var\(--radius-xl\)/);
    assert.doesNotMatch(bannerCss, /\.retry\b/, "hand-rolled capsule .retry button removed in favor of shared <Button>");
  });

  test("ConnectionBanner publishes --connection-banner-offset (height + 8px gap), uses shared xs elevated Button, and clears offset on reconnect", async () => {
    const col = document.querySelector(".center-col");
    setRect(col, { left: 200, top: 40, width: 800, height: 600 });

    const view = await render(h("div", null,
      h(ConnectionBanner, { graceMs: 15 }),
      h(ToastHost),
    ));

    try {
      await view.act(async () => {
        window.dispatchEvent(new window.CustomEvent("op:browser-connection", { detail: { connected: false } }));
        await wait(35);
      });

      const banner = document.querySelector("[data-connection-banner]");
      assert.ok(banner, "ConnectionBanner mounted");
      const retryBtn = banner.querySelector('button[data-slot="button"]');
      assert.ok(retryBtn, "Retry uses shared <Button>");
      assert.equal(retryBtn.dataset.variant, "elevated");
      assert.equal(retryBtn.dataset.size, "xs");

      const host = banner.parentElement;
      setRect(host, { left: 420, top: 56, width: 360, height: 36 });
      await view.act(async () => {
        resizeObservers.trigger(host);
      });
      assert.equal(
        document.documentElement.style.getPropertyValue("--connection-banner-offset"),
        "44px",
        "publishes banner height (36px) + 8px gap",
      );

      await view.act(async () => {
        window.dispatchEvent(new window.CustomEvent("op:browser-connection", { detail: { connected: true } }));
      });
      assert.equal(
        document.documentElement.style.getPropertyValue("--connection-banner-offset"),
        "",
        "clears offset when reconnected",
      );
    } finally {
      await view.unmount();
    }
  });

  test("ToastHost renders role=alert for errors, role=status for info, and pauses auto-dismiss on hover/focus", async () => {
    const view = await render(h(ToastHost));
    try {
      await view.act(async () => {
        showToast("Saved cleanly", { tone: "info", duration: 60 });
        showToast("Cannot reach worker", { tone: "error", duration: 60 });
      });

      const infoToast = document.querySelector('[data-toast-tone="info"]');
      const errorToast = document.querySelector('[data-toast-tone="error"]');
      assert.ok(infoToast && errorToast);
      assert.equal(infoToast.getAttribute("role"), "status");
      assert.equal(infoToast.getAttribute("aria-live"), "polite");
      assert.equal(errorToast.getAttribute("role"), "alert");
      assert.equal(errorToast.getAttribute("aria-live"), "assertive");
      assert.ok(errorToast.querySelector('button[data-slot="button"][data-size="icon-xs"]'), "error toast has xs dismiss Button");

      // Hover-pause on errorToast while infoToast expires normally.
      await view.act(async () => {
        errorToast.dispatchEvent(new window.Event("mouseover", { bubbles: true }));
        await wait(110);
      });
      assert.equal(document.querySelector('[data-toast-tone="info"]'), null, "unhovered info toast auto-dismissed");
      assert.ok(document.querySelector('[data-toast-tone="error"]'), "hovered error toast paused auto-dismiss");

      // Focus-pause keeps it alive even after mouse leaves, then blur lets it dismiss.
      const dismissBtn = errorToast.querySelector("button");
      await view.act(async () => {
        dismissBtn.dispatchEvent(new window.Event("focusin", { bubbles: true }));
        errorToast.dispatchEvent(new window.Event("mouseout", { bubbles: true }));
        await wait(110);
      });
      assert.ok(document.querySelector('[data-toast-tone="error"]'), "focused error toast stays paused after mouseleave");

      await view.act(async () => {
        const blur = new window.Event("focusout", { bubbles: true });
        Object.defineProperty(blur, "relatedTarget", { value: null });
        dismissBtn.dispatchEvent(blur);
        await wait(110);
      });
      assert.equal(document.querySelector('[data-toast-tone="error"]'), null, "toast dismisses once hover and focus end");
    } finally {
      await view.unmount();
    }
  });
});

describe("OVLY-03: MenuOverlayLayout stamps data-menu-overlay on html and wrapper", () => {
  test("renders wrapper data-menu-overlay in SSR and syncs html attribute on mount/unmount with zero warnings", async () => {
    const ssr = renderToStaticMarkup(h(MenuOverlayLayout, null, h("span", null, "menu")));
    assert.match(ssr, /data-menu-overlay=""/);

    const view = await render(h(MenuOverlayLayout, null, h("span", null, "menu")));
    assert.equal(document.documentElement.hasAttribute("data-menu-overlay"), true);
    assert.ok(view.container.querySelector("[data-menu-overlay]"));
    await view.unmount();
    assert.equal(document.documentElement.hasAttribute("data-menu-overlay"), false);
  });
});

describe("OVLY-11: ControlTips tooltip layer, Escape dismiss, keyboard focus-visible, and vertical clamping", () => {
  test("uses z-(--z-tooltip), shows on keyboard :focus-visible, dismisses on Escape, and clamps vertically", async () => {
    const view = await render(
      h("div", null,
        h(ControlTips),
        h("button", { id: "kb-btn", type: "button", "data-tip": "Settings", "data-tip-keys": "⌘ ," }, "gear"),
      ),
    );
    const btn = view.container.querySelector("#kb-btn");
    setRect(btn, { left: 20, top: 200, width: 28, height: 28 });

    const origMatches = btn.matches.bind(btn);
    let focusVisibleState = false;
    btn.matches = (sel) => (sel === ":focus-visible" ? focusVisibleState : origMatches(sel));

    try {
      // Non-keyboard focus does not trigger tooltip.
      await view.act(() => {
        btn.dispatchEvent(new window.Event("focusin", { bubbles: true }));
      });
      assert.equal(document.querySelector('[role="tooltip"]'), null);

      // Keyboard :focus-visible reveals tooltip at z-(--z-tooltip).
      focusVisibleState = true;
      await view.act(() => {
        btn.dispatchEvent(new window.Event("focusin", { bubbles: true }));
      });
      const tip = document.querySelector('[role="tooltip"]');
      assert.ok(tip, "tooltip appears on keyboard :focus-visible");
      assert.match(tip.className, /z-\(--z-tooltip\)/);
      assert.doesNotMatch(tip.className, /z-\(--z-drag\)/);
      assert.match(tip.textContent, /Settings/);

      // Escape dismisses tooltip (WCAG 1.4.13).
      await view.act(() => {
        const esc = new window.Event("keydown", { bubbles: true });
        Object.defineProperty(esc, "key", { value: "Escape" });
        document.dispatchEvent(esc);
      });
      assert.equal(document.querySelector('[role="tooltip"]'), null, "Escape dismisses open tooltip");

      // Re-open on focusin and verify focusout dismisses.
      await view.act(() => {
        btn.dispatchEvent(new window.Event("focusin", { bubbles: true }));
      });
      assert.ok(document.querySelector('[role="tooltip"]'));
      await view.act(() => {
        btn.dispatchEvent(new window.Event("focusout", { bubbles: true }));
      });
      assert.equal(document.querySelector('[role="tooltip"]'), null, "focusout hides tooltip");

      // Vertical & horizontal clamping helper prevents top/bottom/side overflow.
      assert.deepEqual(
        clampTipToViewport({ left: 100, right: 200, top: -14, bottom: 18 }, { width: 1200, height: 700 }),
        { dx: 0, dy: 22 },
      );
      assert.deepEqual(
        clampTipToViewport({ left: 100, right: 200, top: 680, bottom: 720 }, { width: 1200, height: 700 }),
        { dx: 0, dy: -28 },
      );
      assert.deepEqual(
        clampTipToViewport({ left: -10, right: 90, top: 100, bottom: 130 }, { width: 1200, height: 700 }),
        { dx: 18, dy: 0 },
      );
    } finally {
      await view.unmount();
    }
  });
});

describe("OVLY-06 & OVLY-17: AvatarPicker Upload safety, zh localization, bounded initial input & accent swatch ring", () => {
  test("Avatar falls back to letter chip instead of empty hole when upload file is missing", () => {
    const html = renderToStaticMarkup(
      h(Avatar, { name: "Ada", config: { kind: "upload", file: undefined } }),
    );
    assert.match(html, />A<\/span>/);
  });

  test("switching to Upload tab never emits { kind: 'upload', file: undefined }, localizes zh copy, bounds initial input, and uses active accent swatch ring", async () => {
    globalThis.__r2w1Locale = "zh";
    const emitted = [];
    const initialConfig = { kind: "dicebear", style: "shapes", seed: "Ada" };
    const palette = ["#4f8ef7", "#5aad4e", "#e0445a"];

    const view = await render(
      h(AvatarPicker, {
        value: initialConfig,
        onChange: (next) => emitted.push(next),
        name: "Ada",
        letterBg: "#4f8ef7",
        letterText: "A",
        colors: palette,
      }),
    );

    try {
      // 1. DiceBear styles are localized in zh.
      assert.match(view.container.textContent, /几何图形/);
      assert.match(view.container.textContent, /机器人/);

      // 2. Click Upload tab — must NOT emit `{ kind: "upload", file: undefined }`!
      const uploadTab = [...view.container.querySelectorAll('[data-slot="toggle-group-item"]')]
        .find((el) => el.textContent?.includes("上传"));
      assert.ok(uploadTab, "Upload tab exists");
      await view.act(() => { uploadTab.click(); });
      assert.equal(emitted.length, 0, "clicking Upload tab must preserve previous avatar without emitting undefined file");
      assert.ok(view.container.querySelector("[data-upload-placeholder]"), "shows clear upload placeholder");
      assert.match(view.container.textContent, /在选定图片前，当前头像保持不变/);
      assert.doesNotMatch(view.container.textContent, /Animated GIF \/ WebP play in place/);

      // 3. Switch to Letter tab — verify bounded initial input & human-readable zh swatch labels + accent ring.
      const letterTab = [...view.container.querySelectorAll('[data-slot="toggle-group-item"]')]
        .find((el) => el.textContent?.includes("字母"));
      assert.ok(letterTab, "Letter tab exists");
      await view.act(() => { letterTab.click(); });
      assert.deepEqual(emitted.at(-1), { kind: "letter" });
    } finally {
      await view.unmount();
    }

    // Render directly in letter mode to inspect initial input & color swatches.
    const letterView = await render(
      h(AvatarPicker, {
        value: { kind: "letter" },
        onChange: () => {},
        name: "Ada",
        letterBg: "#4f8ef7",
        letterText: "A",
        colors: palette,
      }),
    );
    try {
      const initialInput = letterView.container.querySelector("#avatar-letter-initial");
      assert.ok(initialInput, "initial input renders");
      assert.match(initialInput.className, /\bw-16\b/);
      assert.match(initialInput.className, /\btext-center\b/);
      assert.notEqual(
        initialInput.parentElement?.getAttribute("data-slot"),
        "field",
        "initial input is wrapped so Field *:w-full cannot stretch it",
      );

      const swatches = [...letterView.container.querySelectorAll('[aria-label="general.avatar.color"] [role="radio"]')];
      assert.equal(swatches.length, 3);
      for (const swatch of swatches) {
        const label = swatch.getAttribute("aria-label") ?? "";
        assert.doesNotMatch(label, /^#[0-9a-f]{6}$/i, "swatch aria-label must be human-readable, not raw hex");
        assert.match(swatch.className, /var\(--primary\)/, "swatch active ring uses active --primary accent");
        assert.doesNotMatch(swatch.className, /ring-\[3px\]/, "removed faint 3px grey ring");
      }
      assert.equal(describeSwatchColor("#4f8ef7", (_en, zh) => zh), "蓝色");
      assert.equal(describeSwatchColor("#4f8ef7", (en) => en), "Blue");
    } finally {
      await letterView.unmount();
    }

    // 4. Clearing an existing uploaded avatar reverts to a valid non-upload avatar (never undefined file).
    const cleared = [];
    const uploadView = await render(
      h(AvatarPicker, {
        value: { kind: "upload", file: "data:image/png;base64,AA" },
        onChange: (next) => cleared.push(next),
        name: "Ada",
      }),
    );
    try {
      const clearBtn = [...uploadView.container.querySelectorAll("button")]
        .find((el) => el.textContent?.includes("清除"));
      assert.ok(clearBtn, "Clear button renders for active uploaded avatar");
      await uploadView.act(() => { clearBtn.click(); });
      assert.equal(cleared.length, 1);
      assert.notEqual(cleared[0].kind, "upload", "Clear never emits { kind: 'upload', file: undefined }");
    } finally {
      await uploadView.unmount();
    }
  });
});

describe("OVLY-13 & DATA-25: FolderPicker uses shared <Field> + <Input> and guards close during validation", () => {
  test("renders shared Input + FieldError with overflow-wrap and hides close button while validating", async () => {
    let resolveValidate;
    const realFetch = globalThis.fetch;
    globalThis.fetch = async (_url, init) => {
      const body = JSON.parse(init.body);
      if (!body.manual_path) {
        return { ok: true, status: 200, async json() { return { path: null, unsupported: true }; } };
      }
      return await new Promise((resolve) => { resolveValidate = resolve; });
    };

    let picker;
    function Probe() {
      picker = useFolderPicker();
      return picker.folderPickerDialog;
    }

    const view = await render(h(Probe));
    try {
      let pickedPromise;
      await view.act(() => { pickedPromise = picker.pickFolder("/srv/start"); });

      const field = view.container.querySelector('[data-slot="field"]');
      const input = view.container.querySelector('input[data-slot="input"]');
      assert.ok(field, "uses shared <Field>");
      assert.ok(input, "uses shared <Input>");
      assert.equal(globalThis.__r2w1DialogContentProps?.showCloseButton, true);

      // Submit invalid path — while validating, close button is hidden.
      await view.act(async () => {
        view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
        await Promise.resolve();
      });
      assert.equal(globalThis.__r2w1DialogContentProps?.showCloseButton, false, "close × guarded during validation");

      // Reject validation — verify aria-invalid + aria-describedby + wrapping FieldError.
      await view.act(async () => {
        resolveValidate({
          ok: false,
          status: 400,
          async json() { return { path: null, error: "/very/long/unhyphenated/server/path/does/not/exist" }; },
        });
        await wait(10);
      });
      const updatedInput = view.container.querySelector('input[data-slot="input"]');
      const errorEl = view.container.querySelector('[data-slot="field-error"]');
      assert.ok(errorEl, "renders shared <FieldError>");
      assert.equal(updatedInput.getAttribute("aria-invalid"), "true");
      assert.equal(updatedInput.getAttribute("aria-describedby"), errorEl.id);
      assert.match(errorEl.className, /\[overflow-wrap:anywhere\]/);
      assert.equal(globalThis.__r2w1DialogContentProps?.showCloseButton, true, "close × restored after error");

      // Cancel cleanly resolves promise to null.
      const cancelBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent === "Cancel");
      await view.act(() => { cancelBtn.click(); });
      assert.equal(await pickedPromise, null);
    } finally {
      globalThis.fetch = realFetch;
      await view.unmount();
    }
  });
});

describe("OVLY-20 & OVLY-22: ZoomIndicator and ShellLoading polish", () => {
  test("ZoomIndicator uses shared Button size=xs, POPOVER_SURFACE, and concentric rounded-xl p-1", async () => {
    let listener = null;
    globalThis.__r2w1Bridge = {
      isDesktop: true,
      zoom: {
        step: async () => ({ factor: 1, percent: 100 }),
        onChanged: (cb) => { listener = cb; return () => {}; },
      },
    };
    const view = await render(h(ZoomIndicator, { hideDelayMs: 5000 }));
    try {
      await view.act(() => { listener({ factor: 1.25, percent: 125 }); });
      const hud = document.querySelector("[data-zoom-indicator]");
      assert.ok(hud);
      assert.match(hud.className, /\brounded-xl\b/);
      assert.match(hud.className, /\bp-1\b/);
      assert.match(hud.className, /\bbg-popover\b/);
      const btn = hud.querySelector('button[data-slot="button"]');
      assert.ok(btn, "Reset uses shared <Button>");
      assert.equal(btn.dataset.variant, "ghost");
      assert.equal(btn.dataset.size, "xs");
    } finally {
      await view.unmount();
    }
  });

  test("ShellLoading matches center-card --bg-primary surface and shows delayed reduced-motion-safe skeleton only after stall", async () => {
    const css = read("app/(shell)/shell-loading.module.css");
    assert.match(css, /background:\s*var\(--bg-primary\)/);
    assert.doesNotMatch(css, /--bg-secondary/);

    const view = await render(h(ShellLoading));
    try {
      assert.ok(view.container.querySelector("[data-route-pending]"));
      assert.equal(view.container.querySelector('[data-slot="delayed-loading"]'), null, "stays blank initially");
      await view.act(async () => { await wait(280); });
      const skeleton = view.container.querySelector('[data-slot="delayed-loading"]');
      assert.ok(skeleton, "reveals delayed skeleton if chunk stalls");
      const line = skeleton.querySelector('[data-slot="skeleton-line"]');
      assert.match(line.className, /motion-reduce:animate-none/);
      assert.equal(view.container.textContent.trim(), "", "keeps waiting silent with zero text");
    } finally {
      await view.unmount();
    }
  });
});
