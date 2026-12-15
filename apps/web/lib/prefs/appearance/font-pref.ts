/**
 * Global font preference (client side). The stacks + cookie key live in
 * the framework-neutral `font-stacks.ts` so the SSR root layout can read
 * the same data and paint the correct font on the FIRST frame.
 *
 * Persistence: the cookie is the single source of truth (the server
 * reads it during SSR); changes broadcast to in-page subscribers so
 * every mounted picker updates live. Base CSS binds `body { font-family:
 * var(--font-sans); }`, so overriding that variable on <html> cascades
 * through the whole UI.
 */
"use client";

import { useEffect, useState } from "react";
import {
  FONT_STACKS,
  FONT_COOKIE,
  TABULAR_NUMS_COOKIE,
  CHAT_WIDTH_COOKIE,
  DEFAULT_FONT,
  coerceFontKey,
  type FontKey,
} from "./font-stacks";

export type { FontKey };
export { fontStack } from "./font-stacks";

/** Display labels — shown using their OWN font in the picker so the
 *  user sees what they'll get. */
export const FONT_LABELS: Record<FontKey, string> = {
  "google-sans": "Google Sans",
  system: "System",
  inter: "Inter",
  serif: "Serif",
  mono: "JetBrains Mono",
};

const subscribers = new Set<(f: FontKey) => void>();

function storageGet(key: string): string | null {
  try {
    return typeof window !== "undefined" ? window.localStorage.getItem(key) : null;
  } catch {
    return null;
  }
}

function storageSet(key: string, value: string): void {
  try {
    if (typeof window !== "undefined") window.localStorage.setItem(key, value);
  } catch {
    // Preference still applies to the active document when localStorage is unavailable.
  }
}

function writePrefCookie(name: string, value: string): void {
  if (typeof document === "undefined") return;
  // 1 year, root path, Lax so it rides the top-level navigation that
  // SSR reads. Not HttpOnly — the client needs to read/write it too.
  document.cookie =
    `${name}=${value}; path=/; max-age=31536000; samesite=lax`;
}

function readRawCookie(name: string): string | null {
  if (typeof document === "undefined") return null;
  const m = document.cookie.match(
    new RegExp(`(?:^|;\\s*)${name}=([^;]+)`),
  );
  return m ? m[1] : null;
}

function readStored(): FontKey {
  if (typeof window === "undefined") return DEFAULT_FONT;
  const fromCookie = readRawCookie(FONT_COOKIE);
  if (fromCookie) return coerceFontKey(fromCookie);
  const fromStorage = storageGet(FONT_COOKIE);
  if (fromStorage) {
    const coerced = coerceFontKey(fromStorage);
    writePrefCookie(FONT_COOKIE, coerced);
    return coerced;
  }
  return DEFAULT_FONT;
}

function applyFont(font: FontKey): void {
  if (typeof document === "undefined") return;
  document.documentElement.style.setProperty("--font-sans", FONT_STACKS[font]);
  document.documentElement.setAttribute("data-font", font);
}

let current: FontKey = DEFAULT_FONT;

export function setFont(next: FontKey): void {
  if (!(next in FONT_STACKS)) return;
  current = next;
  if (typeof window !== "undefined") {
    writePrefCookie(FONT_COOKIE, next);
    storageSet(FONT_COOKIE, next);
    applyFont(next);
  }
  subscribers.forEach((s) => s(next));
}

