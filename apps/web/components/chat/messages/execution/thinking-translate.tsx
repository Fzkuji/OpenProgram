"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Languages, Loader2 } from "lucide-react";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useTranslation } from "@/lib/i18n";

export type ThinkingViewMode = "original" | "en" | "zh";

interface TranslateResponse {
  translated: string;
  target_lang: "en" | "zh";
  cached?: boolean;
}

const CJK_RE = /[\u4e00-\u9fff]/g;
const CLIENT_CACHE_MAX = 128;
const clientCache = new Map<string, string>();

function cacheKey(source: string, target: "en" | "zh"): string {
  return `${target}:${source}`;
}

function getCachedTranslation(source: string, target: "en" | "zh"): string | undefined {
  const key = cacheKey(source, target);
  const hit = clientCache.get(key);
  if (hit !== undefined) {
    clientCache.delete(key);
    clientCache.set(key, hit);
  }
  return hit;
}

function setCachedTranslation(source: string, target: "en" | "zh", translated: string): void {
  const key = cacheKey(source, target);
  if (clientCache.has(key)) clientCache.delete(key);
  clientCache.set(key, translated);
  while (clientCache.size > CLIENT_CACHE_MAX) {
    const oldest = clientCache.keys().next().value;
    if (oldest === undefined) break;
    clientCache.delete(oldest);
  }
}

export function isMainlyChinese(source: string): boolean {
  const nonWs = source.replace(/\s+/g, "");
  if (!nonWs.length) return false;
  const matches = nonWs.match(CJK_RE);
  return (matches ? matches.length : 0) / nonWs.length >= 0.15;
}

export function useThinkingTranslation(source: string, running?: boolean) {
  const sourceLang: "en" | "zh" = useMemo(
    () => (isMainlyChinese(source) ? "zh" : "en"),
    [source],
  );
  const oppositeLang: "en" | "zh" = sourceLang === "zh" ? "en" : "zh";
  const [mode, setMode] = useState<ThinkingViewMode>("original");
  const [translated, setTranslated] = useState<string>("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string>("");
  const latestSourceRef = useRef(source);
  latestSourceRef.current = source;

  useEffect(() => {
    setMode("original");
    setTranslated("");
    setError("");
    setLoading(false);
  }, [source]);

  const selectMode = useCallback(async (next: ThinkingViewMode) => {
    setError("");
    if (next === "original") {
      setMode("original");
      return;
    }
    const cached = getCachedTranslation(source, next);
    if (cached) {
      setTranslated(cached);
      setMode(next);
      return;
    }
    setLoading(true);
    try {
      const res = await jsonFetch<TranslateResponse>("/api/chat/translate-thinking", {
        method: "POST",
        body: JSON.stringify({ text: source, target_lang: next }),
      });
      if (latestSourceRef.current !== source) return;
      const out = (res.translated || "").trim();
      if (!out) {
        setError("Empty translation");
        return;
      }
      setCachedTranslation(source, res.target_lang || next, out);
      setTranslated(out);
      setMode(res.target_lang || next);
    } catch (err) {
      if (latestSourceRef.current !== source) return;
      setError(err instanceof Error ? err.message : "Translation failed");
    } finally {
      if (latestSourceRef.current === source) setLoading(false);
    }
  }, [source]);

  const displayText = mode !== "original" && translated ? translated : source;

  return {
    sourceLang,
    oppositeLang,
    mode,
    loading,
    error,
    displayText,
    disabled: Boolean(running || !source.trim()),
    selectMode,
  };
}

export function ThinkingTranslateBar({
  sourceLang,
  oppositeLang,
  mode,
  loading,
  error,
  disabled,
  selectMode,
}: ReturnType<typeof useThinkingTranslation>) {
  const { text } = useTranslation();
  if (disabled) return null;

  const originalLabel = sourceLang === "zh" ? text("原文 (中文)", "原文") : text("Original", "原文 (EN)");
  const oppositeLabel = oppositeLang === "zh" ? text("中文", "译为中文") : text("English", "EN");

  return (
    <div
      className="mb-[6px] flex flex-wrap items-center justify-between gap-[6px] border-b border-[var(--border)] pb-[5px] text-[length:var(--fs-xs)]"
      style={{ color: "var(--text-muted)" }}
      onClick={(e) => e.stopPropagation()}
    >
      <span className="inline-flex items-center gap-[4px]" style={{ color: "var(--timeline-thinking)" }}>
        <Languages size={12} aria-hidden="true" />
        <span>
          {mode === "original"
            ? text("Reasoning", "思考过程")
            : mode === "zh"
              ? text("Reasoning · 中文译文", "思考过程 · 中文译文")
              : text("Reasoning · English", "思考过程 · English")}
        </span>
      </span>

      <div className="inline-flex items-center gap-[6px]">
        {error && (
          <span
            className="max-w-[220px] truncate"
            style={{ color: "var(--accent-red)" }}
            title={error}
          >
            {error}
          </span>
        )}
        <div
          role="group"
          aria-label={text("Thinking language", "思考语言切换")}
          className="inline-flex items-center rounded-sm border border-[var(--border)] bg-[var(--bg-secondary)] p-[1px]"
        >
          <button
            type="button"
            disabled={loading}
            aria-pressed={mode === "original"}
            onClick={() => { void selectMode("original"); }}
            className="cursor-pointer rounded-sm px-[6px] py-[1px] transition-colors"
            style={{
              background: mode === "original" ? "color-mix(in srgb, var(--timeline-thinking) 16%, transparent)" : "transparent",
              color: mode === "original" ? "var(--timeline-thinking)" : "var(--text-muted)",
              fontWeight: mode === "original" ? 600 : 400,
            }}
          >
            {originalLabel}
          </button>
          <button
            type="button"
            disabled={loading}
            aria-pressed={mode === oppositeLang}
            onClick={() => { void selectMode(oppositeLang); }}
            className="inline-flex cursor-pointer items-center gap-[3px] rounded-sm px-[6px] py-[1px] transition-colors"
            style={{
              background: mode === oppositeLang ? "color-mix(in srgb, var(--timeline-thinking) 16%, transparent)" : "transparent",
              color: mode === oppositeLang ? "var(--timeline-thinking)" : "var(--text-muted)",
              fontWeight: mode === oppositeLang ? 600 : 400,
            }}
          >
            {loading && <Loader2 size={12} className="animate-spin" aria-hidden="true" />}
            <span>{oppositeLabel}</span>
          </button>
        </div>
      </div>
    </div>
  );
}
