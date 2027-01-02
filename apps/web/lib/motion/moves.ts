/**
 * What stays, moves; it never goes and comes back.
 *
 * Before a change of form the places of the marked elements are noted, and
 * after it each is drawn from where it was to where it is (FLIP). An element
 * is known by its key, not by its node: a chat drawn as a row and then as a
 * square is one thing that travels, and so is a link that stood in a column
 * and now stands in a line. What has no counterpart fades, in or out, where
 * it stands; what stays is never drawn in that as well.
 *
 *   data-flip="chat:ID"   the key. Nested ones are placed against each other:
 *                         a card moves and its rows move in it.
 *   data-flip-size        its width and height move too: a frame or a tint,
 *                         never something with text in it. "scale": drawn so,
 *                         which costs no layout. For a plain ground, whose
 *                         corners may stretch on the way.
 *   data-flip-end         inside a keyed element, what stands at its right
 *                         edge, and stays at it while the width changes.
 *   data-flip-mark="16"   px from the left to the point that meets the other
 *                         form, when a key changes between one with a mark and
 *                         one without (a row's state mark, a square). That
 *                         point alone travels: the words beside it fade where
 *                         they stand.
 *   data-flip-point       in one with a mark, the marker slot whose inner
 *                         `[data-flip-glyph]` (dot or ring) morphs directly
 *                         into and out of the square form.
 *   data-flip-glyph       inside `data-flip-point`, the actual dot ("dot") or
 *                         spinner ring ("ring") that changes shape with the
 *                         square instead of cross-fading.
 *   data-flip-carry       travels as a copy over the list, from one clipped
 *                         part to another; "over": over everything, from one
 *                         fading part to another; "row": so too, from its left
 *                         end, opened up to its width.
 *   data-flip-wipe        what a section holds, in an element of its own. As
 *                         the section opens or folds it does not fade: it is
 *                         uncovered and covered by the section's lower edge.
 *                         So is the end of it ("Show less"). Where a filter
 *                         takes chats from between others, those fade: the
 *                         edge would not pass over them all.
 *   data-flip-remount     moves only when drawn anew (its own element moves
 *                         by other means).
 *   data-flip-edge        from out of view it comes in from just past the edge,
 *                         not from where it was: only the end of a long way is seen.
 *
 * Everything moves by `translate`, which leaves `transform` to whoever uses
 * it and costs the compositor only. A change during a move starts from where
 * things are: what is still bound for the same place goes on at the speed it
 * has, and only what is sent elsewhere sets out anew.
 *
 * Reading places costs a layout only when the page has changed since the last
 * one. So the places after a change are read in the same frame once the
 * browser has laid it out and before it paints (a ResizeObserver's turn).
 * While things move they are not measured at all: where each is follows from
 * its way and the time. What is in something out of view is not measured: it is taken
 * to be where that is, and comes in from there. One that was in view is: it is
 * seen leaving for its own place.
 */
export interface Pace { duration: number; easing: string }
export const MOVE: Pace = { duration: 240, easing: "cubic-bezier(0.3, 0, 0.1, 1)" };
/** One thing handed from a row to another by a press: short, and under way at once. */
const PICK: Pace = { duration: 200, easing: "cubic-bezier(0.2, 0, 0, 1)" };
/** Sent elsewhere on its way: it does not stop first. */
const TURN_EASING = "cubic-bezier(0.1, 0.5, 0.1, 1)";
const FADE_MS = 110;
/** What is gone leaves faster than anything comes: others move through its place. */
const LEAVE_MS = 70;
const LATE_MS = 500;
/** What is drawn this far past the edge of what is uncovered still shows: rings, highlights. */
const WIPE_MARGIN = 8;

export interface MovesConfig {
  root: () => HTMLElement | null;
  /** The scroller in the root: what is past its edges is not in view. */
  view: string;
  /** In the scroller, what copies are drawn in. */
  list: string;
  /** Marked elements that do not count in the root's present state. */
  skip: (root: HTMLElement) => string;
  /** An attribute the leaving elements' styles depend on. */
  context: string;
}

interface MarkStyle {
  w: number;
  h: number;
  radius: number;
  bg: string;
  isRing: boolean;
}

interface Seen {
  key: string;
  el: HTMLElement;
  rect: DOMRect;
  within: Seen | null;
  shown: boolean;
  /** What it is in is out of view: `rect` is that one's. */
  unseen: boolean;
  inView: boolean;
  /** How far it had faded in. */
  opacity: number;
  /** Its mark is still on its way: how far from its place in it. */
  mark?: { x: number; y: number };
  /** Visual geometry/color of a row's mark or a square, captured while connected. */
  markStyle?: MarkStyle | null;
  /** Its parent's classes: a leaving element is still styled by them. */
  host: string;
}
/** Lightweight placeholder for a `[data-flip]` node inside an off-screen ancestor. */
interface UnseenEntry {
  /** Measured off-screen ancestor whose rect & viewport flags this descendant inherits. */
  root: Seen;
  /** Key of the immediate `[data-flip]` parent (preserved for same-container checks). */
  withinKey: string;
  /** Value of `data-flip-mark` attribute, or null if absent. */
  mark: string | null;
}
interface LookResult {
  seen: Map<string, Seen>;
  unseen: Map<string, UnseenEntry>;
  whole?: DOMRect;
  view?: DOMRect;
  scroller?: Element | null;
}
interface Picture {
  seen: Map<string, Seen>;
  unseen: Map<string, UnseenEntry>;
  context: string | null;
  only?: string;
  ways: Map<string, Way>;
}
interface Offset { x: number; y: number; enter: boolean }
/** How far from its place in what it is in a thing set out, and how much larger. A copy is in nothing. */
interface Way {
  x: number; y: number; w: number; h: number;
  copy: boolean;
  /** How far its mark came, which went without it. */
  mark?: { x: number; y: number };
  /** Uncovered by the edge of what it is in, not by its own. */
  within?: boolean;
  pace: Pace;
  /** One of its animations, whose progress is that of all of them. */
  clock: Animation | null;
  /** Taken up from an earlier change: how far along it was. */
  time?: number;
  left?: number;
}
/** The places after the last change, and the way of each thing to its own. */
interface Course {
  seen: Map<string, Seen>;
  unseen: Map<string, UnseenEntry>;
  ways: Map<string, Way>;
  only?: string;
  skip: string;
  view: Span;
  whole: Span;
}
interface Span { top: number; bottom: number }
interface ClipResizePlan {
  maxW: number;
  maxH: number;
  fromRight: number;
  fromBottom: number;
  toRight: number;
  toBottom: number;
  round: string;
}
const STILL: Offset = { x: 0, y: 0, enter: false };
const GHOSTS = "data-flip-ghosts";
const LIFTED = "data-flip-lifted";

export class Moves {
  private before: Picture | null = null;
  private pace = MOVE;
  private running = new Set<Animation>();
  private entering = new Map<Element, Animation>();
  private undo: (() => void)[] = [];
  private waiting: ResizeObserver | null = null;
  private course: Course | null = null;
  /** Where this change's copies are drawn. */
  private layers = new Map<HTMLElement, HTMLElement>();
  private origins = new Map<Element, { x: number; y: number }>();
  private config: MovesConfig;
  private turn = 0;
  /** What is being covered, by the key of what it stood in. It ends by itself. */
  private closing = new Map<string, { box: HTMLElement; going: Animation }>();
  /** Theme-level MarkStyle cache invalidated only on theme/style-reader change. */
  private markCache = new Map<string, MarkStyle | null>();
  private markThemeKey = "";
  private markStyleFn: typeof getComputedStyle | null = null;

  constructor(config: MovesConfig) { this.config = config; }

