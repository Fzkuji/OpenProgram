import type { FileTreeIcons } from "@pierre/trees";
import { SOLAR_BODIES } from "@/components/solar-icons/bodies";
import {
  computeFileColumnLayout,
  FILE_ALL_COLUMNS_MIN_WIDTH,
  FILE_SIZE_COL_CSS,
  fileColumnGrid,
  fileColumnsWidth,
  fileColumnWidths,
  nameAndSizeGrid,
} from "./file-column-layout";

export {
  computeFileColumnLayout,
  FILE_ALL_COLUMNS_MIN_WIDTH,
  FILE_SIZE_COL_CSS,
  fileColumnGrid,
  fileColumnsWidth,
  fileColumnWidths,
  nameAndSizeGrid,
};

export const pierreTreeIcons: FileTreeIcons = {
  set: "complete", colored: true,
  byFileName: Object.fromEntries(Object.getOwnPropertyNames(Object.prototype).map(name => [name.toLowerCase(), "file-tree-builtin-default"])),
  byFileExtension: Object.fromEntries(Object.getOwnPropertyNames(Object.prototype).map(name => [name.toLowerCase(), "file-tree-builtin-default"])),
  remap: { "file-tree-icon-chevron": "openprogram-folder" },
  // The main sidebar's Solar folder (duotone, --folder-color); the row's
  // expanded state swaps in Solar folder-open.
  spriteSheet: `<svg xmlns="http://www.w3.org/2000/svg" width="0" height="0" aria-hidden="true"><symbol id="openprogram-folder" viewBox="0 0 24 24"><g style="display:var(--op-folder-closed,inline)">${SOLAR_BODIES.folder}</g><g style="display:var(--op-folder-open,none)">${SOLAR_BODIES["folder-open"]}</g></symbol></svg>`,
};

export const pierreTreeCSS = `
:host { --trees-font-family-override: var(--right-panel-font-family, var(--font-sans)); --trees-font-size-override: var(--right-panel-text-size, var(--fs-sm)); --trees-bg-override: var(--files-tree-bg, var(--bg-secondary)); --trees-padding-inline-override: 8px; --trees-fg-override: var(--text-secondary); --trees-indent-guide-bg-override: color-mix(in srgb, var(--text-muted) 60%, transparent); font-family: inherit; }
/* Pierre's own indent guides, one per level on the parent's icon axis, always shown
   (Pierre fades them in only on hover and for the focused row's parent). */
[data-item-section="spacing-item"] { opacity: 1; }
[data-item-type="folder"] > [data-item-section="icon"] > svg { transform: none !important; color: var(--folder-color); }
[data-item-type="folder"][aria-expanded="true"], [data-item-type="folder"][data-file-tree-sticky-row="true"] { --op-folder-closed: none; --op-folder-open: inline; }
[data-item-selected="true"]::before { outline: none !important; }
/* Inline-size container on the virtualized root drives column alignment and the
   720px metadata breakpoint purely in CSS (0 JS custom-property writes on drag). */
[data-file-tree-virtualized-root="true"] { width: 100%; container-type: inline-size; container-name: op-files-tree; }
/* Rows scroll out of sight 6px above the panel edge, as they sit 6px in at the sides
   (Pierre clamps scrolling to the list height, so padding here would never show). */
[data-file-tree-virtualized-scroll="true"] { padding-inline: 0; margin-bottom: 6px; overflow-x: hidden; contain: layout style; }
/* The app's overlay thumb (attachOverlayScrollbar) replaces the vertical bar, so rows reach the right edge. */
[data-file-tree-virtualized-scroll="true"] { scrollbar-gutter: auto; }
[data-file-tree-virtualized-scroll="true"]::-webkit-scrollbar:vertical { width: 0; }
[data-type="item"] { width: calc(100% - 12px); box-sizing: border-box; margin-inline: 6px; padding-inline: 6px; }
[data-file-tree-virtualized-list="true"], [data-file-tree-sticky-overlay="true"] { width: 100%; }
[data-item-section="spacing"] { max-width: max(0px, calc(100cqi - 108px - var(--op-files-cols, 1) * (clamp(72px, calc(100cqi - 138px), 100px) + 6px))); flex-shrink: 0; overflow: hidden; }
[data-item-section="content"] { flex: 1 1 0; }
[data-item-section="decoration"] { width: clamp(72px, calc(100cqi - 138px), 100px); flex: none; font-size: var(--right-panel-meta-size, var(--fs-2xs)); line-height: var(--right-panel-line-height, normal); color: var(--text-secondary); white-space: nowrap; }
[data-item-section="decoration"] > span { display: grid; grid-template-columns: 1fr; width: 100%; max-width: none; }
[data-item-section="decoration"] > span > span:not(:first-child) { display: none; }
[data-item-section="decoration"] > span > span { min-width: 0; box-sizing: border-box; padding: 0 10px 0 12px; overflow: hidden; text-overflow: ellipsis; text-align: left; }
/* Size ends flush with the row when it is the last column. */
[data-item-section="decoration"] > span > span:first-child { text-align: right; padding-left: 6px; padding-right: 0; }
@container op-files-tree (min-width: 720px) {
  [data-item-section="spacing"] { max-width: max(0px, calc(100cqi - 108px - var(--op-files-cols, 1) * 446px)); }
  [data-item-section="decoration"] { width: 440px; }
  [data-item-section="decoration"] > span { grid-template-columns: 100px 200px 140px; width: 440px; }
  [data-item-section="decoration"] > span > span:not(:first-child) { display: block; }
  [data-item-section="decoration"] > span > span:first-child { padding-left: 12px; padding-right: 10px; }
}
[data-item-section="decoration"] span[style*="--op-size-scanning"] { animation: folder-size-pulse 1.8s ease-in-out infinite; }
/* As styles/base/personal.css, whose rule does not reach into this shadow root. */
::highlight(personal) { color: transparent; background-color: var(--text-muted); text-shadow: none; }
@keyframes folder-size-pulse { 0%, 100% { opacity: 1; } 50% { opacity: .45; } }
@media (prefers-reduced-motion: reduce) { [data-item-section="decoration"] span[style*="--op-size-scanning"] { animation: none; } }
`;
