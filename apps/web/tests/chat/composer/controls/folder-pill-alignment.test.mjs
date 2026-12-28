// Spacing and vertical alignment inside folder pills across every squeeze level
// of the composer environment row: flex gap stays 0 on .folder-pill-seg and
// .folder-pill-name, and spacing lives on each collapsible child's margin-left
// so collapsed labels/badges/dots never leave stacked or negative ghost gaps.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import postcss from "postcss";

const topBarCss = readFileSync(
  new URL("../../../../app/styles/chat/composer/top-bar-chips.css", import.meta.url),
  "utf8",
);
const envRowCss = readFileSync(
  new URL("../../../../components/chat/composer/environment-row/environment-row.module.css", import.meta.url),
  "utf8",
);

const topBarRoot = postcss.parse(topBarCss);
const envRowRoot = postcss.parse(envRowCss);

function finalDeclaration(root, selector, property) {
  let value;
  root.walkRules((rule) => {
    if (rule.parent?.type === "atrule" && rule.parent.name === "media") return;
    if (!rule.selectors?.includes(selector)) return;
    rule.walkDecls(property, (declaration) => { value = declaration.value; });
  });
  return value;
}

function reducedMotionDeclaration(root, selector, property) {
  let value;
  root.walkAtRules("media", (atRule) => {
    if (!atRule.params.includes("prefers-reduced-motion: reduce")) return;
    atRule.walkRules((rule) => {
      if (!rule.selectors?.includes(selector)) return;
      rule.walkDecls(property, (declaration) => { value = declaration.value; });
    });
  });
  return value;
}

test("folder-pill segments use margin-left spacing instead of flex gap", () => {
  assert.equal(finalDeclaration(topBarRoot, ".folder-pill-seg", "--folder-pill-gap"), "0.25rem");
  assert.equal(finalDeclaration(topBarRoot, ".folder-pill-seg", "gap"), "0");
  assert.equal(finalDeclaration(topBarRoot, ".folder-pill-name", "gap"), "0");
  assert.equal(
    finalDeclaration(topBarRoot, ".folder-pill-divider + .folder-pill-seg", "padding-left"),
    undefined,
    "zero-width centered hairline needs equal padding on both segments",
  );

  for (const selector of [
    ".folder-pill-seg > .badge-short",
    ".folder-pill-name > .badge-short",
    ".git-seg > .git-seg-label",
    ".git-seg > .git-seg-badge",
  ]) {
    assert.equal(
      finalDeclaration(topBarRoot, selector, "margin-left"),
      "var(--folder-pill-gap, 0.25rem)",
      selector,
    );
  }

  assert.equal(finalDeclaration(envRowRoot, ".envChips :global(.folder-pill-seg)", "--folder-pill-gap"), "5px");
  assert.equal(finalDeclaration(envRowRoot, ".envChips :global(.folder-pill-seg)", "gap"), "0");
  assert.equal(finalDeclaration(envRowRoot, ".envChips :global(.folder-pill-name)", "gap"), "0");
  assert.equal(
    finalDeclaration(envRowRoot, '.envChips :is(button, [role="button"]):not(:global(.folder-pill-seg))', "gap"),
    "5px",
  );
});

test("hidden git-seg-dot and workdir-remove leave no negative ghost pull and stay vertically centred", () => {
  assert.equal(finalDeclaration(topBarRoot, ".workdir-badge.folder-pill .workdir-remove", "margin-left"), "0");
  assert.equal(
    finalDeclaration(topBarRoot, ".workdir-badge.folder-pill:hover .workdir-remove", "margin-left"),
    "var(--folder-pill-gap, 0.25rem)",
  );
  assert.equal(
    finalDeclaration(topBarRoot, ".workdir-badge.folder-pill:focus-within .workdir-remove", "margin-left"),
    "var(--folder-pill-gap, 0.25rem)",
  );

  assert.equal(finalDeclaration(topBarRoot, ".git-seg-dot", "display"), "block");
  assert.equal(finalDeclaration(topBarRoot, ".git-seg-dot", "align-self"), "center");
  assert.equal(finalDeclaration(topBarRoot, ".git-seg-dot", "width"), "0");
  assert.equal(finalDeclaration(topBarRoot, ".git-seg-dot", "height"), "8px");
  assert.equal(finalDeclaration(topBarRoot, ".git-seg-dot", "margin-left"), "0");
  assert.equal(finalDeclaration(topBarRoot, ".git-seg-dot", "overflow"), "hidden");
  assert.equal(
    finalDeclaration(topBarRoot, ".git-seg-dot", "background"),
    "linear-gradient(90deg, var(--git-added) 50%, var(--git-removed) 50%)",
  );
});

test("squeeze 2 and compact states leave exact 5px icon spacing and symmetric 28px segments", () => {
  for (const selector of [
    '.envChips[data-squeeze="2"] :global(.git-seg-label)',
    '.envChips[data-compact="true"] :global(.project-badge .badge-short)',
    '.envChips[data-compact="true"] :global(.workdir-badge .badge-short)',
    '.envChips[data-compact="true"] :global(.git-seg-label)',
    '.envChips[data-compact="true"] :global(.git-seg-badge)',
  ]) {
    assert.equal(finalDeclaration(envRowRoot, selector, "max-width"), "0", selector);
    assert.equal(finalDeclaration(envRowRoot, selector, "margin-left"), "0", selector);
  }

  assert.equal(finalDeclaration(envRowRoot, '.envChips[data-compact="true"] :global(.git-seg-dot)', "width"), "8px");
  assert.equal(finalDeclaration(envRowRoot, '.envChips[data-compact="true"] :global(.git-seg-dot)', "margin-left"), "5px");
  assert.equal(finalDeclaration(envRowRoot, '.envChips[data-compact="true"] :global(.git-seg-dot)', "opacity"), "1");

  const compactSeg = '.envChips[data-compact="true"] :global(.folder-pill-seg)';
  assert.equal(finalDeclaration(envRowRoot, compactSeg, "min-width"), "28px");
  assert.equal(finalDeclaration(envRowRoot, compactSeg, "padding-left"), "6px");
  assert.equal(finalDeclaration(envRowRoot, compactSeg, "padding-right"), "6px");
  assert.equal(finalDeclaration(envRowRoot, compactSeg, "justify-content"), "center");
});

test("folder-pill padding and dot spacing animate smoothly and respect reduced motion", () => {
  assert.match(
    finalDeclaration(envRowRoot, ".envChips :global(.folder-pill-seg)", "transition") ?? "",
    /padding 170ms ease/,
  );
  assert.equal(
    finalDeclaration(envRowRoot, ".envChips :global(.git-seg-dot)", "transition"),
    "width 170ms ease, margin 170ms ease, opacity 130ms ease",
  );
  assert.equal(reducedMotionDeclaration(envRowRoot, ".envChips :global(.folder-pill-seg)", "transition"), "none");
  assert.equal(reducedMotionDeclaration(envRowRoot, ".envChips :global(.git-seg-dot)", "transition"), "none");
});