  /** Notes where things are, before the change is in the page. */
  capture(only?: string): void {
    const root = this.config.root();
    if (!root || typeof root.animate !== "function" || document.hidden) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    // What moves now is taken up by the next move, so that has all of it.
    if ((this.running.size || this.closing.size) && this.course?.only !== only) only = undefined;
    // Two parts of one change: the larger picture already has what the smaller one needs.
    if (this.before) {
      if (!this.before.only || this.before.only === only) return;
      // Two distinct scoped triggers in the same commit: merge rather than overwriting.
      if (only) {
        const extra = this.look(root, only);
        for (const [key, one] of extra.seen) {
          if (!this.before.seen.has(key)) this.before.seen.set(key, one);
        }
        for (const [key, entry] of extra.unseen) {
          if (!this.before.unseen.has(key)) this.before.unseen.set(key, entry);
        }
        this.before.only = `${this.before.only}, ${only}`;
        return;
      }
    }
    const ways = new Map<string, Way>();
    const going = this.underway(root, ways);
    const result = going && (!this.course!.only || only) ? going : this.look(root, only);
    if (going && result !== going) {
      // Only some of what is wanted now was on its way; a copy is not found where its original stands.
      for (const [key, { rect, opacity, shown, mark, markStyle }] of going.seen) {
        const one = result.seen.get(key);
        if (one) result.seen.set(key, { ...one, rect, opacity, shown, mark, markStyle: markStyle ?? one.markStyle });
      }
    }
    this.before = {
      ways,
      seen: result.seen,
      unseen: result.unseen,
      context: root.querySelector(`[${this.config.context}]`)?.getAttribute(this.config.context) ?? null,
      only,
    };
  }

  /** The change is in the page: moves everything, once this frame is laid out. */
  play(pace: Pace = MOVE): void {
    const root = this.config.root();
    if (!this.before || !root) return;
    if (!this.before.seen.size && !this.before.unseen.size) {
      this.before = null;
      return;
    }
    // Deduplicate overlapping same-frame <MovesOn> plays: animations are already
    // cancelled and a single ResizeObserver flush is already armed for this frame.
    if (this.waiting) {
      if (pace !== MOVE) this.pace = pace;
      return;
    }
    this.pace = pace;
    for (const animation of this.running) animation.cancel();
    this.running.clear();
    this.course = null;
    this.entering.clear();
    for (const undo of this.undo.splice(0)) undo();
    const since = performance.now();
    this.waiting = new ResizeObserver(() => {
      this.waiting?.disconnect();
      this.waiting = null;
      // A window hidden meanwhile draws no frames: it is too late then.
      if (performance.now() - since > LATE_MS) this.before = null;
      else this.run();
    });
    this.waiting.observe(root);
    // A change made in another observer's turn is told in this frame only of
    // what is deeper than what that one observed.
    const deeper = root.querySelector(`${this.config.list} [data-flip]`);
    if (deeper) this.waiting.observe(deeper);
  }

  /** Where everything is in the middle of a move; null when that has to be measured. */
  private underway(root: HTMLElement, ways: Map<string, Way>): LookResult | null {
    const { course } = this;
    if (!course || !(this.running.size || this.closing.size) || course.skip !== this.config.skip(root)) return null;
    const seen = new Map<string, Seen>();
    const at = new Map<Seen, Seen>();
    const shift = new Map<Seen, { x: number; y: number }>();
    for (const [key, one] of course.seen) {
      const way = course.ways.get(key);
      const left = way?.clock ? 1 - (way.clock.effect?.getComputedTiming().progress ?? 1) : 0;
      const up = (way?.copy ? null : one.within && shift.get(one.within)) ?? STILL;
      const by = { x: up.x + (way?.x ?? 0) * left, y: up.y + (way?.y ?? 0) * left };
      shift.set(one, by);
      if (way && left > 0) ways.set(key, { ...way, left, time: Number(way.clock!.currentTime ?? 0) });
      const rect = new DOMRect(one.rect.left + by.x, one.rect.top + by.y, one.rect.width + (way?.w ?? 0) * left, one.rect.height + (way?.h ?? 0) * left);
      const clip = one.inView ? course.view : course.whole;
      const now = { ...one, rect, within: one.within && at.get(one.within)!, opacity: this.faded(one.el),
        mark: way?.mark && left > 0 ? { x: way.mark.x * left, y: way.mark.y * left } : undefined,
        shown: !one.unseen && rect.bottom > clip.top && rect.top < clip.bottom };
      at.set(one, now);
      seen.set(key, now);
    }
    const unseen = new Map<string, UnseenEntry>();
    for (const [key, entry] of course.unseen) {
      const mapped = at.get(entry.root);
      if (mapped) unseen.set(key, { root: mapped, withinKey: entry.withinKey, mark: entry.mark });
    }
    return { seen, unseen };
  }

  private faded(el: Element): number {
    const entering = this.entering.get(el);
    return entering ? entering.effect?.getComputedTiming().progress ?? 1 : 1;
  }

  private syncMarkCache(): Map<string, MarkStyle | null> {
    const docEl = document.documentElement;
    const body = document.body;
    const themeKey = `${docEl?.className ?? ""}|${docEl?.getAttribute?.("data-theme") ?? ""}|${docEl?.style?.colorScheme ?? ""}|${body?.className ?? ""}|${body?.getAttribute?.("data-theme") ?? ""}`;
    if (themeKey !== this.markThemeKey || this.markStyleFn !== globalThis.getComputedStyle) {
      this.markThemeKey = themeKey;
      this.markStyleFn = globalThis.getComputedStyle;
      this.markCache.clear();
    }
    return this.markCache;
  }

