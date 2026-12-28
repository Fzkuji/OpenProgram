import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({});
installDom();

const { act, createElement: h } = await import("react");
const {
  DISCLOSURE_CLOSE_FADE_MS,
  DISCLOSURE_CLOSE_MS,
  DISCLOSURE_OPEN_MS,
  MorphLabel,
  MotionDrawer,
} = await import("../../components/ui/disclosure-motion.tsx");

function installWaapiStub() {
  const calls = [];
  const proto = window.HTMLElement.prototype;
  const origAnimate = proto.animate;
  const origRect = proto.getBoundingClientRect;

  proto.animate = function animate(keyframes, options) {
    const listeners = { finish: [], cancel: [] };
    let cancelled = false;
    const anim = {
      el: this,
      keyframes,
      options,
      get cancelled() { return cancelled; },
      paused: false,
      pause() { this.paused = true; },
      play() { this.paused = false; },
      addEventListener(type, fn) {
        if (listeners[type]) listeners[type].push(fn);
      },
      cancel() {
        if (cancelled) return;
        cancelled = true;
        for (const fn of listeners.cancel) fn();
      },
      finishNow() {
        if (cancelled) return;
        for (const fn of listeners.finish) fn();
      },
    };
    calls.push(anim);
    return anim;
  };

  proto.getBoundingClientRect = function getBoundingClientRect() {
    if (this.classList?.contains("op-motion-drawer-inner")) {
      return { width: 320, height: 120, top: 0, left: 0, right: 320, bottom: 120 };
    }
    if (this.classList?.contains("op-motion-drawer")) {
      return { width: 320, height: 80, top: 0, left: 0, right: 320, bottom: 80 };
    }
    if (this.classList?.contains("op-morph-label-inner")) {
      const len = (this.textContent || "").length;
      return { width: len * 8, height: 18, top: 0, left: 0, right: len * 8, bottom: 18 };
    }
    if (this.classList?.contains("op-morph-label")) {
      return { width: 64, height: 18, top: 0, left: 0, right: 64, bottom: 18 };
    }
    return origRect.call(this);
  };

  return {
    calls,
    restore() {
      proto.animate = origAnimate;
      proto.getBoundingClientRect = origRect;
    },
  };
}

afterEach(() => {
  document.body.innerHTML = "";
});

test("MotionDrawer holds both tracks during travel and can reverse from that height", async () => {
  const stub = installWaapiStub();
  const drawer = (open, paused) => h(MotionDrawer, { open, paused }, h("div", null, "Body"));
  const view = await render(drawer(false, false));
  try {
    await view.rerender(drawer(true, false));
    await view.rerender(drawer(true, true));
    assert.deepEqual(stub.calls.map((a) => a.paused), [true, true]);
    await view.rerender(drawer(true, false));
    assert.deepEqual(stub.calls.map((a) => a.paused), [false, false]);
    await view.rerender(drawer(true, true));
    await view.rerender(drawer(false, false));
    assert.ok(stub.calls[0].cancelled && stub.calls[1].cancelled);
    assert.equal(stub.calls[2].keyframes[0].height, "80px");
    assert.equal(stub.calls[2].paused, false);
  } finally {
    await view.unmount();
    stub.restore();
  }
});

test("MotionDrawer starts unmounted when closed, runs dual-track WAAPI open & close, and unmounts on finish", async () => {
  const stub = installWaapiStub();
  try {
    const view = await render(h(MotionDrawer, { open: false }, h("div", null, "Body")));
    assert.equal(view.container.querySelector('[data-slot="motion-drawer"]'), null);
    assert.equal(stub.calls.length, 0);

    await view.rerender(h(MotionDrawer, { open: true }, h("div", null, "Body")));
    const drawer = view.container.querySelector('[data-slot="motion-drawer"]');
    assert.ok(drawer, "drawer mounts when opened");
    assert.equal(drawer.dataset.animating, "true", "sets data-animating only while animating");
    assert.equal(stub.calls.length, 2, "spawns outer height and inner glide/fade tracks");
    assert.equal(stub.calls[0].options.duration, DISCLOSURE_OPEN_MS);
    assert.deepEqual(stub.calls[0].keyframes, [{ height: "0px" }, { height: "120px" }]);
    assert.equal(stub.calls[1].options.duration, DISCLOSURE_OPEN_MS);
    assert.equal(stub.calls[1].keyframes[1].opacity, 1);

    await view.rerender(h(MotionDrawer, { open: false }, h("div", null, "Body")));
    assert.equal(drawer.dataset.animating, "true", "sets data-animating during close");
    assert.equal(stub.calls.length, 4, "spawns outer close height and inner early fade tracks");
    assert.equal(stub.calls[0].cancelled, true);
    assert.equal(stub.calls[1].cancelled, true);
    assert.equal(stub.calls[2].options.duration, DISCLOSURE_CLOSE_MS);
    assert.equal(stub.calls[2].options.fill, "forwards");
    assert.equal(stub.calls[3].options.duration, DISCLOSURE_CLOSE_FADE_MS);
    assert.equal(stub.calls[3].keyframes[1].opacity, 0);

    // Still mounted while close animation is running, then unmounts on finish.
    assert.ok(view.container.querySelector('[data-slot="motion-drawer"]'));
    await act(async () => { stub.calls[2].finishNow(); });
    assert.equal(view.container.querySelector('[data-slot="motion-drawer"]'), null);
    await view.unmount();
  } finally {
    stub.restore();
  }
});

