/**
 * A conversation as a file: Markdown, one HTML page, or a PDF
 * (`/api/sessions/{id}/export`). The Worker prints the PDF with an installed
 * browser; where there is none, or it makes no PDF, the page goes to this
 * window's own print dialog, which saves a PDF too.
 */
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";

export type ExportFormat = "md" | "html" | "pdf";

const address = (id: string, query: string) => `/api/sessions/${encodeURIComponent(id)}/export?${query}`;

function save(href: string, name: string): void {
  const link = document.createElement("a");
  link.href = href;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
}

/** Print a page from a frame nobody sees; the frame goes once the dialog has been answered. */
export function printPage(page: string): Promise<void> {
  return new Promise((resolve, reject) => {
    const frame = document.createElement("iframe");
    frame.setAttribute("aria-hidden", "true");
    // Without scripts of its own; this window calls its print().
    frame.setAttribute("sandbox", "allow-same-origin allow-modals");
    frame.style.cssText = "position:fixed;right:0;bottom:0;width:0;height:0;border:0";
    frame.addEventListener("load", () => {
      const view = frame.contentWindow;
      if (!view) { frame.remove(); reject(new Error("no window")); return; }
      view.addEventListener("afterprint", () => window.setTimeout(() => frame.remove(), 0), { once: true });
      try {
        view.focus();
        view.print();
        resolve();
      } catch (error) {
        frame.remove();
        reject(error instanceof Error ? error : new Error(String(error)));
      }
    }, { once: true });
    frame.srcdoc = page;
    document.body.appendChild(frame);
  });
}

/** What the Worker calls the file: the title of the conversation. */
function nameOf(answer: Response): string {
  const named = /filename\*=UTF-8''([^;]+)/i.exec(answer.headers.get("content-disposition") ?? "")?.[1];
  try {
    return named ? decodeURIComponent(named) : "";
  } catch {
    return "";
  }
}

async function exportPdf(id: string, language: string): Promise<void> {
  showToast(translateText("Making the PDF…", "正在生成 PDF…"));
  const answer = await fetch(address(id, `format=pdf&language=${language}`));
  if (answer.ok) {
    const url = URL.createObjectURL(await answer.blob());
    save(url, nameOf(answer) || `${id}.pdf`);
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
    return;
  }
  const said = await answer.json().catch(() => ({})) as { error?: unknown; detail?: unknown; code?: string };
  if (said.code !== "no_browser" && said.code !== "pdf_failed") throw new Error(errorDetailText(said.error || said.detail, `HTTP ${answer.status}`));
  const page = await fetch(address(id, `format=html&opened=1&language=${language}`));
  if (!page.ok) throw new Error(`HTTP ${page.status}`);
  await printPage(await page.text());
}

export function exportConversation(id: string, format: ExportFormat): void {
  const language = translateText("en", "zh");
  if (format !== "pdf") {
    // The route answers with Content-Disposition: attachment, and the request carries this window's session.
    save(address(id, `format=${format}&language=${language}`), `${id}.${format}`);
    return;
  }
  exportPdf(id, language).catch((error: unknown) => {
    const reason = error instanceof Error ? error.message : String(error);
    showToast(translateText(`The PDF was not made: ${reason}`, `未能生成 PDF：${reason}`), { tone: "error" });
  });
}