  /** Single-pass top-down DOM walk with subtree skip-pruning and viewport culling.
   *  `was`: what could be seen before the change. */
  private look(root: HTMLElement, only?: string, was?: Map<string, Seen>): LookResult {
    const seen = new Map<string, Seen>();
    const unseen = new Map<string, UnseenEntry>();
    const styleCache = this.syncMarkCache();
    const configSkip = this.config.skip(root);
    const scroller = root.querySelector(this.config.view);
    const whole = root.getBoundingClientRect();
    if (whole.width < 2 || whole.height < 2) return { seen, unseen, whole, view: whole, scroller };
    const view = scroller?.getBoundingClientRect() ?? whole;

    if (only) {
      const skip = [`[${GHOSTS}]`, configSkip].filter(Boolean).join(", ");
      for (const el of root.querySelectorAll<HTMLElement>(only)) {
        if (el.closest(skip)) continue;
        const rect = el.getBoundingClientRect();
        if (rect.width < 2 || rect.height < 2) continue;
        const inView = !!scroller?.contains(el);
        const clip = inView ? view : whole;
        const shown = rect.bottom > clip.top && rect.top < clip.bottom;
        const key = el.getAttribute("data-flip")!;
        seen.set(key, {
          key, el, rect, within: null, unseen: false, inView,
          shown,
          opacity: this.faded(el),
          markStyle: shown ? readMarkStyle(el, styleCache) : null,
          host: el.parentElement?.className ?? "",
        });
      }
      return { seen, unseen, whole, view, scroller };
    }

    // Track whether any element in `was` was visible so off-screen subtrees can
    // still measure a formerly-visible item flying into an off-screen container.
    let hasWasShown = false;
    if (was) {
      for (const one of was.values()) {
        if (one.shown) { hasWasShown = true; break; }
      }
    }

    const walkUnseen = (parent: Element, ancestor: Seen, withinKey: string): void => {
      for (let node = parent.firstElementChild as HTMLElement | null; node; node = node.nextElementSibling as HTMLElement | null) {
        if (node.hasAttribute(GHOSTS)) continue;
        if (configSkip && node.matches(configSkip)) continue;
        const key = node.getAttribute("data-flip");
        if (key === null) {
          if (node.firstElementChild) walkUnseen(node, ancestor, withinKey);
          continue;
        }
        if (hasWasShown && was!.get(key)?.shown) {
          const rect = node.getBoundingClientRect();
          if (rect.width < 2 || rect.height < 2) continue;
          const clip = ancestor.inView ? view : whole;
          const shown = rect.bottom > clip.top && rect.top < clip.bottom;
          const parentSeen = materializeUnseenParent(node, ancestor, seen);
          const one: Seen = {
            key, el: node, rect, within: parentSeen, unseen: false, inView: ancestor.inView,
            shown,
            opacity: this.faded(node),
            markStyle: shown ? readMarkStyle(node, styleCache) : null,
            host: node.parentElement?.className ?? "",
          };
          seen.set(key, one);
          if (node.firstElementChild) walk(node, one, ancestor.inView);
          continue;
        }
        unseen.set(key, { root: ancestor, withinKey, mark: node.getAttribute("data-flip-mark") });
        if (node.firstElementChild) walkUnseen(node, ancestor, key);
      }
    };

    const walk = (parent: Element, within: Seen | null, inView: boolean): void => {
      // For monotonic vertical conversation-row lists (`[data-conv-row]`), once
      // a row falls below `clip.bottom` every subsequent sibling row is also
      // off-screen — skip O(N) `getBoundingClientRect()` calls on hundreds of
      // rows below the scroll fold unless a specific row was formerly shown.
      let pastConvRowsBottom: Seen | null = null;
      for (let node = parent.firstElementChild as HTMLElement | null; node; node = node.nextElementSibling as HTMLElement | null) {
        if (node.hasAttribute(GHOSTS)) continue;
        if (configSkip && node.matches(configSkip)) continue;
        const childInView = inView || node === scroller;
        const key = node.getAttribute("data-flip");
        if (key === null) {
          if (node.firstElementChild) walk(node, within, childInView);
          continue;
        }
        const isConvRow = node.hasAttribute("data-conv-row");
        if (pastConvRowsBottom && isConvRow && !(hasWasShown && was!.get(key)?.shown)) {
          unseen.set(key, {
            root: pastConvRowsBottom,
            withinKey: within?.key ?? "",
            mark: node.getAttribute("data-flip-mark"),
          });
          continue;
        }
        if (within && !within.shown && !(hasWasShown && was!.get(key)?.shown)) {
          unseen.set(key, { root: within, withinKey: within.key, mark: node.getAttribute("data-flip-mark") });
          if (node.firstElementChild) walkUnseen(node, within, key);
          continue;
        }
        const rect = node.getBoundingClientRect();
        if (rect.width < 2 || rect.height < 2) continue;
        const clip = childInView ? view : whole;
        const shown = rect.bottom > clip.top && rect.top < clip.bottom;
        const one: Seen = {
          key, el: node, rect, within, unseen: false, inView: childInView,
          shown,
          opacity: this.faded(node),
          markStyle: shown ? readMarkStyle(node, styleCache) : null,
          host: node.parentElement?.className ?? "",
        };
        seen.set(key, one);
        if (isConvRow && childInView && rect.top >= clip.bottom) {
          pastConvRowsBottom = one;
        }
        if (node.firstElementChild) {
          if (shown) walk(node, one, childInView);
          else walkUnseen(node, one, key);
        }
      }
    };

    walk(root, null, false);
    return { seen, unseen, whole, view, scroller };
  }

