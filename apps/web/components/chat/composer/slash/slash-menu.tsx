"use client";

/**
 * Slash command popover, the same popover as the ``@`` menu
 * (attach/mention/file-menu.tsx): glass panel, one 24px row per command
 * with its icon, arguments and description in muted text, opened upward from
 * the field at the "/".
 *
 * Pure presentation — every piece of menu state comes from the caller's
 * ``useSlashMenu`` hook. A zero-size marker sits in the composer
 * (``.slashClip``) so the menu can find its own input; the menu itself
 * is portalled to the page so no ancestor clips it.
 */
import { useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { SlashCommand } from "./slash-commands";
import styles from "../composer.module.css";
import { useTranslation } from "@/lib/i18n";
import { SolarIcon, type SolarIconName } from "@/components/solar-icons";
import { MENU_PANEL, itemCls } from "@/components/ui/menu/menu-styles";
import { cn } from "@/lib/utils";

/* Each built-in command has its own glyph; any other command takes its
   source's default, so a skill reads as a skill at a glance. */
const COMMAND_ICONS: Record<string, SolarIconName> = {
  "/compact": "layers",
  "/context": "widget-2",
  "/clear": "pen-new-square",
  "/new": "add-square",
  "/private": "ghost",
  "/branch": "git-branch",
  "/skill": "stars",
  "/memory": "book-2",
  "/task": "users-group-rounded",
  "/btw": "question-circle",
  "/compare": "transfer-horizontal",
  "/voice": "microphone-2",
  "/merge": "git-pull-request",
  "/help": "question-circle",
  "/sandbox": "shield-check",
  "/rewind": "history",
  "/doctor": "sledgehammer",
  "/goal": "target",
  "/persistent": "target",
  "/commit-message": "git-graph",
  "/routine": "restart",
  "/research": "book-2",
  "/deep-research": "book-2",
};
const SOURCE_ICONS: Record<string, SolarIconName> = {
  skill: "stars",
  plugin: "plug-circle",
  user: "code-square",
  project: "code-square",
};

function commandIcon(c: SlashCommand): SolarIconName {
  return COMMAND_ICONS[c.name] ?? SOURCE_ICONS[c.source ?? ""] ?? "code-square";
}

interface SlashMenuProps {
  visible: boolean;
  closing: boolean;
  matches: SlashCommand[];
  /** More commands are still being read. */
  loading?: boolean;
  activeIndex: number;
  onPick: (cmd: SlashCommand) => void;
}

type CaretField = HTMLElement & { coordsAt?: (pos: number) => { left: number; top: number } | null };

export function SlashMenu({
  visible,
  closing,
  matches,
  loading = false,
  activeIndex,
  onPick,
}: SlashMenuProps) {
  const { text } = useTranslation(); // drawn again when the language changes
  const markerRef = useRef<HTMLSpanElement | null>(null);
  const [pos, setPos] = useState<{ left: number; bottom: number } | null>(null);
  const shown = visible && !closing;

  // Same anchor as the @ menu: 6px above the field, left edge at the "/".
  useLayoutEffect(() => {
    if (!shown) return;
    const place = () => {
      const stack = markerRef.current?.parentElement?.parentElement;
      const field = stack?.querySelector<HTMLElement>("[data-composer-input]");
      if (!field) return;
      const rect = field.getBoundingClientRect();
      const slash = (field as CaretField).coordsAt?.(0);
      setPos({
        left: Math.max(8, Math.min(slash?.left ?? rect.left + 8, window.innerWidth - 268)),
        bottom: Math.max(8, window.innerHeight - rect.top + 6),
      });
    };
    place();
    window.addEventListener("resize", place);
    return () => window.removeEventListener("resize", place);
  }, [shown, matches.length]);

  const menu = shown && pos && typeof document !== "undefined"
    ? createPortal(
      <div
        role="listbox"
        className={cn(MENU_PANEL, styles.slashMenu)}
        style={{ left: pos.left, bottom: pos.bottom }}
        onMouseDown={(e) => e.preventDefault()}
      >
        {matches.map((c, i) => (
          <div
            // A project's skill that is not trusted can have the name of another.
            key={`${i}:${c.name}`}
            role="option"
            aria-selected={i === activeIndex}
            ref={
              // Keep the keyboard pick in view; hover is CSS only, so this
              // fires on arrow keys and never jiggles under the pointer.
              i === activeIndex
                ? (el) => el?.scrollIntoView({ block: "nearest" })
                : undefined
            }
            className={cn(itemCls(i === activeIndex), styles.slashMenuItem, i === activeIndex && styles.slashMenuItemActive)}
            onMouseDown={(e) => {
              e.preventDefault();
              onPick(c);
            }}
          >
            <span aria-hidden className={styles.slashMenuIcon}>
              <SolarIcon name={commandIcon(c)} size={16} fit="fill" />
            </span>
            <span className="shrink-0">{c.name}</span>
            {c.args ? <span className={styles.slashMenuArgs}>{c.args}</span> : null}
            <span className={styles.slashMenuDesc}>{c.description}</span>
          </div>
        ))}
        {loading ? (
          <div role="status" className={cn(itemCls(false), styles.slashMenuItem, "pointer-events-none")}>
            <span className={styles.slashMenuDesc}>{text("Loading skills and commands…", "正在读取技能和命令…")}</span>
          </div>
        ) : null}
      </div>,
      document.body,
    )
    : null;

  return (
    <>
      <span ref={markerRef} hidden />
      {menu}
    </>
  );
}
