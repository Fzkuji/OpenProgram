"use client";

/**
 * One Bot character: a coloured shape with two eyes.
 *
 * At rest it is a still picture. With `live` it blinks, sways and looks
 * around on its own: ./wander gives each character its own glances, which
 * turn its eyes and body. `mood` shows what the Bot is doing. It does not
 * follow the pointer: `followPointer` stays off, which also keeps the
 * renderer from measuring the character every frame.
 * When the system asks for reduced motion a live character is the still
 * picture too. The renderer pauses off screen; every character on the page
 * shares one frame loop, ours (./frame-clock.ts).
 *
 * The drawing box is scaled and placed so the body fills its slot about
 * as much as an icon fills the same slot (botFit in ./catalog), and the
 * slot pops on its control's hover like every icon (@/components/ui/hover-pop).
 *
 * The renderer's first drawing of a shape is costly, so shapes are
 * prepared one per task (./warm). Until its shape is ready, and on the
 * server, a character is its flat glyph in its own colours.
 */
import { createElement, useEffect, useMemo, useRef, useSyncExternalStore, type CSSProperties } from "react";
import { motion, useAnimation } from "framer-motion";
import type { MountedAvatar } from "open-bot-avatar/dom";

import { usePrefersReducedMotion } from "../../../lib/reduced-motion";
import { HOVER_POP, HOVER_POP_FILL, HOVER_SPRING, followHostHover } from "../../ui/hover-pop";

import { BOT_COLORS, BOT_EYE_COLOR, DEFAULT_BOT_COLOR, botFit, botMarkFit, isBotColor } from "./catalog";
import { botGlyph } from "./glyph";
import { loadBotRuntime, loadedBotRuntime } from "./runtime";
import { shapeReady, startWarming, wantShape, warmShapes, watchShapes } from "./warm";
import { startWander } from "./wander";

export type BotMood = "idle" | "thinking" | "happy";

export interface BotAvatarProps {
  shape: string;
  color: string;
  size: number;
  /** Animate. Off, the character is one still picture. */
  live?: boolean;
  mood?: BotMood;
  /** Accessible name; leave empty where the name is written beside it. */
  label?: string;
  className?: string;
  /** How the body fills its slot: "avatar" (botFit, the default, used
   *  everywhere else) or "mark" (botMarkFit), only for the composer's
   *  Agent chip and the Agent menu: the body's longer side fills the slot
   *  and the slot grows to exactly 18 px on hover (HOVER_POP_FILL). */
  fit?: BotFitRule;
  /** One of a set of samples: its shape is prepared in idle time, after
   *  those of the characters that stand for an Agent. */
  sample?: boolean;
}

export type BotFitRule = "avatar" | "mark";

/** Shared post-layout scheduler for first-time `mountAvatar` calls so
 *  `open-bot-avatar/dom` never forces layout during React's commit phase. */
const pendingMounts = new Map<HTMLElement, () => void>();
let mountObserver: ResizeObserver | null = null;
const dropMount = (element: HTMLElement) => {
  if (!pendingMounts.delete(element)) return;
  mountObserver?.unobserve(element);
  if (!pendingMounts.size) { mountObserver?.disconnect(); mountObserver = null; }
};

function scheduleAvatarMount(element: HTMLElement, mount: () => void): () => void {
  if (typeof ResizeObserver === "undefined") {
    if (typeof requestAnimationFrame !== "function") { mount(); return () => {}; }
    const id = requestAnimationFrame(mount);
    return () => cancelAnimationFrame(id);
  }
  mountObserver ??= new ResizeObserver((entries) => {
    for (const entry of entries) {
      const target = entry.target as HTMLElement;
      const run = pendingMounts.get(target);
      if (run) { dropMount(target); run(); }
    }
  });
  pendingMounts.set(element, mount);
  mountObserver.observe(element);
  return () => dropMount(element);
}