  private run(): void {
    const before = this.before;
    const root = this.config.root();
    this.before = null;
    if (!before || !root) return;
    const was = before.seen;
    const wasUnseen = before.unseen;
    const configSkip = this.config.skip(root);
    const { seen: now, unseen: nowUnseen, whole: wholeRect, view: viewRect, scroller } = this.look(root, before.only, was);
    if (!wholeRect || wholeRect.width < 2 || wholeRect.height < 2) return;
    const reach = wholeRect.height;
    const clips = {
      view: { top: (viewRect ?? wholeRect).top, bottom: (viewRect ?? wholeRect).bottom },
      whole: { top: wholeRect.top, bottom: wholeRect.bottom },
    };
    let needsOrigins = false;
    const clipOf = (one: Seen) => one.inView ? clips.view : clips.whole;
    const pace = before.only ? PICK : this.pace;
    this.layers.clear();
    const ways = new Map<string, Way>();
    const offsets = new Map<Seen, Offset>();
    const starts: (() => void)[] = [];
    const oldOf = (key: string): { seen: Seen; withinKey: string | null; mark: string | undefined } | null => {
      const hit = was.get(key);
      if (hit) return { seen: hit, withinKey: hit.within?.key ?? null, mark: hit.el.dataset.flipMark };
      const u = wasUnseen.get(key);
      if (!u) return null;
      return {
        seen: {
          key, el: u.root.el, rect: u.root.rect, within: u.root,
          shown: false, unseen: true, inView: u.root.inView, opacity: 1, markStyle: null, host: "",
        },
        withinKey: u.withinKey,
        mark: u.mark === null ? undefined : u.mark,
      };
    };

    /** What chats came into or left for another place: covering it would cut them on their way. */
    const crossed = new Set<string>();
    /** These go from one thing into another: over all they pass, with what they are in ("host"). */
    const lifted = new Map<HTMLElement, "" | "host">();
    for (const one of now.values()) {
      const prev = oldOf(one.key);
      if (!prev || prev.withinKey === (one.within?.key ?? null)) continue;
      if (prev.withinKey) crossed.add(prev.withinKey);
      if (one.within) crossed.add(one.within.key);
      if (!prev.withinKey || !one.within || !(one.shown || prev.seen.shown)) continue;
      lifted.set(one.el, "");
      for (let host: Seen | null = one.within; host; host = host.within) if (!lifted.has(host.el)) lifted.set(host.el, "host");
    }
    if (lifted.size) starts.push(() => {
      for (const [el, as] of lifted) { el.style.zIndex = "1"; el.setAttribute(LIFTED, as); }
      this.undo.push(() => { for (const el of lifted.keys()) { el.style.zIndex = ""; el.removeAttribute(LIFTED); } });
    });
    /** The last one in each thing that stayed in it: what comes in right under that goes with it. */
    const last = new Map<string, Seen>();
    const uncovered = new Set<Seen>();
    /** Off-screen elements/hosts whose `content-visibility: auto` would skip drawing an element flying into them. */
    const opened = new Set<HTMLElement>();
    /** In these what stayed has another place: more than their end changed. */
    const shuffled = new Set<string>();
    for (const one of now.values()) {
      const old = was.get(one.key);
      if (!old?.within || !one.within || old.within.key !== one.within.key || old.unseen || one.unseen) continue;
      const remarked = (old.el.dataset.flipMark === undefined) !== (one.el.dataset.flipMark === undefined);
      if (remarked
        || Math.abs(old.rect.left - old.within.rect.left - one.rect.left + one.within.rect.left) > 1
        || Math.abs(old.rect.top - old.within.rect.top - one.rect.top + one.within.rect.top) > 1) shuffled.add(one.within.key);
    }
    /** Counter-translate owed to direct keyed children of a growing clipped card. */
    const childLift = new Map<HTMLElement, { x: number; y: number }>();

    for (const one of now.values()) {
      const prev = oldOf(one.key);
      const old = prev?.seen;
      const oldWithinKey = prev?.withinKey ?? null;
      const oldMark = prev?.mark;
      const up = one.within ? offsets.get(one.within) ?? STILL : STILL;
      const { el, rect } = one;
      let at: Offset = up;
      let enter = 1;
      /** From where a square comes to be its mark. */
      let comes: { x: number; y: number } | null = null;
      const marked = el.dataset.flipMark;
      const remarked = !!old && (oldMark === undefined) !== (marked === undefined);
      if (old && (old.unseen || one.unseen) && oldWithinKey === (one.within?.key ?? null)) {
        // Its own place was not measured on one side, and it is in the same thing on both: goes with that.
        enter = remarked ? 0 : old.opacity;
      } else if (old && remarked && marked !== undefined) {
        // A square that becomes a row's mark morphs directly into the row's glyph:
        // keep the row wrapper at opacity 1 and fade only its non-marker siblings.
        if (old.shown && one.shown) {
          comes = { x: mid(old.rect).x - rect.left - Number(marked), y: mid(old.rect).y - mid(rect).y };
          enter = 1;
        } else {
          enter = 0;
        }
      } else if (old && !(el.dataset.flipRemount !== undefined && old.el === el)) {
        const from = remarked ? { x: old.rect.left + Number(oldMark) + (old.mark?.x ?? 0), y: mid(old.rect).y + (old.mark?.y ?? 0) } : { x: old.rect.left, y: old.rect.top };
        const to = remarked ? mid(rect) : { x: rect.left, y: rect.top };
        const far = (value: number) => {
          if (old.shown) return value;
          const most = el.dataset.flipEdge === undefined ? reach : value < 0 ? rect.bottom - clipOf(one).top : clipOf(one).bottom - rect.top;
          return Math.max(-most, Math.min(most, value));
        };
        at = { x: from.x - to.x, y: far(from.y - to.y), enter: up.enter };
        // A row's dot morphing into a square stays continuously visible (no fade-in pop).
        enter = remarked && !(old.shown && one.shown) ? 0 : old.opacity;
      } else if (!old) {
        enter = 0;
        const above = one.within && last.get(one.within.key);
        if (above && Math.abs(above.rect.left - rect.left) < 1 && Math.abs(above.rect.bottom - rect.top) < 4) at = offsets.get(above)!;
      }
      offsets.set(one, { ...at, ...(enter === 0 && !remarked ? { enter: true } : null) });
      if (one.within && (!old || oldWithinKey === one.within.key)) last.set(one.within.key, one);
      if (!one.shown && !old?.shown) {
        // It is not drawn on its way: what leaves the view for it goes all of its own.
        offsets.set(one, { ...up, enter: offsets.get(one)!.enter });
        continue;
      }
      // Only off-screen elements/ancestors can be skipped by `content-visibility: auto`.
      if (!one.shown) {
        opened.add(el);
        for (let host = one.within; host && !host.shown; host = host.within) opened.add(host.el);
      }

      const prior = before.ways.get(one.key);
      const opensUp = el.dataset.flipCarry === "row";
      const sized = el.dataset.flipSize !== undefined || opensUp;
      // One whose place was not measured has no size to come from either.
      const sizes = !!old?.shown && !one.unseen;
      const wider = sizes ? old!.rect.width - rect.width : 0;
      const taller = sizes ? old!.rect.height - rect.height : 0;
      if (old && el.dataset.flipCarry !== undefined && (old.el !== el || prior?.copy)) {
        if (!one.shown) continue;
        // From where it was, or in from the edge it is past.
        const { top, bottom } = clipOf(one);
        const y = old.shown ? old.rect.top : old.rect.top < top ? top : bottom - rect.height;
        const way = this.way(prior, { x: old.rect.left - rect.left - (sized ? 0 : wider / -2), y: y - rect.top - (sized ? 0 : taller / -2), w: sized ? wider : 0, h: sized ? taller : 0 }, pace, true);
        ways.set(one.key, way);
        // Only read computed borderRadius when the carried box resizes (avoids O(N) style reads).
        const borderRadius = sized ? getComputedStyle(el).borderRadius : null;
        needsOrigins = true;
        starts.push(() => this.carry(one, old.el, root, before, way, borderRadius));
        continue;
      }
      const way = this.way(prior, { x: at.x - up.x, y: at.y - up.y, w: wider, h: taller }, pace, false);
      ways.set(one.key, way);
      if (comes) {
        // Store the dot's travel relative to its moving row so mid-flight reversal is exact.
        const dx = comes.x - up.x;
        const dy = comes.y - up.y;
        way.mark = { x: dx, y: dy };
        // It has its own size from the start.
        way.w = way.h = 0;
        // Pre-read visible non-marker siblings before any DOM writes in `starts`
        // so morphSquareToMark never forces a style recalc mid-write batch.
        const point = findPoint(el);
        const fadeTargets: Element[] = [];
        for (const child of el.children) {
          if (child === point) continue;
          const op = parseFloat(getComputedStyle(child).opacity);
          if (!Number.isNaN(op) && op < 0.01) continue;
          fadeTargets.push(child);
        }
        starts.push(() => this.morphSquareToMark(one, old!, way, dx, dy, point, fadeTargets));
        continue;
      }
      if (old && remarked && marked === undefined && old.shown && one.shown) {
        starts.push(() => this.morphMarkToSquare(one, old, way));
        continue;
      }
      const section = el.dataset.flipWipe !== undefined && !crossed.has(one.key) && !shuffled.has(one.key) ? one.within : null;
      if (section) {
        // New, its section's edge uncovers it. There before, it has an edge of its own: something may stand under it.
        const opens = !old || prior?.within ? ways.get(section.key) : way;
        if (opens && opens.h < -0.5) {
          uncovered.add(one);
          way.within = opens !== way;
          const end = way.within ? rect.bottom - section.rect.bottom + inset(section.el) : 0;
          starts.push(() => this.uncover(one, way, opens, { from: end - opens.h, to: end }));
          continue;
        }
      }
      // When a wide project/loose-chat card grows horizontally or vertically without an
      // inner data-flip-wipe, clip its expanding edges with overflow:clip + counter-translate
      // so newly revealed list text and icons never extend outside the card box.
      const lift = childLift.get(el);
      let hasCard = false;
      let inChild: HTMLElement | undefined;
      if (old && !lifted.has(el) && !crossed.has(one.key)) {
        for (let child = el.firstElementChild as HTMLElement | null; child; child = child.nextElementSibling as HTMLElement | null) {
          const childFlip = child.dataset?.flip;
          if (!childFlip) continue;
          if (childFlip.startsWith("card:")) hasCard = true;
          else if (!inChild && childFlip.startsWith("in:")) inChild = child;
        }
      }
      const inWiped = !!inChild && inChild.dataset.flipWipe !== undefined
        && !crossed.has(inChild.dataset.flip!) && !shuffled.has(inChild.dataset.flip!);
      const growW = hasCard && way.w < -0.5 ? -way.w : 0;
      const growH = hasCard && !inWiped && way.h < -0.5 ? -way.h : 0;
      if (growW > 0.5 || growH > 0.5) {
        const directChildren = [...el.children] as HTMLElement[];
        for (const child of directChildren) {
          const childKey = child.dataset?.flip;
          if (!childKey) continue;
          if (growW > 0.5 && (childKey.startsWith("in:") || childKey.startsWith("more:"))) {
            if (growH > 0.5) childLift.set(child, { x: 0, y: growH });
          } else {
            childLift.set(child, { x: growW, y: growH });
          }
        }
        starts.push(() => this.clipCardGrowth(el, way, growW, growH, directChildren, now));
      } else {
        const tx = way.x + (lift?.x ?? 0);
        const ty = way.y + (lift?.y ?? 0);
        if (Math.abs(tx) > 0.5 || Math.abs(ty) > 0.5) {
          starts.push(() => this.follow(el, [{ translate: `${tx}px ${ty}px` }, { translate: "0px 0px" }], way));
        }
      }
      if (enter < 1 && !up.enter && !(one.within && uncovered.has(one.within))) {
        // New around something that was there before: that does not fade in with it.
        const parts = lifted.get(el) === "host" ? around(el, lifted) : [el];
        starts.push(() => {
          for (const part of parts) {
            const fade = this.animate(part, [{ opacity: enter }, { opacity: 1 }], { duration: FADE_MS * 1.5, easing: "ease-out" });
            this.entering.set(part, fade);
            void fade.finished.then(() => this.entering.delete(part), () => {});
          }
        });
      }
      if (sized && !opensUp && (Math.abs(way.w) > 0.5 || Math.abs(way.h) > 0.5)) {
        if (el.dataset.flipSize === "scale") {
          starts.push(() => this.follow(el, [
            { scale: `${(rect.width + way.w) / rect.width} ${(rect.height + way.h) / rect.height}` },
            { scale: "1 1" },
          ], way));
        } else {
          // Read border/position before writes: empty borderless absolute boxes (e.g.
          // `.chosen`, `.searchField`) animate via GPU clip-path with crisp rounded
          // corners and zero per-frame layout; bordered frames (`.frame`) keep exact
          // crisp 1px borders isolated via `contain: layout style`.
          const clipPlan = planClipResize(el, rect, way);
          if (clipPlan) {
            starts.push(() => this.resizeByClip(el, rect, clipPlan, way));
          } else {
            starts.push(() => {
              const prevContain = el.style.contain;
              el.style.contain = "layout style";
              this.undo.push(() => { el.style.contain = prevContain; });
              this.follow(el, [size(rect, way), size(rect)], way);
            });
          }
        }
      }
      if (old && !remarked && Math.abs(way.w) > 0.5) {
        const ends = [...el.querySelectorAll<HTMLElement>("[data-flip-end]")].filter((end) => end.closest("[data-flip]") === el);
        if (ends.length) starts.push(() => { for (const end of ends) this.follow(end, [{ translate: `${way.w}px 0px` }, { translate: "0px 0px" }], way); });
      }
    }
    for (const el of opened) {
      if (getComputedStyle(el).contentVisibility !== "auto") continue;
      starts.push(() => {
        el.style.contentVisibility = "visible";
        this.undo.push(() => { el.style.contentVisibility = ""; });
      });
    }

    const covered = new Map<Seen, Seen[]>();
    /** What fades, by what it goes with and what styles it: one copy for all of those. */
    const fading = new Map<string, { gone: Seen[]; by: { x: number; y: number }; hideGlyph: boolean }>();
    for (const old of was.values()) {
      // A row that becomes a square leaves its words (its dot/ring morphs into the square).
      const left = old.el.dataset.flipMark !== undefined && now.get(old.key)?.el.dataset.flipMark === undefined;
      if (!old.shown || (now.has(old.key) && !left)) continue;
      // Goes with what it is in, or is still there and only out of view.
      if (old.within && !now.has(old.within.key) && !nowUnseen.has(old.within.key)) continue;
      // Skip connected elements hidden only via `skip` (e.g. `.rail-open-only` on collapse)
      // without calling `getBoundingClientRect()` on each one.
      if (old.el.isConnected) {
        if (configSkip && old.el.closest(configSkip)) continue;
        if (old.el.getBoundingClientRect().height >= 2) continue;
      }
      const home = old.within && now.get(old.within.key);
      const along = home ? offsets.get(home) : undefined;
      // All a section held, or some of it.
      const held = old.el.dataset.flipWipe !== undefined ? old : old.within?.el.dataset.flipWipe !== undefined ? old.within : null;
      const folds = held?.within && ways.get(held === old ? held.within.key : held.key);
      const stays = held && now.get(held.key);
      const atEnd = !stays || (!shuffled.has(held.key) && old.rect.top - held.rect.top > stays.rect.height - 2);
      if (!now.has(old.key) && held?.shown && folds && folds.h > 0.5 && !crossed.has(held.key) && atEnd) {
        covered.set(held, [...covered.get(held) ?? [], old]);
        continue;
      }
      const group = [home ? old.within!.key : "", old.inView, old.host, left ? "mark" : ""].join("\n");
      const others = fading.get(group);
      if (others) others.gone.push(old);
      else fading.set(group, { gone: [old], by: { x: -(along?.x ?? 0), y: -(along?.y ?? 0) }, hideGlyph: left });
    }
    if (fading.size) needsOrigins = true;
    for (const { gone, by, hideGlyph } of fading.values()) starts.push(() => this.fly(gone, root, before, now, by, false, hideGlyph));

    if (covered.size) needsOrigins = true;
    for (const [held, gone] of covered) {
      const stays = now.get(held.key);
      const section = stays ?? now.get(held.within!.key)!;
      const folds = ways.get(section.key)!;
      const along = offsets.get(section) ?? STILL;
      const end = held.rect.bottom - (stays ? held : held.within!).rect.top - section.rect.height + (stays ? 0 : inset(section.el));
      starts.push(() => this.cover(held, gone, root, before, now, folds, along, { from: end - folds.h, to: end }));
    }

    // The last reads: from here on the page changes. Only read container
    // origins when ghost copies (carry/fade/cover) are actually spawned.
    this.origins.clear();
    if (needsOrigins) {
      this.origins.set(root, { x: wholeRect.left + root.clientLeft, y: wholeRect.top + root.clientTop });
      const listHost = root.querySelector<HTMLElement>(this.config.list);
      if (listHost && listHost !== root) {
        const at = listHost.getBoundingClientRect();
        this.origins.set(listHost, { x: at.left + listHost.clientLeft, y: at.top + listHost.clientTop });
      }
    }
    const course: Course = { seen: now, unseen: nowUnseen, ways, only: before.only, skip: configSkip, ...clips };
    for (const start of starts) start();
    if (this.running.size || this.closing.size) {
      this.course = course;
      // Scrolled, everything is somewhere else.
      scroller?.addEventListener("scroll", () => { if (this.course === course) this.course = null; }, { once: true, passive: true });
    }
    const all = [...this.running, ...[...this.closing.values()].map(({ going }) => going)];
    const turn = ++this.turn;
    void Promise.allSettled(all.map((animation) => animation.finished)).then(() => {
      if (turn !== this.turn) return;
      if (this.course === course) this.course = null;
      for (const undo of this.undo.splice(0)) undo();
    });
  }

