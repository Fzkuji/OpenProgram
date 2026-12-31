import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": 'export const useTranslation = () => ({ text: (en) => en });',
    "@/lib/files/files-shared": 'export const absRawFileUrl = (p, sid) => `/raw?path=${encodeURIComponent(p)}&s=${sid ?? ""}`;',
    "@/components/files/file-type-icon":
      'import { createElement } from "react"; export const FileTypeIcon = ({ name, size }) => createElement("span", { className: "stub-file-icon", "data-name": name, "data-size": String(size) });',
    "@/components/ui/tooltip":
      'export const HoverTip = ({ children }) => children; export const TipBody = () => null;',
    "./attachment-preview":
      'import { createElement } from "react"; export const AttachmentPreview = ({ filename, onClose }) => createElement("div", { className: "stub-preview", "data-file": filename, onClick: onClose });',
    "./audio-attachment-card": 'export const AudioAttachmentList = () => null;',
    "../list/transcript-view-scope": 'export const useRowSessionId = () => "S1";',
  },
});

installDom();
const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { AttachmentChips } = await import(
  "../../../../components/chat/messages/attachments/user-attachments.tsx"
);

async function renderChips(props) {
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  await act(() => root.render(createElement(AttachmentChips, props)));
  return {
    host,
    async close() {
      await act(() => root.unmount());
      host.remove();
    },
  };
}

function img(name, path = `/tmp/${name}`) {
  return { filename: name, meta: "png · 80 KB", kind: "binary", path };
}

test("compact variant keeps slim pill layout with FileTypeIcon and folder icon", async () => {
  const view = await renderChips({
    items: [
      { filename: "report.pdf", meta: "pdf · 1531 KB", kind: "binary", path: "/tmp/report.pdf" },
      { filename: "assets", meta: "folder · 12 items", kind: "binary", path: "/tmp/assets" },
    ],
  });
  try {
    assert.ok(view.host.querySelector(".user-attachments"));
    assert.equal(view.host.querySelectorAll(".user-attach-chip").length, 2);
    assert.ok(view.host.querySelector('.stub-file-icon[data-name="report.pdf"][data-size="14"]'));
    assert.ok(view.host.querySelector(".user-attach-folder-icon"));
  } finally {
    await view.close();
  }
});

test("detached single image hides visible filename and opens preview on click", async () => {
  const view = await renderChips({
    variant: "detached",
    items: [img("image-1.png")],
  });
  try {
    const btn = view.host.querySelector("button.user-attach-photo-single");
    assert.ok(btn);
    assert.equal(btn.textContent, "", "no filename or size prose drawn over single photo");
    assert.ok(btn.querySelector("img.user-attach-photo-img"));
    await act(() => {
      btn.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    const preview = view.host.querySelector(".stub-preview");
    assert.equal(preview?.getAttribute("data-file"), "image-1.png");
  } finally {
    await view.close();
  }
});

test("detached multi-image uses 2, 3 (hero + 2), and 5 (+1 expandable) grids", async () => {
  const v2 = await renderChips({ variant: "detached", items: [img("a.png"), img("b.png")] });
  try {
    assert.ok(v2.host.querySelector(".user-attach-photo-grid.is-count-2"));
    assert.equal(v2.host.querySelectorAll(".user-attach-photo-tile").length, 2);
  } finally {
    await v2.close();
  }

  const v3 = await renderChips({ variant: "detached", items: [img("a.png"), img("b.png"), img("c.png")] });
  try {
    assert.ok(v3.host.querySelector(".user-attach-photo-grid.is-count-3"));
    assert.ok(v3.host.querySelector(".user-attach-photo-tile.is-hero"));
    assert.equal(v3.host.querySelectorAll(".user-attach-photo-tile").length, 3);
  } finally {
    await v3.close();
  }

  const v5 = await renderChips({
    variant: "detached",
    items: [img("1.png"), img("2.png"), img("3.png"), img("4.png"), img("5.png")],
  });
  try {
    assert.ok(v5.host.querySelector(".user-attach-photo-grid.is-count-4"));
    const tilesBefore = v5.host.querySelectorAll(".user-attach-photo-tile");
    assert.equal(tilesBefore.length, 4);
    assert.equal(v5.host.querySelector(".user-attach-more")?.textContent, "+1");
    await act(() => {
      tilesBefore[3].dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    assert.equal(v5.host.querySelectorAll(".user-attach-photo-tile").length, 5);
    assert.equal(v5.host.querySelector(".user-attach-more"), null);
  } finally {
    await v5.close();
  }
});

test("detached file cards format sizes concisely and show typed icons", async () => {
  const view = await renderChips({
    variant: "detached",
    items: [
      { filename: "Q4-Report.pdf", meta: "pdf · 1531 KB", kind: "binary", path: "/tmp/Q4-Report.pdf" },
    ],
  });
  try {
    const card = view.host.querySelector("button.user-attach-file-card");
    assert.ok(card);
    assert.equal(card.querySelector(".user-attach-file-name")?.textContent, "Q4-Report.pdf");
    assert.equal(card.querySelector(".user-attach-file-meta")?.textContent, "PDF · 1.5 MB");
    assert.ok(card.querySelector('.stub-file-icon[data-name="Q4-Report.pdf"][data-size="20"]'));
  } finally {
    await view.close();
  }
});