export function BotAvatar({ shape, color, size, live = false, mood = "idle", label = "", className, fit: fitRule = "avatar", sample = false }: BotAvatarProps) {
  const slot = useRef<HTMLSpanElement | null>(null);
  const host = useRef<HTMLSpanElement | null>(null);
  const pop = useAnimation();
  const mounted = useRef<MountedAvatar | null>(null);
  const hex = BOT_COLORS[isBotColor(color) ? color : DEFAULT_BOT_COLOR];
  const prepared = useSyncExternalStore(watchShapes, () => shapeReady(shape), () => false);
  const runtime = prepared ? loadedBotRuntime() : undefined;
  const drawn = !!runtime && prepared;

  useEffect(() => {
    if (!prepared) {
      if (sample) warmShapes([shape]);
      else wantShape(shape);
    }
    const existing = loadedBotRuntime();
    if (existing) startWarming(existing);
    else void loadBotRuntime().then(startWarming).catch(() => {});
  }, [prepared, shape, sample]);
  const reduced = usePrefersReducedMotion();
  const moving = live && !reduced;

  const still = useMemo(() => {
    if (!runtime || !drawn || moving) return null;
    const svg = runtime.renderStill(runtime.definition(shape), { color: hex, eyeColor: BOT_EYE_COLOR, motion: mood, reducedMotion: true });
    return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
  }, [runtime, drawn, moving, shape, hex, mood]);

  useEffect(() => {
    const element = host.current;
    if (!runtime || !element || !drawn || !moving) {
      mounted.current?.destroy();
      mounted.current = null;
      return;
    }
    const options = {
      definition: runtime.definition(shape),
      color: hex,
      eyeColor: BOT_EYE_COLOR,
      mood,
      still: !moving,
      followPointer: false,
      label,
    };
    if (mounted.current) {
      mounted.current.update(options);
      return;
    }
    return scheduleAvatarMount(element, () => {
      if (host.current !== element || mounted.current) return;
      mounted.current = runtime.mountAvatar(element, options);
    });
  }, [runtime, drawn, shape, hex, mood, moving, label]);

  // Glances only while idle: a working or happy character has its own pose.
  const wandering = moving && mood === "idle";
  useEffect(() => {
    if (!drawn || !wandering) return;
    const stop = startWander((lookAt) => mounted.current?.update({ lookAt }));
    return () => {
      stop();
      mounted.current?.update({ lookAt: null });
    };
  }, [drawn, wandering]);

  useEffect(() => {
    const element = slot.current;
    if (!element || reduced) return;
    return followHostHover(element, () => void pop.start("animate"), () => void pop.start("normal"));
  }, [pop, reduced]);

  useEffect(() => () => {
    mounted.current?.destroy();
    mounted.current = null;
  }, []);

  const fit = fitRule === "mark" ? botMarkFit(shape) : botFit(shape);
  const style: CSSProperties = {
    position: "relative",
    width: size,
    height: size,
    flexShrink: 0,
    display: "inline-block",
    verticalAlign: "middle",
  };
  // The renderer draws into the body's own box, larger than the slot, so a
  // live canvas is sized for what shows instead of being scaled up.
  const bodyStyle: CSSProperties = {
    position: "absolute",
    left: fit.left * size,
    top: fit.top * size,
    width: fit.scale * size,
    height: fit.scale * size,
  };
  // Data attributes are not in motion's prop types; they pass through to the span.
  const slotProps = {
    ref: slot,
    className,
    style,
    initial: "normal",
    animate: pop,
    variants: fitRule === "mark" ? HOVER_POP_FILL : HOVER_POP,
    transition: HOVER_SPRING,
    "data-bot-shape": shape,
    "data-bot-live": live ? "" : undefined,
  } as Parameters<typeof motion.span>[0];
  return createElement(
    motion.span,
    slotProps,
    still ? createElement("img", { src: still, alt: label, draggable: false, style: { ...bodyStyle, maxWidth: "none" }, "data-bot-body": "" })
      : createElement("span", { ref: host, style: bodyStyle, "data-bot-body": "" }),
    drawn ? null : standIn(shape, hex, bodyStyle),
  );
}

/** The character while its shape is being prepared: the flat glyph in its
 *  colours, in the box the renderer will draw into. */
function standIn(shape: string, hex: string, box: CSSProperties) {
  const glyph = botGlyph(shape);
  return createElement(
    "svg",
    { viewBox: "0 0 100 100", style: { ...box, overflow: "visible" }, "aria-hidden": "true", "data-bot-stand-in": "" },
    createElement("path", { d: glyph.body, fill: hex }),
    createElement("path", { d: glyph.eyes, fill: BOT_EYE_COLOR }),
  );
}