test("MotionDrawer clears data-animating once open animation finishes so resting drawers drop GPU layers", async () => {
  const stub = installWaapiStub();
  try {
    const view = await render(h(MotionDrawer, { open: false }, h("div", null, "Body")));
    await view.rerender(h(MotionDrawer, { open: true }, h("div", null, "Body")));
    const drawer = view.container.querySelector('[data-slot="motion-drawer"]');
    assert.equal(drawer.dataset.animating, "true");
    await act(async () => { stub.calls[0].finishNow(); stub.calls[1].finishNow(); });
    assert.equal(drawer.dataset.animating, undefined);
    await view.unmount();
  } finally {
    stub.restore();
  }
});

test("MotionDrawer clears data-animating if reduced motion disables animations mid-flight", async () => {
  const stub = installWaapiStub();
  const prevMatchMedia = window.matchMedia;
  let reduced = false;
  window.matchMedia = () => ({ matches: reduced, addEventListener() {}, removeEventListener() {} });
  try {
    const view = await render(h(MotionDrawer, { open: false, slidePx: 8 }, h("div", null, "Body")));
    await view.rerender(h(MotionDrawer, { open: true, slidePx: 8 }, h("div", null, "Body")));
    const drawer = view.container.querySelector('[data-slot="motion-drawer"]');
    assert.equal(drawer.dataset.animating, "true");
    reduced = true;
    await view.rerender(h(MotionDrawer, { open: true, slidePx: 10 }, h("div", null, "Body")));
    assert.equal(drawer.dataset.animating, undefined);
    await view.unmount();
  } finally {
    window.matchMedia = prevMatchMedia;
    stub.restore();
  }
});

test("MotionDrawer mounted initially open renders immediately without replaying open animation", async () => {
  const stub = installWaapiStub();
  try {
    const view = await render(h(MotionDrawer, { open: true }, h("div", null, "Already open")));
    assert.ok(view.container.querySelector('[data-slot="motion-drawer"]'));
    assert.equal(stub.calls.length, 0);
    await view.unmount();
  } finally {
    stub.restore();
  }
});

test("MotionDrawer reverses smoothly mid-flight without unmounting when reopened before close finishes", async () => {
  const stub = installWaapiStub();
  try {
    const view = await render(h(MotionDrawer, { open: true }, h("div", null, "Body")));
    await view.rerender(h(MotionDrawer, { open: false }, h("div", null, "Body")));
    const closeHeightAnim = stub.calls[0];
    assert.equal(stub.calls.length, 2);

    // Reopen before close finishes.
    await view.rerender(h(MotionDrawer, { open: true }, h("div", null, "Body")));
    assert.equal(closeHeightAnim.cancelled, true);
    assert.equal(stub.calls.length, 4);
    assert.equal(stub.calls[2].keyframes[0].height, "80px");
    assert.equal(stub.calls[2].keyframes[1].height, "120px");
    assert.ok(view.container.querySelector('[data-slot="motion-drawer"]'));
    await view.unmount();
  } finally {
    stub.restore();
  }
});

test("MorphLabel glides width and fades incoming text via WAAPI when text changes", async () => {
  const stub = installWaapiStub();
  try {
    const view = await render(h(MorphLabel, { text: "Details" }));
    assert.equal(stub.calls.length, 0, "no animation on initial mount");

    await view.rerender(h(MorphLabel, { text: "Hide details" }));
    assert.equal(stub.calls.length, 2, "spawns width glide and inner fade");
    assert.deepEqual(stub.calls[0].keyframes, [{ width: "56px" }, { width: "96px" }]);
    assert.deepEqual(stub.calls[1].keyframes, [{ opacity: 0.45 }, { opacity: 1 }]);
    await view.unmount();
  } finally {
    stub.restore();
  }
});
