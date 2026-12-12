"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Loader2 } from "lucide-react";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useTranslation } from "@/lib/i18n";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";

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
  const [state, setState] = useState<{
    source: string;
    mode: ThinkingViewMode;
    translated: string;
    loading: boolean;
    error: string;
  }>(() => ({
    source,
    mode: "original",
    translated: "",
    loading: false,
    error: "",
  }));
  const latestSourceRef = useRef(source);

  useEffect(() => {
    latestSourceRef.current = source;
  }, [source]);

  const active = state.source === source
    ? state
    : { source, mode: "original" as ThinkingViewMode, translated: "", loading: false, error: "" };

  const selectMode = useCallback(async (next: ThinkingViewMode) => {
    if (next === "original") {
      setState((prev) => ({
        source,
        mode: "original",
        translated: prev.source === source ? prev.translated : "",
        loading: false,
        error: "",
      }));
      return;
    }
    const cached = getCachedTranslation(source, next);
    if (cached) {
      setState({
        source,
        mode: next,
        translated: cached,
        loading: false,
        error: "",
      });
      return;
    }
    setState((prev) => ({
      source,
      mode: prev.source === source ? prev.mode : "original",
      translated: prev.source === source ? prev.translated : "",
      loading: true,
      error: "",
    }));
    try {
      const res = await jsonFetch<TranslateResponse>("/api/chat/translate-thinking", {
        method: "POST",
        body: JSON.stringify({ text: source, target_lang: next }),
      });
      if (latestSourceRef.current !== source) return;
      const out = (res.translated || "").trim();
      if (!out) {
        setState((prev) => ({
          source,
          mode: prev.source === source ? prev.mode : "original",
          translated: prev.source === source ? prev.translated : "",
          loading: false,
          error: "Empty translation",
        }));
        return;
      }
      const target = res.target_lang || next;
      setCachedTranslation(source, target, out);
      setState({
        source,
        mode: target,
        translated: out,
        loading: false,
        error: "",
      });
    } catch (err) {
      if (latestSourceRef.current !== source) return;
      setState((prev) => ({
        source,
        mode: prev.source === source ? prev.mode : "original",
        translated: prev.source === source ? prev.translated : "",
        loading: false,
        error: err instanceof Error ? err.message : "Translation failed",
      }));
    }
  }, [source]);

  const displayText = active.mode !== "original" && active.translated ? active.translated : source;

  return {
    sourceLang,
    oppositeLang,
    mode: active.mode,
    loading: active.loading,
    error: active.error,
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

  const originalLabel = sourceLang === "zh" ? text("Original", "原文") : text("Original", "原文 (EN)");
  const oppositeLabel = oppositeLang === "zh" ? text("中文", "译为中文") : text("English", "English");

  return (
    <div
      className="mb-[4px] flex flex-wrap items-center justify-end gap-[6px] text-fs-xs text-text-muted"
      onClick={(e) => e.stopPropagation()}
    >
      {mode !== "original" && (
        <span className="mr-auto text-text-muted">
          {mode === "zh" ? text("Translated · 中文", "已译为中文") : text("Translated · English", "Translated · English")}
        </span>
      )}

      {error && (
        <span className="max-w-[260px] break-words text-[var(--accent-red)]">
          {error}
        </span>
      )}

      <div className="inline-flex items-center opacity-60 transition-opacity hover:opacity-100 focus-within:opacity-100">
        <ToggleGroup
          type="single"
          variant="default"
          spacing={1}
          size="xs"
          value={mode}
          disabled={loading}
          aria-label={text("Thinking language", "思考语言切换")}
          onValueChange={(value) => {
            if (value === "original" || value === oppositeLang) {
              void selectMode(value);
            }
          }}
        >
          <ToggleGroupItem value="original" disabled={loading}>
            {originalLabel}
          </ToggleGroupItem>
          <ToggleGroupItem value={oppositeLang} disabled={loading}>
            {loading && <Loader2 size={12} className="animate-spin" aria-hidden="true" />}
            <span>{oppositeLabel}</span>
          </ToggleGroupItem>
        </ToggleGroup>
      </div>
    </div>
  );
}