  private animate(el: Element, frames: Keyframe[], options?: KeyframeAnimationOptions): Animation {
    const animation = el.animate(frames, { ...this.pace, ...options });
    this.running.add(animation);
    animation.finished.then(() => this.running.delete(animation), () => {});
    return animation;
  }

  /** The way from `at` to its place; the one it is on already when that ends there too. */
  private way(prior: Way | undefined, at: { x: number; y: number; w: number; h: number }, pace: Pace, copy: boolean): Way {
    if (!prior) return { ...at, copy, pace, clock: null };
    const same = prior.copy === copy && (["x", "y", "w", "h"] as const).every((side) => Math.abs(prior[side] * prior.left! - at[side]) < 1);
    return same ? { ...prior, clock: null } : { ...at, copy, pace: { ...pace, easing: TURN_EASING }, clock: null };
  }

  private follow(el: Element, frames: Keyframe[], way: Way, options?: KeyframeAnimationOptions): Animation {
    const animation = this.animate(el, frames, { ...way.pace, ...options });
    if (way.time) animation.currentTime = way.time;
    way.clock ??= animation;
    return animation;
  }

  /** Animates a borderless absolute element's width/height change on the GPU via
   *  `clip-path: inset(...)` with crisp rounded corners and zero per-frame layout. */
  private resizeByClip(el: HTMLElement, rect: DOMRect, plan: ClipResizePlan, way: Way): void {
    const prevW = el.style.width;
    const prevH = el.style.height;
    const prevWill = el.style.willChange;
    const expandW = plan.maxW > rect.width + 0.5;
    const expandH = plan.maxH > rect.height + 0.5;
    if (expandW) el.style.width = `${plan.maxW}px`;
    if (expandH) el.style.height = `${plan.maxH}px`;
    el.style.willChange = "transform, clip-path";
    this.undo.push(() => {
      if (expandW) el.style.width = prevW;
      if (expandH) el.style.height = prevH;
      el.style.willChange = prevWill;
    });
    this.follow(el, [
      { clipPath: `inset(0px ${plan.fromRight}px ${plan.fromBottom}px 0px${plan.round})` },
      { clipPath: `inset(0px ${plan.toRight}px ${plan.toBottom}px 0px${plan.round})` },
    ], way);
  }

