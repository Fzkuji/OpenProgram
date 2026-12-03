/** Rasterize an SVG document onto an offscreen 2x canvas and trigger a PNG download. */

function parseSvgDimensions(svgText: string): { width: number; height: number } {
  const rootMatch = /<svg\b([^>]*)>/i.exec(svgText);
  const attrs = rootMatch?.[1] ?? "";
  const wAttr = /\bwidth\s*=\s*["']([^"']+)["']/i.exec(attrs)?.[1];
  const hAttr = /\bheight\s*=\s*["']([^"']+)["']/i.exec(attrs)?.[1];
  const vbAttr = /\bviewBox\s*=\s*["']([^"']+)["']/i.exec(attrs)?.[1];
  const parseLen = (v: string | undefined): number | null => {
    if (!v) return null;
    const m = /^\s*([+-]?(?:\d+\.?\d*|\.\d+))\s*(?:px)?\s*$/i.exec(v);
    if (!m) return null;
    const n = Number(m[1]);
    return Number.isFinite(n) && n > 0 ? n : null;
  };
  let vbW: number | null = null;
  let vbH: number | null = null;
  if (vbAttr) {
    const parts = vbAttr.trim().split(/[\s,]+/).map(Number);
    if (parts.length === 4 && Number.isFinite(parts[2]) && parts[2] > 0 && Number.isFinite(parts[3]) && parts[3] > 0) {
      vbW = parts[2];
      vbH = parts[3];
    }
  }
  return {
    width: Math.max(16, Math.min(4096, Math.round(parseLen(wAttr) ?? vbW ?? 800))),
    height: Math.max(16, Math.min(4096, Math.round(parseLen(hAttr) ?? vbH ?? 600))),
  };
}

/** Export `svgSource` to `<basename>.png` via browser `<canvas>` rasterization. */
export async function exportSvgToPng(svgSource: string, fileName: string): Promise<void> {
  const normalized = /\bxmlns\s*=/i.test(svgSource)
    ? svgSource
    : svgSource.replace(/<svg\b/i, '<svg xmlns="http://www.w3.org/2000/svg"');
  const dims = parseSvgDimensions(normalized);
  const scale = 2;
  const svgBlob = new Blob([normalized], { type: "image/svg+xml;charset=utf-8" });
  const svgUrl = URL.createObjectURL(svgBlob);
  try {
    const img = new Image();
    await new Promise<void>((resolve, reject) => {
      img.onload = () => resolve();
      img.onerror = () => reject(new Error("Failed to rasterize SVG"));
      img.src = svgUrl;
    });
    const w = Math.max(16, Math.round((img.naturalWidth || dims.width) * scale));
    const h = Math.max(16, Math.round((img.naturalHeight || dims.height) * scale));
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Canvas context unavailable");
    ctx.drawImage(img, 0, 0, w, h);
    const pngBlob = await new Promise<Blob>((resolve, reject) => {
      canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("PNG export failed"))), "image/png");
    });
    const pngUrl = URL.createObjectURL(pngBlob);
    const a = document.createElement("a");
    const base = (fileName.split(/[\\/]/).pop() ?? "diagram").replace(/\.(svg|mmd|mermaid)$/i, "");
    a.href = pngUrl;
    a.download = `${base}.png`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(pngUrl), 0);
  } finally {
    URL.revokeObjectURL(svgUrl);
  }
}
