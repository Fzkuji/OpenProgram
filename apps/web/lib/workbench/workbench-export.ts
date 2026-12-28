/**
 * Pure standalone SVG serializer (and browser PNG downloader) for JSON Canvas
 * documents. All text content, titles, URLs, and labels are XML-escaped so
 * exported files are always well-formed SVG and free of script injection.
 */

import {
  boundsOf, drawableNodes, edgeControlPoints, edgeMidpoint, facingSide,
  isFileNode, isFolderPath, isGroupNode, isLinkNode, isTextNode, nodeTitle,
  PRESET_COLORS, sidePoint,
  type CanvasDoc, type CanvasNode,
} from "./json-canvas.ts";

export interface SvgExportPalette {
  bg: string;
  cardBg: string;
  noteBg: string;
  noteDefaultTint: string;
  groupBg: string;
  groupStroke: string;
  border: string;
  textPrimary: string;
  textBright: string;
  textMuted: string;
  accent: string;
  edgeColor: string;
  colors: Record<string, string>;
  fontSans: string;
  fontMono: string;
}

export interface ExportSvgOptions {
  theme?: "dark" | "light";
  padding?: number;
  title?: string;
  palette?: Partial<SvgExportPalette>;
  nodeKindLabel?: (node: CanvasNode) => string | undefined;
}

const DEFAULT_DARK_PALETTE: SvgExportPalette = {
  bg: "Canvas",
  cardBg: "darkslategray",
  noteBg: "dimgray",
  noteDefaultTint: "goldenrod",
  groupBg: "transparent",
  groupStroke: "gray",
  border: "gray",
  textPrimary: "whitesmoke",
  textBright: "white",
  textMuted: "lightgray",
  accent: "coral",
  edgeColor: "lightgray",
  colors: {
    "1": "crimson",
    "2": "darkorange",
    "3": "gold",
    "4": "mediumseagreen",
    "5": "darkcyan",
    "6": "mediumpurple",
  },
  fontSans: "ui-sans-serif, system-ui, sans-serif",
  fontMono: "ui-monospace, monospace",
};

const DEFAULT_LIGHT_PALETTE: SvgExportPalette = {
  bg: "white",
  cardBg: "whitesmoke",
  noteBg: "lightyellow",
  noteDefaultTint: "goldenrod",
  groupBg: "transparent",
  groupStroke: "darkgray",
  border: "lightgray",
  textPrimary: "black",
  textBright: "black",
  textMuted: "dimgray",
  accent: "orangered",
  edgeColor: "dimgray",
  colors: {
    "1": "crimson",
    "2": "darkorange",
    "3": "goldenrod",
    "4": "seagreen",
    "5": "darkcyan",
    "6": "mediumpurple",
  },
  fontSans: "ui-sans-serif, system-ui, sans-serif",
  fontMono: "ui-monospace, monospace",
};

