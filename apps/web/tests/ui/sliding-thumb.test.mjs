// The sliding face of a choice groove is placed by its ResizeObserver's first
// report (after the browser lays the page out, before it paints), not by a
// measurement in the layout effect, which would lay the new page out once
// more in the middle of React's commit.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../_support/dom.mjs";

installLoader({});
installDom();

const { createElement: h } = await import("react");
const { SlidingThumb } = await import("../../components/ui/sliding-thumb.tsx");

afterEach(() => { document.body.innerHTML = ""; });

function Groove() {
  return h("div", { "data-groove": "" },
    h(SlidingThumb, { selector: '[data-state="on"]' }),
    h("button", { "data-state": "off" }, "One"),
    h("button", { "data-state": "on" }, "Two"),
  );
}

test("mounting measures nothing; the observer's first report places the face", async () => {
  let reads = 0;
  const proto = window.HTMLElement.prototype;
  const realRect = proto.getBoundingClientRect;
  proto.getBoundingClientRect = function () { reads += 1; return realRect.call(this); };
  try {
    const view = await render(h(Groove));
    const groove = view.container.querySelector("[data-groove]");
    const face = view.container.querySelector('[data-slot="sliding-thumb"]');
    assert.equal(reads, 0, "no layout read while React commits");
    assert.equal(face.style.transform, "", "not placed yet");

    for (const name of ["clientLeft", "clientTop"]) Object.defineProperty(groove, name, { value: 0 });
    Object.defineProperty(groove, "clientWidth", { value: 200 });
    setRect(groove, { left: 10, top: 5, width: 200, height: 30 });
    setRect(groove.children[2], { left: 110, top: 7, width: 90, height: 26 });
    resizeObservers.trigger();
    assert.ok(reads > 0);
    assert.equal(face.style.transform, "translate(100px, 2px)");
    assert.equal(face.style.width, "90px");
    assert.equal(face.style.opacity, "1");
    await view.unmount();
  } finally {
    proto.getBoundingClientRect = realRect;
  }
});