  /** A section opens: what it holds stays in its place behind an edge that goes
   *  down with the section's. The edge is that of the element and goes by
   *  `translate`, and its content goes the other way by as much: the
   *  compositor draws all of it. */
  private uncover(one: Seen, way: Way, opens: Way, rest: { from: number; to: number }): void {
    const { el } = one;
    this.closing.get(one.key)?.box.remove();
    this.closing.delete(one.key);
    clip(el);
    this.undo.push(() => { el.style.overflow = el.style.overflowClipMargin = ""; });
    const from = rest.from + WIPE_MARGIN;
    const to = rest.to + WIPE_MARGIN;
    this.follow(el, [{ translate: `${way.x}px ${way.y - from}px` }, { translate: `0px ${-to}px` }], opens);
    for (const child of el.children) this.follow(child, [{ translate: `0px ${from}px` }, { translate: `0px ${to}px` }], opens);
    way.clock ??= opens.clock;
  }

  /** The other way: what a section held stands where it stood until the edge has gone over it. */
  private cover(held: Seen, gone: Seen[], root: HTMLElement, before: Picture, now: Map<string, Seen>, folds: Way, along: Offset, rest: { from: number; to: number }): void {
    const layer = this.layer(root, held.inView, before);
    const all = gone.includes(held);
    const content = all ? double(held.el, now) : together(gone, held.rect, now);
    const box = this.copy(content, held.rect, all ? held.host : "", layer);
    clip(box);
    box.style.contain = "layout style";
    box.style.willChange = "transform";
    // The section may be on its way already: where this would have set out with it.
    const whole = folds.time ? 1 / folds.left! : 1;
    const from = rest.from + WIPE_MARGIN;
    const to = rest.to + WIPE_MARGIN;
    const options = { ...folds.pace, fill: "forwards" as const };
    // Not among what the next change cuts short.
    const going = box.animate([
      { translate: `${along.x * whole - along.x}px ${along.y * whole - along.y - from}px` },
      { translate: `${-along.x}px ${-along.y - to}px` },
    ], options);
    const still = content.animate([{ translate: `0px ${from}px` }, { translate: `0px ${to}px` }], options);
    if (folds.time) going.currentTime = still.currentTime = folds.time;
    folds.clock ??= going;
    this.closing.get(held.key)?.box.remove();
    this.closing.set(held.key, { box, going });
    const done = () => {
      if (this.closing.get(held.key)?.box === box) this.closing.delete(held.key);
      discard(box);
    };
    going.finished.then(done, done);
  }

  /** Where copies are drawn: in the list, scrolled and cut with it, or over everything. */
  private layer(root: HTMLElement, inView: boolean, before: Picture): HTMLElement {
    const host = (inView ? root.querySelector<HTMLElement>(this.config.list) : null) ?? root;
    const made = this.layers.get(host);
    if (made) return made;
    const layer = document.createElement("div");
    layer.setAttribute(GHOSTS, "");
    layer.setAttribute("aria-hidden", "true");
    layer.inert = true;
    if (before.context !== null) layer.setAttribute(this.config.context, before.context);
    layer.style.cssText = `position:absolute;inset:0;z-index:5;pointer-events:none;contain:layout style`;
    host.append(layer);
    this.layers.set(host, layer);
    return layer;
  }

  /** A copy of an element, standing at `rect`. */
  private copy(node: HTMLElement, rect: DOMRect, host: string, layer: HTMLElement): HTMLElement {
    const origin = this.origins.get(layer.parentElement!)!;
    const box = document.createElement("div");
    box.className = host;
    box.style.cssText = `position:absolute;display:block;margin:0;padding:0;border:0;transform:none;background:none;box-shadow:none;`
      + `left:${rect.left - origin.x}px;top:${rect.top - origin.y}px;width:${rect.width}px;height:${rect.height}px`;
    node.style.margin = "0";
    // The box stands where the element stood: no inset of its own on top of that.
    node.style.inset = "0";
    node.style.width = "100%";
    node.style.height = "100%";
    box.append(node);
    layer.append(box);
    return box;
  }

  /** A row's dot/ring morphs directly into the square: opacity stays 1 throughout.
   *  Promoted to its own isolated compositor layer during flight so paint/raster
   *  never invalidates the surrounding card or list backing texture. */
  private morphMarkToSquare(one: Seen, old: Seen, way: Way): void {
    const { el, rect } = one;
    const fromS = old.markStyle;
    const toS = one.markStyle;
    const fromW = fromS?.w ?? 8;
    const fromH = fromS?.h ?? 8;
    const sx = fromW / rect.width;
    const sy = fromH / rect.height;
    const startR = rect.width / 2;
    const endR = toS?.radius ?? 3;
    const prevZ = el.style.zIndex;
    const prevWill = el.style.willChange;
    const prevContain = el.style.contain;
    el.style.zIndex = "6";
    el.style.willChange = "transform";
    el.style.contain = "layout style";
    this.undo.push(() => {
      el.style.zIndex = prevZ;
      el.style.willChange = prevWill;
      el.style.contain = prevContain;
    });

    if (fromS?.isRing && fromS.bg) {
      const targetBg = toS?.bg || fromS.bg;
      this.follow(el, [
        { translate: `${way.x}px ${way.y}px`, scale: `${sx} ${sy}`, borderRadius: `${startR}px`, backgroundColor: "transparent", boxShadow: `inset 0 0 0 2.2px ${fromS.bg}` },
        { backgroundColor: "transparent", boxShadow: `inset 0 0 0 ${rect.width / 2}px ${targetBg}`, offset: 0.45 },
        { translate: "0px 0px", scale: "1 1", borderRadius: `${endR}px`, backgroundColor: targetBg, boxShadow: `inset 0 0 0 ${rect.width / 2}px ${targetBg}` },
      ], way);
      return;
    }

    const startFrame: Keyframe = { translate: `${way.x}px ${way.y}px`, scale: `${sx} ${sy}` };
    const endFrame: Keyframe = { translate: "0px 0px", scale: "1 1" };
    if (Math.abs(startR - endR) > 0.1) {
      startFrame.borderRadius = `${startR}px`;
      endFrame.borderRadius = `${endR}px`;
    }
    if (fromS?.bg && toS?.bg && fromS.bg !== toS.bg) {
      startFrame.backgroundColor = fromS.bg;
      endFrame.backgroundColor = toS.bg;
    }
    this.follow(el, [startFrame, endFrame], way);
  }