/** Escapes XML text and attribute characters and strips control chars invalid in XML 1.0. */
export function escapeXml(value: string): string {
  return String(value)
    .replace(/[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]/g, "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** Accepts preset color digits or syntactically safe CSS color expressions;
 *  rejects arbitrary strings so untrusted JSON cannot break SVG attributes. */
const SAFE_COLOR_RE = /^(?:#[0-9a-fA-F]{3,8}|(?:rgb|rgba|hsl|hsla|oklch|oklab|color-mix)\([a-zA-Z0-9.,%\s/+\-()]+\)|[a-zA-Z]{2,32})$/;

function resolveColor(raw: unknown, palette: SvgExportPalette, fallback?: string): string | undefined {
  if (typeof raw !== "string") return fallback;
  const trimmed = raw.trim();
  if (!trimmed) return fallback;
  if ((PRESET_COLORS as readonly string[]).includes(trimmed)) {
    return palette.colors[trimmed] ?? fallback;
  }
  return SAFE_COLOR_RE.test(trimmed) ? trimmed : fallback;
}

function wrapTextLines(source: string, maxChars: number, maxLines: number): string[] {
  const safeMax = Math.max(8, Math.floor(maxChars));
  const out: string[] = [];
  for (const rawLine of source.replace(/\r\n?/g, "\n").split("\n")) {
    if (out.length >= maxLines) break;
    if (!rawLine.trim()) {
      out.push("");
      continue;
    }
    let rest = rawLine;
    while (rest.length > 0 && out.length < maxLines) {
      if (rest.length <= safeMax) {
        out.push(rest);
        break;
      }
      let cut = rest.lastIndexOf(" ", safeMax);
      if (cut < safeMax * 0.4) cut = safeMax;
      out.push(rest.slice(0, cut));
      rest = rest.slice(cut).trimStart();
    }
  }
  if (out.length === maxLines && source.length > out.join("\n").length) {
    const last = out[maxLines - 1];
    out[maxLines - 1] = `${last.slice(0, Math.max(1, safeMax - 1))}…`;
  }
  return out;
}

function cardKind(node: CanvasNode, custom?: (node: CanvasNode) => string | undefined): string {
  const label = custom?.(node);
  if (label) return label;
  if (isFileNode(node)) {
    if (isFolderPath(node.file)) return "FOLDER";
    const m = /\.([^./]+)$/.exec(node.file);
    return m ? m[1].toUpperCase() : "FILE";
  }
  if (isLinkNode(node)) return "LINK";
  return node.type.toUpperCase();
}

/** Reads live computed theme tokens from the DOM for the requested theme
 *  without hardcoding hex values in application source. */
export function readExportPalette(theme: "dark" | "light"): SvgExportPalette {
  const base = theme === "light" ? DEFAULT_LIGHT_PALETTE : DEFAULT_DARK_PALETTE;
  if (typeof document === "undefined" || typeof getComputedStyle !== "function") return base;
  const probe = document.createElement("div");
  probe.setAttribute("data-theme", theme);
  probe.style.position = "fixed";
  probe.style.left = "-9999px";
  probe.style.top = "-9999px";
  probe.style.pointerEvents = "none";
  probe.style.visibility = "hidden";
  document.body.appendChild(probe);
  try {
    const cs = getComputedStyle(probe);
    const pick = (name: string, fallback: string) => cs.getPropertyValue(name).trim() || fallback;
    return {
      bg: pick("--bg-secondary", base.bg),
      cardBg: pick("--bg-primary", base.cardBg),
      noteBg: pick("--bg-primary", base.noteBg),
      noteDefaultTint: pick("--accent-yellow", base.noteDefaultTint),
      groupBg: pick("--bg-tertiary", base.groupBg),
      groupStroke: pick("--text-muted", base.groupStroke),
      border: pick("--border-light", base.border),
      textPrimary: pick("--text-primary", base.textPrimary),
      textBright: pick("--text-bright", base.textBright),
      textMuted: pick("--text-muted", base.textMuted),
      accent: pick("--accent-orange", base.accent),
      edgeColor: pick("--text-muted", base.edgeColor),
      colors: {
        "1": pick("--accent-red", base.colors["1"]),
        "2": pick("--accent-orange", base.colors["2"]),
        "3": pick("--accent-yellow", base.colors["3"]),
        "4": pick("--accent-green", base.colors["4"]),
        "5": pick("--accent-cyan", base.colors["5"]),
        "6": pick("--accent-purple", base.colors["6"]),
      },
      fontSans: pick("--font-sans", base.fontSans),
      fontMono: pick("--font-mono", base.fontMono),
    };
  } finally {
    probe.remove();
  }
}

function svgAttr(name: string, value: string | number): string {
  return `${name}="${escapeXml(String(value))}"`;
}

function textFontAttrs(family: string, size: number, weight?: number): string {
  const attrs = [svgAttr("font-family", family), svgAttr("font-size", size)];
  if (weight !== undefined) attrs.push(svgAttr("font-weight", weight));
  return attrs.join(" ");
}

/** Serializes a JSON Canvas document into a standalone, XML-safe SVG string. */
export function exportCanvasSvg(doc: CanvasDoc, options: ExportSvgOptions = {}): string {
  const theme = options.theme ?? "dark";
  const basePalette = theme === "light" ? DEFAULT_LIGHT_PALETTE : DEFAULT_DARK_PALETTE;
  const palette: SvgExportPalette = {
    ...basePalette,
    ...options.palette,
    colors: { ...basePalette.colors, ...(options.palette?.colors ?? {}) },
  };
  const padding = Number.isFinite(options.padding) ? Math.max(0, options.padding!) : 48;
  const nodes = drawableNodes(doc);
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const rawBounds = boundsOf(nodes) ?? { x: 0, y: 0, width: 640, height: 360 };
  const vx = Math.floor(rawBounds.x - padding);
  const vy = Math.floor(rawBounds.y - padding);
  const vw = Math.ceil(rawBounds.width + padding * 2);
  const vh = Math.ceil(rawBounds.height + padding * 2);

  const fontSizeBase = 14;
  const fontSizeSmall = 12;
  const fontSizeXs = 10;

  const parts: string[] = [];
  parts.push(
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${vx} ${vy} ${vw} ${vh}" width="${vw}" height="${vh}">`,
  );
  if (options.title) {
    parts.push(`<title>${escapeXml(options.title)}</title>`);
  }
  parts.push(
    "<defs>",
    `<marker id="wb-export-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">`,
    `<path d="M 0 0 L 10 5 L 0 10 z" fill="${escapeXml(palette.edgeColor)}" />`,
    "</marker>",
  );
  for (const c of PRESET_COLORS) {
    const col = palette.colors[c];
    if (!col) continue;
    parts.push(
      `<marker id="wb-export-arrow-${c}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">`,
      `<path d="M 0 0 L 10 5 L 0 10 z" fill="${escapeXml(col)}" />`,
      "</marker>",
    );
  }
  for (const node of nodes) {
    if (!isGroupNode(node)) {
      const clipId = `clip-${escapeXml(node.id)}`;
      parts.push(`<clipPath id="${clipId}"><rect x="${node.x}" y="${node.y}" width="${node.width}" height="${node.height}" rx="10" ry="10" /></clipPath>`);
    }
  }
  parts.push("</defs>");
  parts.push(`<rect x="${vx}" y="${vy}" width="${vw}" height="${vh}" fill="${escapeXml(palette.bg)}" />`);

  // 1. Groups first (underneath edges and cards).
  for (const node of nodes) {
    if (!isGroupNode(node)) continue;
    const stroke = resolveColor(node.color, palette, palette.groupStroke) ?? palette.groupStroke;
    const label = nodeTitle(node);
    parts.push(
      `<g data-node-id="${escapeXml(node.id)}">`,
      `<rect x="${node.x}" y="${node.y}" width="${node.width}" height="${node.height}" rx="12" ry="12" fill="${escapeXml(stroke)}" fill-opacity="0.06" stroke="${escapeXml(stroke)}" stroke-width="1.5" stroke-dasharray="6 4" />`,
    );
    if (label) {
      parts.push(
        `<text x="${node.x + 10}" y="${node.y - 8}" fill="${escapeXml(palette.textMuted)}" ${textFontAttrs(palette.fontSans, fontSizeBase, 600)}>${escapeXml(label)}</text>`,
      );
    }
    parts.push("</g>");
  }

  // 2. Edges.
  for (const edge of doc.edges) {
    const from = byId.get(edge.fromNode);
    const to = byId.get(edge.toNode);
    if (!from || !to) continue;
    const fromSide = edge.fromSide ?? facingSide(from, { x: to.x + to.width / 2, y: to.y + to.height / 2 });
    const toSide = edge.toSide ?? facingSide(to, { x: from.x + from.width / 2, y: from.y + from.height / 2 });
    const a = sidePoint(from, fromSide);
    const b = sidePoint(to, toSide);
    const { c1, c2 } = edgeControlPoints(a, fromSide, b, toSide);
    const stroke = resolveColor(edge.color, palette, palette.edgeColor) ?? palette.edgeColor;
    const presetMatch = typeof edge.color === "string" && (PRESET_COLORS as readonly string[]).includes(edge.color.trim())
      ? edge.color.trim()
      : null;
    const markerUrl = presetMatch ? `url(#wb-export-arrow-${presetMatch})` : "url(#wb-export-arrow)";
    const markerEnd = edge.toEnd === "none" ? "" : ` marker-end="${markerUrl}"`;
    const markerStart = edge.fromEnd === "arrow" ? ` marker-start="${markerUrl}"` : "";
    const d = `M ${a.x} ${a.y} C ${c1.x} ${c1.y}, ${c2.x} ${c2.y}, ${b.x} ${b.y}`;
    parts.push(
      `<g data-edge-id="${escapeXml(edge.id)}">`,
      `<path d="${d}" fill="none" stroke="${escapeXml(stroke)}" stroke-width="2"${markerStart}${markerEnd} />`,
    );
    if (typeof edge.label === "string" && edge.label) {
      const mid = edgeMidpoint(a, fromSide, b, toSide);
      parts.push(
        `<text x="${mid.x}" y="${mid.y + 4}" text-anchor="middle" fill="${escapeXml(palette.textPrimary)}" ${textFontAttrs(palette.fontSans, fontSizeSmall)} paint-order="stroke" stroke="${escapeXml(palette.bg)}" stroke-width="4">${escapeXml(edge.label)}</text>`,
      );
    }
    parts.push("</g>");
  }

  // 3. Notes and cards.
  for (const node of nodes) {
    if (isGroupNode(node)) continue;
    const stroke = resolveColor(node.color, palette, palette.border) ?? palette.border;
    const clipId = `clip-${escapeXml(node.id)}`;
    parts.push(`<g data-node-id="${escapeXml(node.id)}">`);

    if (isTextNode(node)) {
      const tint = resolveColor(node.color, palette, palette.noteDefaultTint) ?? palette.noteDefaultTint;
      parts.push(
        `<rect x="${node.x}" y="${node.y}" width="${node.width}" height="${node.height}" rx="8" ry="8" fill="${escapeXml(palette.noteBg)}" stroke="${escapeXml(node.color ? stroke : palette.border)}" stroke-width="${node.color ? 2 : 1}" />`,
        `<rect x="${node.x}" y="${node.y}" width="${node.width}" height="${node.height}" rx="8" ry="8" fill="${escapeXml(tint)}" fill-opacity="0.14" />`,
      );
      const maxChars = Math.max(12, Math.floor((node.width - 28) / 8));
      const maxLines = Math.max(1, Math.floor((node.height - 24) / 21));
      const lines = wrapTextLines(String(node.text ?? ""), maxChars, maxLines);
      parts.push(`<g clip-path="url(#${clipId})">`);
      lines.forEach((line, index) => {
        if (!line) return;
        parts.push(
          `<text x="${node.x + 14}" y="${node.y + 26 + index * 21}" fill="${escapeXml(palette.textPrimary)}" ${textFontAttrs(palette.fontSans, fontSizeBase)}>${escapeXml(line)}</text>`,
        );
      });
      parts.push("</g>");
    } else {
      const title = nodeTitle(node);
      const kind = cardKind(node, options.nodeKindLabel);
      parts.push(
        `<rect x="${node.x}" y="${node.y}" width="${node.width}" height="${node.height}" rx="10" ry="10" fill="${escapeXml(palette.cardBg)}" stroke="${escapeXml(node.color ? stroke : palette.border)}" stroke-width="${node.color ? 2 : 1}" />`,
        `<g clip-path="url(#${clipId})">`,
        `<text x="${node.x + 14}" y="${node.y + 24}" fill="${escapeXml(palette.textMuted)}" ${textFontAttrs(palette.fontMono, fontSizeXs, 600)}>${escapeXml(kind)}</text>`,
        `<text x="${node.x + 14}" y="${node.y + 46}" fill="${escapeXml(palette.textBright)}" ${textFontAttrs(palette.fontSans, fontSizeBase, 600)}>${escapeXml(title)}</text>`,
      );
      const detail = isFileNode(node)
        ? node.file
        : isLinkNode(node)
          ? node.url
          : typeof node.cwd === "string"
            ? node.cwd
            : "";
      if (detail && detail !== title) {
        const lines = wrapTextLines(detail, Math.max(14, Math.floor((node.width - 28) / 7)), Math.max(1, Math.floor((node.height - 64) / 18)));
        lines.forEach((line, index) => {
          parts.push(
            `<text x="${node.x + 14}" y="${node.y + 68 + index * 18}" fill="${escapeXml(palette.textMuted)}" ${textFontAttrs(palette.fontMono, fontSizeSmall)}>${escapeXml(line)}</text>`,
          );
        });
      }
      parts.push("</g>");
    }

    parts.push("</g>");
  }

  if (nodes.length === 0) {
    parts.push(
      `<text x="${vx + vw / 2}" y="${vy + vh / 2}" text-anchor="middle" fill="${escapeXml(palette.textMuted)}" ${textFontAttrs(palette.fontSans, fontSizeBase)}>Empty workbench</text>`,
    );
  }

  parts.push("</svg>");
  return parts.join("\n");
}

function triggerDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function downloadCanvasSvg(doc: CanvasDoc, theme: "dark" | "light", filename = "workbench.svg", nodeKindLabel?: (node: CanvasNode) => string | undefined): void {
  const palette = readExportPalette(theme);
  const svg = exportCanvasSvg(doc, { theme, palette, title: filename.replace(/\.svg$/i, ""), nodeKindLabel });
  triggerDownload(new Blob([svg], { type: "image/svg+xml;charset=utf-8" }), filename);
}

export async function downloadCanvasPng(doc: CanvasDoc, theme: "dark" | "light", filename = "workbench.png", nodeKindLabel?: (node: CanvasNode) => string | undefined): Promise<void> {
  const palette = readExportPalette(theme);
  const svg = exportCanvasSvg(doc, { theme, palette, title: filename.replace(/\.png$/i, ""), nodeKindLabel });
  const widthMatch = /width="(\d+)"/.exec(svg);
  const heightMatch = /height="(\d+)"/.exec(svg);
  const rawW = Math.max(1, Number(widthMatch?.[1] ?? 640));
  const rawH = Math.max(1, Number(heightMatch?.[1] ?? 360));
  const maxDim = 4096;
  const scale = Math.min(2, maxDim / Math.max(rawW, rawH));
  const outW = Math.max(1, Math.round(rawW * scale));
  const outH = Math.max(1, Math.round(rawH * scale));

  const svgBlob = new Blob([svg], { type: "image/svg+xml;charset=utf-8" });
  const svgUrl = URL.createObjectURL(svgBlob);
  try {
    const img = new Image();
    await new Promise<void>((resolve, reject) => {
      img.onload = () => resolve();
      img.onerror = () => reject(new Error("Failed to render SVG to image."));
      img.src = svgUrl;
    });
    const canvas = document.createElement("canvas");
    canvas.width = outW;
    canvas.height = outH;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Canvas 2D context unavailable.");
    ctx.drawImage(img, 0, 0, outW, outH);
    const pngBlob = await new Promise<Blob>((resolve, reject) => {
      canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("Failed to encode PNG."))), "image/png");
    });
    triggerDownload(pngBlob, filename);
  } finally {
    URL.revokeObjectURL(svgUrl);
  }
}
