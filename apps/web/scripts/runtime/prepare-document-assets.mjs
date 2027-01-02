/** Pinned local decoder assets. No runtime CDN or document upload is required.
 *  Written to public/document-assets, or to the directory named as the first
 *  argument: the browser tests prepare their own copy, so runs side by side
 *  never replace the files another one is reading. */
import { createRequire } from "node:module";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { cpSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";
const require = createRequire(import.meta.url);
const source = dirname(require.resolve("pdfjs-dist/package.json"));
const pkg = JSON.parse(readFileSync(join(source, "package.json"), "utf8"));
if (pkg.version !== "6.3.289") throw new Error("PDF asset version does not match the reviewed decoder.");
const output = process.argv[2] ? resolve(process.argv[2]) : fileURLToPath(new URL("../../public/document-assets", import.meta.url));
const target = join(output, "pdfjs");
rmSync(target, { recursive: true, force: true });
mkdirSync(target, { recursive: true });
// Use the upstream compatibility build in both realms: the pinned desktop
// Chromium lacks APIs such as Uint8Array.toHex used by the modern worker.
const distribution = "legacy/build";
for (const name of ["pdf.mjs", "pdf.worker.mjs"]) cpSync(join(source, distribution, name), join(target, name));
for (const name of ["cmaps", "standard_fonts", "wasm", "LICENSE"]) cpSync(join(source, name), join(target, name), { recursive: true });
for (const name of ["pdf_viewer.mjs", "pdf_viewer.css", "images"]) cpSync(join(source, "legacy/web", name), join(target, name), { recursive: true });
// Upstream generic viewer styles include names shared by the application shell.
// Scope both selectors and root variables to the mounted PDF reader.
const viewerCss = readFileSync(join(target, "pdf_viewer.css"), "utf8");
writeFileSync(join(target, "pdf_viewer.css"), `@scope ([data-pdf-reader]) {\n${viewerCss.replaceAll(":root", ":scope")}\n}\n`);

const replaceExact = (content, targetStr, replacementStr, label) => {
  if (!content.includes(targetStr)) {
    throw new Error(`PDF asset patch "${label}" did not match pdfjs-dist ${pkg.version}.`);
  }
  return content.replace(targetStr, replacementStr);
};

// Patch verified upstream pdfjs-dist@6.3.289 `pdf.mjs` hot spots:
// 1. `TextLayer.#getCtx` appends its hidden scratch `<canvas>` to
//    `document.body`, causing Blink's `ctx.measureText()` inside
//    `TextLayer.#layout` to force a full document-wide `UpdateLayoutTree`
//    across 20,000+ app elements (~50ms per zoom step) whenever any CSS
//    variable (such as `--scale-factor`) was dirtied. A detached `<canvas>`
//    produces bit-identical metrics with zero document style invalidation.
// 2. `DrawLayer.#hasSelection` calls `document.getSelection()` inside its
//    TextLayer `MutationObserver` on every newly scrolled-in page even when
//    no selection exists; Blink's `DOMSelection::rangeCount()` and
//    `isCollapsed` force synchronous `UpdateStyleAndLayout` across 6,800+
//    elements mid-scroll. Track active non-collapsed selections passively via
//    `DrawLayer`'s existing `selectionchange` listener (`#hasActiveSelection`)
//    so `#hasSelection()` is a zero-layout boolean check when idle.
const coreMjsPath = join(target, "pdf.mjs");
let coreMjs = readFileSync(coreMjsPath, "utf8");
coreMjs = replaceExact(
  coreMjs,
  `      const canvas = document.createElement("canvas");\n      canvas.style.cssText = "position:absolute;top:0;left:0;width:0;height:0;display:none;" + "letter-spacing:normal;word-spacing:normal";\n      canvas.lang = lang;\n      document.body.append(canvas);`,
  `      const canvas = document.createElement("canvas");\n      canvas.style.cssText = "position:absolute;top:0;left:0;width:0;height:0;display:none;" + "letter-spacing:normal;word-spacing:normal";\n      canvas.lang = lang;`,
  "keep TextLayer measureText canvas detached from document.body",
);
coreMjs = replaceExact(
  coreMjs,
  `  static #selections = new Set();\n  static #isSelecting = false;`,
  `  static #selections = new Set();\n  static #isSelecting = false;\n  static #hasActiveSelection = false;`,
  "add passive selection state flag to DrawLayer",
);
coreMjs = replaceExact(
  coreMjs,
  `  static #hasSelection() {\n    const selection = document.getSelection();\n    return !!selection && !selection.isCollapsed;\n  }`,
  `  static #hasSelection() {\n    if (!this.#hasActiveSelection && !this.#isSelecting) {\n      return false;\n    }\n    const selection = document.getSelection();\n    return !!selection && !selection.isCollapsed;\n  }`,
  "avoid forced layout in DrawLayer.#hasSelection via passive selectionchange state",
);
coreMjs = replaceExact(
  coreMjs,
  `  static #selectionChange() {\n    const selection = document.getSelection();\n    if (!selection || selection.isCollapsed) {\n      for (const root of this.#selections) {\n        root.remove();\n      }\n      this.#selections.clear();\n      return;\n    }\n    const rotators = new WeakMap();`,
  `  static #selectionChange() {\n    const selection = document.getSelection();\n    if (!selection || selection.isCollapsed) {\n      this.#hasActiveSelection = false;\n      for (const root of this.#selections) {\n        root.remove();\n      }\n      this.#selections.clear();\n      return;\n    }\n    this.#hasActiveSelection = true;\n    const rotators = new WeakMap();`,
  "update DrawLayer passive selection state in #selectionChange",
);
coreMjs = replaceExact(
  coreMjs,
  `        if (DrawLayer.#textLayerSet.size === 0) {\n          DrawLayer.#selectionChangeAC?.abort();\n          DrawLayer.#selectionChangeAC = null;\n          DrawLayer.#isSelecting = false;\n        }`,
  `        if (DrawLayer.#textLayerSet.size === 0) {\n          DrawLayer.#selectionChangeAC?.abort();\n          DrawLayer.#selectionChangeAC = null;\n          DrawLayer.#isSelecting = false;\n          DrawLayer.#hasActiveSelection = false;\n        }`,
  "reset DrawLayer passive selection state on cleanup",
);
writeFileSync(coreMjsPath, coreMjs);

// Patch verified upstream pdfjs-dist@6.3.289 `pdf_viewer.mjs` DOM/style hot
// spots that degrade 120Hz scrolling, zoom, and multi-tab switching while a
// PDF stays mounted:
// 1. `#updateContainerHeightCss` writes `--viewer-container-height` onto
//    `document.documentElement.style` (`docStyle`), invalidating styles across
//    10,000+ app elements (46–122ms forced style recalc) on every PDF tab
//    switch/resize. Scope it to `this.container.style` and ignore hidden (0px)
//    heights.
// 2. `TextLayerBuilder`'s global `document` keyup/pointerup/blur/selectionchange
//    listener unconditionally calls `textLayer.append(end)` + inline style
//    writes on every rendered page even when not selecting (causing 475ms LoAFs
//    on Tab keyup and unfocused clicks). Guard no-op resets and skip
//    `selectionchange` work when no PDF textLayer intersects the selection.
// 3. `TextAccessibilityManager.enable()` eagerly sorts every text-layer span
//    using `getBoundingClientRect()` inside an O(N log N) comparator on every
//    page render during scroll/zoom (~6,851 forced styles per wheel sweep),
//    even on pages with zero annotations. Defer sorting until annotations/
//    pointers actually query `#textChildren` and cache rects in a single O(N)
//    pass before sorting.
// 4. `PDFPageView.draw()` builds secondary DOM layers (500-span `.textLayer`,
//    `annotationLayer`, `#ensureSorted()`, `structTreeLayer`, `drawLayer`,
//    `annotationEditorLayer`) right after `_drawCanvas` finishes, stalling
//    active 120Hz wheel scrolling. When the viewport marks active wheel scroll
//    (`__opIsScrolling()`), let `_drawCanvas` finish immediately so upcoming
//    page canvases draw at full speed and defer secondary layer construction
//    until scroll settles (~90ms) or pointer/Find/annotation interaction.
// 5. `TextLayerBuilder` inherits `--scale-factor` from `.pdfViewer`, causing
//    every zoom commit to force Blink to recalculate style across 12x every
//    `.textLayer` span on every rendered page (~64ms / 24,475 elements on 7
//    pages, scaling linearly with page count). Pin `--scale-factor` and
//    `--total-scale-factor` on `.textLayer` at initial render and scale via
//    the independent CSS `scale` property (which composes cleanly with
//    `[data-main-rotation]` `transform`), turning zoom style recalc into O(1)
//    per page (~2.5ms total) and skipping redundant per-span `TextLayer.update`.
// 6. `PDFViewer.#setScaleUpdatePages` calls `#refreshLocation()` AFTER writing
//    `--scale-factor` and resizing pages; read location BEFORE mutating styles
//    to avoid an extra forced layout flush before `scrollPageIntoView`.
const viewerMjsPath = join(target, "pdf_viewer.mjs");
let viewerMjs = readFileSync(viewerMjsPath, "utf8");
viewerMjs = replaceExact(
  viewerMjs,
  `  #updateContainerHeightCss(height = this.container.clientHeight) {\n    if (height !== this.#previousContainerHeight) {\n      this.#previousContainerHeight = height;\n      docStyle.setProperty("--viewer-container-height", \`\${height}px\`);\n    }\n  }`,
  `  #updateContainerHeightCss(height = this.container.clientHeight) {\n    if (height > 0 && height !== this.#previousContainerHeight) {\n      this.#previousContainerHeight = height;\n      this.container.style.setProperty("--viewer-container-height", \`\${height}px\`);\n    }\n  }`,
  "scope --viewer-container-height to container",
);
viewerMjs = replaceExact(
  viewerMjs,
  `    const reset = (end, textLayer) => {\n      textLayer.append(end);\n      end.style.width = "";\n      end.style.height = "";\n      textLayer.classList.remove("selecting");\n    };`,
  `    const reset = (end, textLayer) => {\n      const selecting = textLayer.classList.contains("selecting");\n      const sized = end.style.width !== "" || end.style.height !== "";\n      const misplaced = textLayer.lastElementChild !== end;\n      if (!selecting && !sized && !misplaced) {\n        return;\n      }\n      if (misplaced) {\n        textLayer.append(end);\n      }\n      if (end.style.width !== "") {\n        end.style.width = "";\n      }\n      if (end.style.height !== "") {\n        end.style.height = "";\n      }\n      if (selecting) {\n        textLayer.classList.remove("selecting");\n      }\n    };`,
  "guard no-op TextLayer reset",
);
viewerMjs = replaceExact(
  viewerMjs,
  `      for (const [textLayerDiv, endDiv] of this.#textLayers) {\n        if (activeTextLayers.has(textLayerDiv)) {\n          textLayerDiv.classList.add("selecting");\n        } else {\n          reset(endDiv, textLayerDiv);\n        }\n      }\n      if (isFirefoxOrModernChromium === undefined) {`,
  `      for (const [textLayerDiv, endDiv] of this.#textLayers) {\n        if (activeTextLayers.has(textLayerDiv)) {\n          textLayerDiv.classList.add("selecting");\n        } else {\n          reset(endDiv, textLayerDiv);\n        }\n      }\n      if (activeTextLayers.size === 0) {\n        prevRange = undefined;\n        return;\n      }\n      if (isFirefoxOrModernChromium === undefined) {`,
  "skip selectionchange work outside PDF text layers",
);
viewerMjs = replaceExact(
  viewerMjs,
  `class TextAccessibilityManager {\n  #enabled = false;\n  #textChildren = null;\n  #textNodes = new Map();\n  #waitingElements = new Map();\n  setTextMapping(textDivs) {\n    this.#textChildren = textDivs;\n  }\n  static #compareElementPositions(e1, e2) {\n    const rect1 = e1.getBoundingClientRect();\n    const rect2 = e2.getBoundingClientRect();\n    if (rect1.width === 0 && rect1.height === 0) {\n      return +1;\n    }\n    if (rect2.width === 0 && rect2.height === 0) {\n      return -1;\n    }\n    const top1 = rect1.y;\n    const bot1 = rect1.y + rect1.height;\n    const mid1 = rect1.y + rect1.height / 2;\n    const top2 = rect2.y;\n    const bot2 = rect2.y + rect2.height;\n    const mid2 = rect2.y + rect2.height / 2;\n    if (mid1 <= top2 && mid2 >= bot1) {\n      return -1;\n    }\n    if (mid2 <= top1 && mid1 >= bot2) {\n      return +1;\n    }\n    const centerX1 = rect1.x + rect1.width / 2;\n    const centerX2 = rect2.x + rect2.width / 2;\n    return centerX1 - centerX2;\n  }\n  enable() {\n    if (this.#enabled) {\n      throw new Error("TextAccessibilityManager is already enabled.");\n    }\n    if (!this.#textChildren) {\n      throw new Error("Text divs and strings have not been set.");\n    }\n    this.#enabled = true;\n    this.#textChildren = this.#textChildren.slice();\n    this.#textChildren.sort(TextAccessibilityManager.#compareElementPositions);\n    if (this.#textNodes.size > 0) {\n      const textChildren = this.#textChildren;\n      for (const [id, nodeIndex] of this.#textNodes) {\n        const element = document.getElementById(id);\n        if (!element) {\n          this.#textNodes.delete(id);\n          continue;\n        }\n        this.#addIdToAriaOwns(id, textChildren[nodeIndex]);\n      }\n    }\n    for (const [element, isRemovable] of this.#waitingElements) {\n      this.addPointerInTextLayer(element, isRemovable);\n    }\n    this.#waitingElements.clear();\n  }\n  disable() {\n    if (!this.#enabled) {\n      return;\n    }\n    this.#waitingElements.clear();\n    this.#textChildren = null;\n    this.#enabled = false;\n  }\n  removePointerInTextLayer(element) {\n    if (!this.#enabled) {\n      this.#waitingElements.delete(element);\n      return;\n    }\n    const children = this.#textChildren;\n    if (!children?.length) {\n      return;\n    }\n    const {\n      id\n    } = element;\n    const nodeIndex = this.#textNodes.get(id);\n    if (nodeIndex === undefined) {\n      return;\n    }\n    const node = children[nodeIndex];\n    this.#textNodes.delete(id);\n    let owns = node.getAttribute("aria-owns");\n    if (owns?.includes(id)) {\n      owns = owns.split(" ").filter(x => x !== id).join(" ");\n      if (owns) {\n        node.setAttribute("aria-owns", owns);\n      } else {\n        node.removeAttribute("aria-owns");\n        node.setAttribute("role", "presentation");\n      }\n    }\n  }\n  #addIdToAriaOwns(id, node) {\n    const owns = node.getAttribute("aria-owns");\n    if (!owns?.includes(id)) {\n      node.setAttribute("aria-owns", owns ? \`\${owns} \${id}\` : id);\n    }\n    node.removeAttribute("role");\n  }\n  addPointerInTextLayer(element, isRemovable) {\n    const {\n      id\n    } = element;\n    if (!id) {\n      return null;\n    }\n    if (!this.#enabled) {\n      this.#waitingElements.set(element, isRemovable);\n      return null;\n    }\n    if (isRemovable) {\n      this.removePointerInTextLayer(element);\n    }\n    const children = this.#textChildren;`,
  `class TextAccessibilityManager {\n  #enabled = false;\n  #sorted = false;\n  #pendingFlushRaf = null;\n  #textChildren = null;\n  #textNodes = new Map();\n  #waitingElements = new Map();\n  setTextMapping(textDivs) {\n    this.#textChildren = textDivs;\n    this.#sorted = false;\n  }\n  static #compareRects(rect1, rect2) {\n    if (rect1.width === 0 && rect1.height === 0) {\n      return +1;\n    }\n    if (rect2.width === 0 && rect2.height === 0) {\n      return -1;\n    }\n    const top1 = rect1.y;\n    const bot1 = rect1.y + rect1.height;\n    const mid1 = rect1.y + rect1.height / 2;\n    const top2 = rect2.y;\n    const bot2 = rect2.y + rect2.height;\n    const mid2 = rect2.y + rect2.height / 2;\n    if (mid1 <= top2 && mid2 >= bot1) {\n      return -1;\n    }\n    if (mid2 <= top1 && mid1 >= bot2) {\n      return +1;\n    }\n    const centerX1 = rect1.x + rect1.width / 2;\n    const centerX2 = rect2.x + rect2.width / 2;\n    return centerX1 - centerX2;\n  }\n  static #compareElementPositions(e1, e2) {\n    return TextAccessibilityManager.#compareRects(e1.getBoundingClientRect(), e2.getBoundingClientRect());\n  }\n  #ensureSorted() {\n    if (this.#sorted || !this.#textChildren) {\n      return;\n    }\n    this.#sorted = true;\n    if (this.#textChildren.length <= 1) {\n      return;\n    }\n    const rects = new Map();\n    for (const child of this.#textChildren) {\n      rects.set(child, child.getBoundingClientRect());\n    }\n    this.#textChildren.sort((e1, e2) => TextAccessibilityManager.#compareRects(rects.get(e1), rects.get(e2)));\n  }\n  enable() {\n    if (this.#enabled) {\n      throw new Error("TextAccessibilityManager is already enabled.");\n    }\n    if (!this.#textChildren) {\n      throw new Error("Text divs and strings have not been set.");\n    }\n    this.#enabled = true;\n    this.#sorted = false;\n    this.#textChildren = this.#textChildren.slice();\n    if (this.#textNodes.size > 0) {\n      this.#ensureSorted();\n      const textChildren = this.#textChildren;\n      for (const [id, nodeIndex] of this.#textNodes) {\n        const element = document.getElementById(id);\n        if (!element) {\n          this.#textNodes.delete(id);\n          continue;\n        }\n        this.#addIdToAriaOwns(id, textChildren[nodeIndex]);\n      }\n    }\n    if (this.#waitingElements.size > 0) {\n      const flushWaiting = () => {\n        this.#pendingFlushRaf = null;\n        if (!this.#enabled || this.#waitingElements.size === 0) {\n          return;\n        }\n        this.#ensureSorted();\n        const pending = Array.from(this.#waitingElements.entries());\n        this.#waitingElements.clear();\n        for (const [element, isRemovable] of pending) {\n          this.addPointerInTextLayer(element, isRemovable);\n        }\n      };\n      if (this.#textNodes.size === 0 && typeof requestAnimationFrame === "function") {\n        this.#pendingFlushRaf = requestAnimationFrame(flushWaiting);\n      } else {\n        flushWaiting();\n      }\n    }\n  }\n  disable() {\n    if (!this.#enabled) {\n      return;\n    }\n    if (this.#pendingFlushRaf !== null && typeof cancelAnimationFrame === "function") {\n      cancelAnimationFrame(this.#pendingFlushRaf);\n      this.#pendingFlushRaf = null;\n    }\n    this.#waitingElements.clear();\n    this.#textChildren = null;\n    this.#enabled = false;\n    this.#sorted = false;\n  }\n  removePointerInTextLayer(element) {\n    this.#waitingElements.delete(element);\n    if (!this.#enabled) {\n      return;\n    }\n    if (this.#textNodes.size === 0) {\n      return;\n    }\n    this.#ensureSorted();\n    const children = this.#textChildren;\n    if (!children?.length) {\n      return;\n    }\n    const {\n      id\n    } = element;\n    const nodeIndex = this.#textNodes.get(id);\n    if (nodeIndex === undefined) {\n      return;\n    }\n    const node = children[nodeIndex];\n    this.#textNodes.delete(id);\n    let owns = node.getAttribute("aria-owns");\n    if (owns?.includes(id)) {\n      owns = owns.split(" ").filter(x => x !== id).join(" ");\n      if (owns) {\n        node.setAttribute("aria-owns", owns);\n      } else {\n        node.removeAttribute("aria-owns");\n        node.setAttribute("role", "presentation");\n      }\n    }\n  }\n  #addIdToAriaOwns(id, node) {\n    const owns = node.getAttribute("aria-owns");\n    if (!owns?.includes(id)) {\n      node.setAttribute("aria-owns", owns ? \`\${owns} \${id}\` : id);\n    }\n    node.removeAttribute("role");\n  }\n  addPointerInTextLayer(element, isRemovable) {\n    const {\n      id\n    } = element;\n    if (!id) {\n      return null;\n    }\n    if (!this.#enabled) {\n      this.#waitingElements.set(element, isRemovable);\n      return null;\n    }\n    this.#waitingElements.delete(element);\n    if (isRemovable) {\n      this.removePointerInTextLayer(element);\n    }\n    this.#ensureSorted();\n    const children = this.#textChildren;`,
  "lazy single-pass TextAccessibilityManager sort",
);
viewerMjs = replaceExact(
  viewerMjs,
  `class TextLayerBuilder {\n  #abortSignal = null;\n  #enablePermissions = false;\n  #onAppend = null;\n  #renderingDone = false;\n  #textLayer = null;`,
  `class TextLayerBuilder {\n  #abortSignal = null;\n  #enablePermissions = false;\n  #onAppend = null;\n  #renderingDone = false;\n  #textLayer = null;\n  #baseScale = 0;\n  #baseRotation = 0;\n  syncScale(viewport) {\n    if (!this.#renderingDone || this.#baseScale <= 0 || viewport.rotation !== this.#baseRotation) {\n      return false;\n    }\n    const ratio = viewport.scale / this.#baseScale;\n    this.div.style.scale = Math.abs(ratio - 1) < 1e-4 ? "" : String(ratio);\n    return true;\n  }`,
  "add pinned scale sync to TextLayerBuilder",
);
viewerMjs = replaceExact(
  viewerMjs,
  `    if (this.#renderingDone && this.#textLayer) {\n      this.#textLayer.update({\n        viewport,\n        onBefore: this.hide.bind(this)\n      });\n      this.show();\n      return;\n    }\n    this.cancel();\n    this.#textLayer = new TextLayer({`,
  `    if (this.#renderingDone && this.#textLayer) {\n      if (this.syncScale(viewport)) {\n        this.show();\n        return;\n      }\n      this.#baseScale = viewport.scale;\n      this.#baseRotation = viewport.rotation;\n      this.div.style.setProperty("--scale-factor", String(viewport.scale));\n      this.div.style.setProperty("--total-scale-factor", String(viewport.scale * (viewport.userUnit || 1)));\n      this.div.style.scale = "";\n      this.#textLayer.update({\n        viewport,\n        onBefore: this.hide.bind(this)\n      });\n      this.show();\n      return;\n    }\n    this.cancel();\n    this.#baseScale = viewport.scale;\n    this.#baseRotation = viewport.rotation;\n    this.div.style.setProperty("--scale-factor", String(viewport.scale));\n    this.div.style.setProperty("--total-scale-factor", String(viewport.scale * (viewport.userUnit || 1)));\n    this.div.style.scale = "";\n    this.#textLayer = new TextLayer({`,
  "pin --scale-factor on TextLayerBuilder and scale via CSS scale property",
);
viewerMjs = replaceExact(
  viewerMjs,
  `  cancel() {\n    this.#textLayer?.cancel();\n    this.#textLayer = null;\n    this.#renderingDone = false;`,
  `  cancel() {\n    this.#textLayer?.cancel();\n    this.#textLayer = null;\n    this.#renderingDone = false;\n    this.#baseScale = 0;\n    this.#baseRotation = 0;\n    this.div.style.scale = "";`,
  "reset TextLayerBuilder scale state on cancel",
);
viewerMjs = replaceExact(
  viewerMjs,
  `    this.#setDimensions();\n    if (this._isStandalone) {\n      this._container?.style.setProperty("--scale-factor", this.viewport.scale);\n    }`,
  `    this.#setDimensions();\n    this.textLayer?.syncScale?.(this.viewport);\n    if (this._isStandalone) {\n      this._container?.style.setProperty("--scale-factor", this.viewport.scale);\n    }`,
  "sync TextLayerBuilder CSS scale inside PDFPageView.update",
);
viewerMjs = replaceExact(
  viewerMjs,
  `    this.clearSelection();\n    this.viewer.style.setProperty("--scale-factor", newScale * PixelsPerInch.PDF_TO_CSS_UNITS);\n    const postponeDrawing = drawingDelay >= 0 && drawingDelay < 1000;\n    this.refresh(true, {\n      scale: newScale,\n      drawingDelay: postponeDrawing ? drawingDelay : -1\n    });\n    if (postponeDrawing) {\n      this.#scaleTimeoutId = setTimeout(() => {\n        this.#scaleTimeoutId = null;\n        this.refresh();\n      }, drawingDelay);\n    }\n    const previousScale = this._currentScale;\n    this._currentScale = newScale;\n    if (!noScroll) {\n      this.#refreshLocation();`,
  `    this.clearSelection();\n    if (!noScroll) {\n      this.#refreshLocation();\n    }\n    this.viewer.style.setProperty("--scale-factor", newScale * PixelsPerInch.PDF_TO_CSS_UNITS);\n    const postponeDrawing = drawingDelay >= 0 && drawingDelay < 1000;\n    this.refresh(true, {\n      scale: newScale,\n      drawingDelay: postponeDrawing ? drawingDelay : -1\n    });\n    if (postponeDrawing) {\n      this.#scaleTimeoutId = setTimeout(() => {\n        this.#scaleTimeoutId = null;\n        this.refresh();\n      }, drawingDelay);\n    }\n    const previousScale = this._currentScale;\n    this._currentScale = newScale;\n    if (!noScroll) {`,
  "read #refreshLocation before mutating --scale-factor in #setScaleUpdatePages",
);
viewerMjs = replaceExact(
  viewerMjs,
  `    }).then(async () => {\n      if (this.renderingState !== RenderingStates.FINISHED) {\n        return;\n      }\n      this.structTreeLayer ||= new StructTreeLayerBuilder(pdfPage, viewport.rawDims);\n      const textLayerPromise = this.textLayer ? this.#renderTextLayer() : null;\n      if (this.annotationLayer) {\n        await this.#renderAnnotationLayer(textLayerPromise);\n      }\n      this.drawLayer ||= new DrawLayerBuilder({\n        pageIndex: this.id,\n        textLayer: this.enableSelectionRendering ? this.textLayer?.div : null,\n        filterFactory: this.pdfPage?.filterFactory,\n        pageColors: this.pageColors\n      });\n      await this.#renderDrawLayer();\n      this.drawLayer.setParent(canvasWrapper);\n      const {\n        annotationEditorUIManager\n      } = this.#layerProperties;\n      if (!annotationEditorUIManager) {\n        return;\n      }\n      if (this.annotationLayer || this.#annotationMode === AnnotationMode.DISABLE) {\n        this.annotationEditorLayer ||= new AnnotationEditorLayerBuilder({\n          uiManager: annotationEditorUIManager,\n          pageIndex: this.id - 1,\n          l10n,\n          structTreeLayer: this.structTreeLayer,\n          accessibilityManager: this._accessibilityManager,\n          annotationLayer: this.annotationLayer?.annotationLayer,\n          textLayer: this.textLayer,\n          drawLayer: this.drawLayer.getDrawLayer(),\n          onAppend: annotationEditorLayerDiv => {\n            this.#addLayer(annotationEditorLayerDiv, "annotationEditorLayer");\n          }\n        });\n        this.#renderAnnotationEditorLayer();\n      }\n    });`,
  `    }).then(async () => {\n      const renderSecondaryLayers = async () => {\n        if (this.renderingState !== RenderingStates.FINISHED || this.canvas !== canvas || !canvasWrapper.isConnected) {\n          return;\n        }\n        this.structTreeLayer ||= new StructTreeLayerBuilder(pdfPage, viewport.rawDims);\n        const textLayerPromise = this.textLayer ? this.#renderTextLayer() : null;\n        if (this.annotationLayer) {\n          await this.#renderAnnotationLayer(textLayerPromise);\n        }\n        this.drawLayer ||= new DrawLayerBuilder({\n          pageIndex: this.id,\n          textLayer: this.enableSelectionRendering ? this.textLayer?.div : null,\n          filterFactory: this.pdfPage?.filterFactory,\n          pageColors: this.pageColors\n        });\n        await this.#renderDrawLayer();\n        this.drawLayer.setParent(canvasWrapper);\n        const {\n          annotationEditorUIManager\n        } = this.#layerProperties;\n        if (!annotationEditorUIManager) {\n          return;\n        }\n        if (this.annotationLayer || this.#annotationMode === AnnotationMode.DISABLE) {\n          this.annotationEditorLayer ||= new AnnotationEditorLayerBuilder({\n            uiManager: annotationEditorUIManager,\n            pageIndex: this.id - 1,\n            l10n,\n            structTreeLayer: this.structTreeLayer,\n            accessibilityManager: this._accessibilityManager,\n            annotationLayer: this.annotationLayer?.annotationLayer,\n            textLayer: this.textLayer,\n            drawLayer: this.drawLayer.getDrawLayer(),\n            onAppend: annotationEditorLayerDiv => {\n              this.#addLayer(annotationEditorLayerDiv, "annotationEditorLayer");\n            }\n          });\n          this.#renderAnnotationEditorLayer();\n        }\n      };\n      if (this.renderingState !== RenderingStates.FINISHED) {\n        return;\n      }\n      const scrollHost = this.div?.closest?.("[data-pdf-viewport]");\n      if (scrollHost?.__opIsScrolling?.() && typeof scrollHost.__opWhenScrollIdle === "function") {\n        scrollHost.__opWhenScrollIdle(() => {\n          void renderSecondaryLayers().catch(() => undefined);\n        });\n        return;\n      }\n      await renderSecondaryLayers();\n    });`,
  "defer secondary page layers during active 120Hz wheel scroll",
);
writeFileSync(viewerMjsPath, viewerMjs);
function inventory(dir, prefix = "") {
  return readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name)).flatMap((entry) => {
    const name = prefix + entry.name;
    return entry.isDirectory() ? inventory(join(dir, entry.name), `${name}/`) : [{ path: name,
      sha256: createHash("sha256").update(readFileSync(join(dir, entry.name))).digest("hex") }];
  });
}
writeFileSync(join(target, "manifest.json"), JSON.stringify({ package: pkg.name, version: pkg.version, distribution, license: pkg.license, files: inventory(target) }, null, 2) + "\n");
console.log(`Prepared local PDF decoder ${pkg.version}`);

// Retain licenses for the two bundled layered-image decoders and their inflater.
const licenses = join(output, "licenses");
mkdirSync(licenses, { recursive: true });
for (const name of ["ag-psd", "utif", "pako"]) {
  const packageRoot = dirname(require.resolve(`${name}/package.json`));
  cpSync(join(packageRoot, "LICENSE"), join(licenses, `${name}.txt`));
}