  /** A square morphs directly into the row's dot/ring while row text fades in around it. */
  private morphSquareToMark(
    one: Seen,
    old: Seen,
    way: Way,
    dx: number,
    dy: number,
    point: HTMLElement | null,
    fadeTargets: readonly Element[],
  ): void {
    const { el } = one;
    // Fade only visible non-marker siblings (pre-filtered in read phase).
    for (const child of fadeTargets) {
      const fade = this.animate(child, [{ opacity: 0 }, { opacity: 1 }], { duration: FADE_MS * 1.5, easing: "ease-out" });
      this.entering.set(child, fade);
      void fade.finished.then(() => this.entering.delete(child), () => {});
    }
    if (!point) return;
    const glyph = findGlyph(el, point);
    if (!glyph) return;

    const prevZ = point.style.zIndex;
    const prevPointContain = point.style.contain;
    const prevGlyphWill = glyph.style.willChange;
    const prevGlyphContain = glyph.style.contain;
    point.setAttribute("data-flip-guide-enter", "");
    point.style.zIndex = "6";
    point.style.contain = "layout style";
    glyph.style.willChange = "transform";
    glyph.style.contain = "layout style paint";
    this.undo.push(() => {
      point.removeAttribute("data-flip-guide-enter");
      point.style.zIndex = prevZ;
      point.style.contain = prevPointContain;
      glyph.style.willChange = prevGlyphWill;
      glyph.style.contain = prevGlyphContain;
    });

    const fromS = old.markStyle;
    const toS = one.markStyle;
    const fromW = fromS?.w ?? old.rect.width;
    const fromH = fromS?.h ?? old.rect.height;
    const toW = toS?.w ?? 8;
    const toH = toS?.h ?? 8;
    const sx = fromW / toW;
    const sy = fromH / toH;
    const startR = (fromS?.radius ?? 3) / sx;
    const endR = toW / 2;

    if (toS?.isRing && fromS?.bg) {
      const targetBg = toS.bg || fromS.bg;
      this.follow(glyph, [
        { translate: `${dx}px ${dy}px`, scale: `${sx} ${sy}`, opacity: 0 },
        { opacity: 1, offset: 0.55 },
        { translate: "0px 0px", scale: "1 1", opacity: 1 },
      ], way);
      const shell = document.createElement("span");
      shell.setAttribute("aria-hidden", "true");
      shell.style.cssText = `position:absolute;left:50%;top:50%;width:${toW}px;height:${toH}px;margin-left:${-toW / 2}px;margin-top:${-toH / 2}px;pointer-events:none;box-sizing:border-box;contain:layout style paint;will-change:transform,opacity;`;
      point.append(shell);
      const shellAnim = this.follow(shell, [
        { translate: `${dx}px ${dy}px`, scale: `${sx} ${sy}`, borderRadius: `${startR}px`, boxShadow: `inset 0 0 0 ${toW / 2}px ${fromS.bg}`, opacity: 1 },
        { borderRadius: `${endR}px`, boxShadow: `inset 0 0 0 2.2px ${targetBg}`, opacity: 1, offset: 0.55 },
        { translate: "0px 0px", scale: "1 1", borderRadius: `${endR}px`, boxShadow: `inset 0 0 0 2px ${targetBg}`, opacity: 0 },
      ], way);
      const removeShell = () => shell.remove();
      this.undo.push(removeShell);
      void shellAnim.finished.then(removeShell, removeShell);
      return;
    }

    const startFrame: Keyframe = { translate: `${dx}px ${dy}px`, scale: `${sx} ${sy}` };
    const endFrame: Keyframe = { translate: "0px 0px", scale: "1 1" };
    if (Math.abs(startR - endR) > 0.1) {
      startFrame.borderRadius = `${startR}px`;
      endFrame.borderRadius = `${endR}px`;
    }
    if (fromS?.bg && toS?.bg && fromS.bg !== toS.bg) {
      startFrame.backgroundColor = fromS.bg;
      endFrame.backgroundColor = toS.bg;
    }
    this.follow(glyph, [startFrame, endFrame], way);
  }

  /** Clips a growing card with GPU-composited overflow:clip + counter-translate
   *  on its growing axes only (so a card shrinking on the other axis is never cut).
   *  Row/footer bodies also clip horizontally so the card's 8px right padding holds. */
  private clipCardGrowth(el: HTMLElement, way: Way, growW: number, growH: number, children: HTMLElement[], now: Map<string, Seen>): void {
    const prevX = el.style.overflowX;
    const prevY = el.style.overflowY;
    if (growW > 0.5) el.style.overflowX = "clip";
    if (growH > 0.5) el.style.overflowY = "clip";
    this.undo.push(() => { el.style.overflowX = prevX; el.style.overflowY = prevY; });
    this.follow(el, [{ translate: `${way.x - growW}px ${way.y - growH}px` }, { translate: "0px 0px" }], way);
    for (const child of children) {
      const childKey = child.dataset?.flip;
      if (growW > 0.5 && childKey && (childKey.startsWith("in:") || childKey.startsWith("more:"))) {
        const cPrevX = child.style.overflowX;
        child.style.overflowX = "clip";
        this.undo.push(() => { child.style.overflowX = cPrevX; });
        for (const inner of child.children) {
          this.follow(inner, [{ translate: `${growW}px 0px` }, { translate: "0px 0px" }], way);
        }
        if (!now.has(childKey) && growH > 0.5) {
          this.follow(child, [{ translate: `0px ${growH}px` }, { translate: "0px 0px" }], way);
        }
      } else if (!childKey || !now.has(childKey)) {
        this.follow(child, [{ translate: `${growW}px ${growH}px` }, { translate: "0px 0px" }], way);
      }
    }
  }

  /** What is gone from the page, all of it out of one thing: fades on its way. */
  private fly(gone: Seen[], root: HTMLElement, before: Picture, now: Map<string, Seen>, by: { x: number; y: number }, travels: boolean, hideGlyph = false): Animation {
    const [old] = gone;
    const layer = this.layer(root, old.inView, before);
    const box = gone.length > 1 ? this.copy(together(gone, old.rect, now, hideGlyph), old.rect, "", layer) : this.copy(double(old.el, now, hideGlyph), old.rect, old.host, layer);
    box.style.contain = "layout style";
    box.style.willChange = "transform, opacity";
    // What fades ends by itself: a change meanwhile does not cut it off. What travels is taken up by that.
    const way = box.animate([{ translate: "0px 0px" }, { translate: `${by.x}px ${by.y}px` }], { ...this.pace, fill: "forwards" });
    const fade = box.animate(travels ? [{ opacity: old.opacity }, { opacity: 1, offset: 0.5 }, { opacity: 0 }] : [{ opacity: old.opacity }, { opacity: 0 }],
      { duration: travels ? this.pace.duration : LEAVE_MS, easing: travels ? "linear" : "ease-out", fill: "forwards" });
    const done = () => discard(box);
    fade.finished.then(done, done);
    if (travels) this.undo.push(() => { if (box.isConnected) discard(box); });
    return way;
  }

  /** Drawn elsewhere now: a copy makes the way, and the thing itself is there when it arrives. */
  private carry(one: Seen, was: HTMLElement, root: HTMLElement, before: Picture, way: Way, corner: string | null): void {
    const layer = this.layer(root, !one.el.dataset.flipCarry, before);
    const node = double(one.el);
    // What is carried on its own is not drawn in this as well.
    for (const part of node.querySelectorAll<HTMLElement>("[data-flip-carry]")) part.style.visibility = "hidden";
    const box = this.copy(node, one.rect, corner === null ? one.host : "", layer);
    box.setAttribute("data-flip-carried", "");
    // What held it may cut at its own, larger box: at this size that would cut the thing itself.
    box.style.overflow = "visible";
    box.style.contain = "layout style";
    if (corner !== null) node.style.borderRadius = corner;
    const resizes = Math.abs(way.w) > 0.5 || Math.abs(way.h) > 0.5;
    box.style.willChange = resizes ? "transform, clip-path" : "transform";
    const going = this.follow(box, [{ translate: `${way.x}px ${way.y}px` }, { translate: "0px 0px" }], way, { fill: "forwards" });
    // Reveal/hide width & height on the GPU compositor via `clip-path: inset(...)`
    // with exact rounded corners instead of per-frame layout `width`/`height`.
    if (resizes) {
      const startW = Math.max(0, one.rect.width + way.w);
      const startH = Math.max(0, one.rect.height + way.h);
      const maxW = Math.max(one.rect.width, startW);
      const maxH = Math.max(one.rect.height, startH);
      if (maxW > one.rect.width + 0.5) box.style.width = `${maxW}px`;
      if (maxH > one.rect.height + 0.5) box.style.height = `${maxH}px`;
      const fromRight = Math.max(0, maxW - startW);
      const fromBottom = Math.max(0, maxH - startH);
      const toRight = Math.max(0, maxW - one.rect.width);
      const toBottom = Math.max(0, maxH - one.rect.height);
      const round = corner && corner !== "0px" ? ` round ${corner}` : "";
      this.follow(box, [
        { clipPath: `inset(0px ${fromRight}px ${fromBottom}px 0px${round})` },
        { clipPath: `inset(0px ${toRight}px ${toBottom}px 0px${round})` },
      ], way, { fill: "forwards" });
    }
    // Where it was may still be in the page, fading: it is not there any more either.
    const hidden = [one.el, ...(was !== one.el && was.isConnected ? [was] : [])]
      .map((el) => this.follow(el, [{ opacity: 0 }, { opacity: 0 }], way, { fill: "forwards" }));
    // Both at once: one frame with the two of them, or with neither, is a flash.
    const arrive = () => { for (const each of hidden) { this.running.delete(each); each.cancel(); } discard(box); };
    this.undo.push(arrive);
    going.finished.then(arrive, () => {});
  }
}