export function useFontPref() {
  const [font, setFontState] = useState<FontKey>(current);
  useEffect(() => {
    const sync = () => {
      const stored = readStored();
      current = stored;
      applyFont(stored);
      setFontState(stored);
    };
    sync();
    const sub = (v: FontKey) => setFontState(v);
    subscribers.add(sub);
    const onStorage = (event: StorageEvent) => {
      if (event.key === FONT_COOKIE || event.key === null) {
        const next = coerceFontKey(storageGet(FONT_COOKIE));
        current = next;
        writePrefCookie(FONT_COOKIE, next);
        applyFont(next);
        subscribers.forEach((s) => s(next));
      }
    };
    window.addEventListener("storage", onStorage);
    return () => {
      subscribers.delete(sub);
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  return { font, setFont };
}

// ── Equal-width digits ───────────────────────────────────────────────

const tabularSubscribers = new Set<(on: boolean) => void>();

function readTabularNums(): boolean {
  if (typeof document === "undefined") return false;
  const fromCookie = readRawCookie(TABULAR_NUMS_COOKIE);
  if (fromCookie !== null) return fromCookie === "on";
  const fromStorage = storageGet(TABULAR_NUMS_COOKIE);
  if (fromStorage !== null) {
    const value = fromStorage === "on" ? "on" : "off";
    writePrefCookie(TABULAR_NUMS_COOKIE, value);
    return value === "on";
  }
  return false;
}

function applyTabularNums(on: boolean): void {
  if (typeof document === "undefined") return;
  if (on) document.documentElement.dataset.tabularNums = "on";
  else delete document.documentElement.dataset.tabularNums;
}

export function setTabularNums(on: boolean): void {
  const encoded = on ? "on" : "off";
  if (typeof document !== "undefined") {
    writePrefCookie(TABULAR_NUMS_COOKIE, encoded);
    storageSet(TABULAR_NUMS_COOKIE, encoded);
    applyTabularNums(on);
  }
  tabularSubscribers.forEach((s) => s(on));
}

/** Every digit the same width, so numbers in columns line up. */
export function useTabularNumsPref() {
  const [on, setOn] = useState(false);
  useEffect(() => {
    const stored = readTabularNums();
    applyTabularNums(stored);
    setOn(stored);
    tabularSubscribers.add(setOn);
    const onStorage = (event: StorageEvent) => {
      if (event.key === TABULAR_NUMS_COOKIE || event.key === null) {
        const next = storageGet(TABULAR_NUMS_COOKIE) === "on";
        writePrefCookie(TABULAR_NUMS_COOKIE, next ? "on" : "off");
        applyTabularNums(next);
        tabularSubscribers.forEach((s) => s(next));
      }
    };
    window.addEventListener("storage", onStorage);
    return () => {
      tabularSubscribers.delete(setOn);
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  return { tabularNums: on, setTabularNums };
}

// ── Chat width ───────────────────────────────────────────────────────

export type ChatWidth = "narrow" | "full";

const chatWidthSubscribers = new Set<(width: ChatWidth) => void>();

function readChatWidth(): ChatWidth {
  if (typeof document === "undefined") return "narrow";
  const fromCookie = readRawCookie(CHAT_WIDTH_COOKIE);
  if (fromCookie !== null) return fromCookie === "full" ? "full" : "narrow";
  const fromStorage = storageGet(CHAT_WIDTH_COOKIE);
  if (fromStorage !== null) {
    const width: ChatWidth = fromStorage === "full" ? "full" : "narrow";
    writePrefCookie(CHAT_WIDTH_COOKIE, width);
    return width;
  }
  return "narrow";
}

function applyChatWidth(width: ChatWidth): void {
  if (typeof document === "undefined") return;
  if (width === "full") document.documentElement.dataset.chatWidth = "full";
  else delete document.documentElement.dataset.chatWidth;
}

export function setChatWidth(width: ChatWidth): void {
  if (typeof document !== "undefined") {
    writePrefCookie(CHAT_WIDTH_COOKIE, width);
    storageSet(CHAT_WIDTH_COOKIE, width);
    applyChatWidth(width);
  }
  chatWidthSubscribers.forEach((s) => s(width));
}

/** How wide the conversation and its input box are: the narrow reading
 *  column, or the whole chat area. */
export function useChatWidthPref() {
  const [width, setWidth] = useState<ChatWidth>("narrow");
  useEffect(() => {
    const stored = readChatWidth();
    applyChatWidth(stored);
    setWidth(stored);
    chatWidthSubscribers.add(setWidth);
    const onStorage = (event: StorageEvent) => {
      if (event.key === CHAT_WIDTH_COOKIE || event.key === null) {
        const next: ChatWidth = storageGet(CHAT_WIDTH_COOKIE) === "full" ? "full" : "narrow";
        writePrefCookie(CHAT_WIDTH_COOKIE, next);
        applyChatWidth(next);
        chatWidthSubscribers.forEach((s) => s(next));
      }
    };
    window.addEventListener("storage", onStorage);
    return () => {
      chatWidthSubscribers.delete(setWidth);
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  return { chatWidth: width, setChatWidth };
}