const mid = (rect: DOMRect) => ({ x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 });
const size = (rect: DOMRect, by = { w: 0, h: 0 }) => ({ width: `${rect.width + by.w}px`, height: `${rect.height + by.h}px` });

/** Plans a GPU `clip-path: inset(...)` resize for empty borderless positioned
 *  elements (e.g. `.chosen`, `.searchField`). Returns null for bordered frames
 *  or containers with children so 1px borders and child flow stay pixel-exact. */
function planClipResize(el: HTMLElement, rect: DOMRect, way: Way): ClipResizePlan | null {
  if (el.childElementCount > 0) return null;
  const cs = getComputedStyle(el);
  if (cs.position !== "absolute" && cs.position !== "fixed") return null;
  if ((parseFloat(cs.borderTopWidth) || 0) > 0
    || (parseFloat(cs.borderRightWidth) || 0) > 0
    || (parseFloat(cs.borderBottomWidth) || 0) > 0
    || (parseFloat(cs.borderLeftWidth) || 0) > 0) {
    return null;
  }
  const startW = Math.max(0, rect.width + way.w);
  const startH = Math.max(0, rect.height + way.h);
  const maxW = Math.max(rect.width, startW);
  const maxH = Math.max(rect.height, startH);
  const round = cs.borderRadius && cs.borderRadius !== "0px" ? ` round ${cs.borderRadius}` : "";
  return {
    maxW,
    maxH,
    fromRight: Math.max(0, maxW - startW),
    fromBottom: Math.max(0, maxH - startH),
    toRight: Math.max(0, maxW - rect.width),
    toBottom: Math.max(0, maxH - rect.height),
    round,
  };
}

/** Ensures intermediate off-screen `[data-flip]` parents between `node` and
 *  `ancestor` exist in `seen` when a formerly-visible element flies into them. */
function materializeUnseenParent(node: HTMLElement, ancestor: Seen, seen: Map<string, Seen>): Seen {
  const chain: HTMLElement[] = [];
  for (let cur = node.parentElement; cur && cur !== ancestor.el; cur = cur.parentElement) {
    if (cur.hasAttribute("data-flip")) chain.push(cur);
  }
  let parent = ancestor;
  for (let i = chain.length - 1; i >= 0; i -= 1) {
    const el = chain[i];
    const key = el.getAttribute("data-flip")!;
    let existing = seen.get(key);
    if (!existing) {
      existing = {
        key, el, rect: ancestor.rect, within: parent, unseen: true,
        inView: ancestor.inView, shown: false, opacity: 1, markStyle: null,
        host: el.parentElement?.className ?? "",
      };
      seen.set(key, existing);
    }
    parent = existing;
  }
  return parent;
}

/** Fast direct-child check for `[data-flip-point]` before falling back to querySelector. */
function findPoint(el: HTMLElement): HTMLElement | null {
  for (let child = el.firstElementChild as HTMLElement | null; child; child = child.nextElementSibling as HTMLElement | null) {
    if (child.hasAttribute("data-flip-point")) return child;
  }
  return el.querySelector<HTMLElement>("[data-flip-point]");
}

/** The leaf dot/ring element inside a row's `[data-flip-point]` slot. */
function findGlyph(el: HTMLElement, knownPoint?: HTMLElement | null): HTMLElement | null {
  const point = knownPoint !== undefined ? knownPoint : findPoint(el);
  if (!point) return null;
  return point.querySelector<HTMLElement>("[data-flip-glyph], [data-turning]")
    ?? (point.firstElementChild?.firstElementChild as HTMLElement | null)
    ?? point;
}

/** Captures visual size, radius and fill of a row mark or a square while mounted. */
function readMarkStyle(el: HTMLElement, cache: Map<string, MarkStyle | null>): MarkStyle | null {
  if (el.hasAttribute("data-flip-mark")) {
    const point = findPoint(el);
    const state = point?.getAttribute("data-marker") ?? "idle";
    const key = `row:${state}`;
    if (cache.has(key)) return cache.get(key)!;
    const glyph = findGlyph(el, point);
    if (!glyph) { cache.set(key, null); return null; }
    const cs = getComputedStyle(glyph);
    const isRing = state === "working" || glyph.getAttribute("data-flip-glyph") === "ring";
    const w = parseFloat(cs.width) || (isRing ? 12 : 8);
    const h = parseFloat(cs.height) || (isRing ? 12 : 8);
    const info: MarkStyle = { w, h, radius: w / 2, bg: (isRing ? cs.color : cs.backgroundColor) || "", isRing };
    cache.set(key, info);
    return info;
  }
  if (el.hasAttribute("data-square")) {
    const key = `sq:${el.getAttribute("data-state") ?? "idle"}:${el.hasAttribute("aria-current") ? "1" : "0"}`;
    if (cache.has(key)) return cache.get(key)!;
    const cs = getComputedStyle(el);
    const w = parseFloat(cs.width) || 11;
    const h = parseFloat(cs.height) || 11;
    const info: MarkStyle = { w, h, radius: parseFloat(cs.borderRadius) || 3, bg: cs.backgroundColor || "", isRing: false };
    cache.set(key, info);
    return info;
  }
  return null;
}

/** An element to draw in its place: itself, when it is out of the page, or a
 *  copy that takes no id from it. What it held and is `still` in the page goes its own way. */
function double(el: HTMLElement, still?: Map<string, Seen>, hideGlyph = false): HTMLElement {
  const node = el.isConnected ? el.cloneNode(true) as HTMLElement : el;
  if (node !== el) for (const one of [node, ...node.querySelectorAll("[id]")]) one.removeAttribute("id");
  if (still) for (const one of node.querySelectorAll<HTMLElement>("[data-flip]")) if (still.has(one.dataset.flip!)) one.style.visibility = "hidden";
  if (hideGlyph) {
    const glyph = findGlyph(node);
    if (glyph) glyph.style.visibility = "hidden";
  }
  return node;
}
/** Several in one box, side by side as they were in what held them: some of their styles ask which is the last. */
function together(all: Seen[], from: DOMRect, still: Map<string, Seen>, hideGlyph = false): HTMLElement {
  const box = document.createElement("div");
  box.className = all[0].host;
  for (const { el, rect } of all) {
    const part = double(el, still, hideGlyph);
    part.style.cssText += `;position:absolute;margin:0;left:${rect.left - from.left}px;top:${rect.top - from.top}px;width:${rect.width}px;height:${rect.height}px`;
    box.append(part);
  }
  return box;
}
/** All in an element but what goes there from elsewhere. */
function around(el: Element, lifted: Map<HTMLElement, "" | "host">): HTMLElement[] {
  return ([...el.children] as HTMLElement[]).flatMap((part) => lifted.get(part) === "" ? []
    : [...lifted.keys()].some((one) => part.contains(one)) ? around(part, lifted) : [part]);
}
const inset = (el: HTMLElement): number => parseFloat(getComputedStyle(el).paddingBottom) || 0;
const clip = (el: HTMLElement): void => { el.style.overflow = "clip"; el.style.overflowClipMargin = `${WIPE_MARGIN}px`; };
/** Takes a copy away, and its layer with the last one. */
function discard(box: HTMLElement): void {
  const layer = box.parentElement;
  box.remove();
  if (layer && !layer.firstElementChild) layer.remove();
}
