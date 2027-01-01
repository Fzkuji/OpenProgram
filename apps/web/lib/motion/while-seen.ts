/**
 * Endless motion: what moves for as long as work goes on (a spinner, the
 * light over a running label, the orbit round a running step, the light on
 * the running conversation's sidebar row).
 *
 * Each drawn frame costs the window the same whatever moves in it, so all
 * such motion shares one grid of thirty steps a second, counted from the
 * page's beginning: marks that move together are drawn together. The
 * compositor makes the steps (a timer would cost the page a frame's work
 * each time, more the longer the page), which holds for `transform` and
 * `opacity` only; `Frame` allows nothing else.
 *
 * A mark moves only while somebody can see it: on screen, in a window that
 * shows. Otherwise its motion is paused and costs nothing. It has its motion
 * from the moment it is put in the page (register it in a layout effect), so
 * its first style already has it: an animation added to, or taken from, an
 * element that has been laid out gives it a transform or an opacity it did
 * not have, and the page lays it out again, at the next read of a size if
 * not before. A pause or a restart only changes the value. With
 * `prefers-reduced-motion` a mark has no motion and stands as its CSS has it.
 *
 * The steps are the effect's own timing (`steps(n)`): between two steps its
 * progress stays the same, and the page restyles a mark only when it moves.
 * Steps written into the keyframes leave the progress running, and every
 * frame the page draws for something else restyles each mark with it.
 *
 * A mark under a CSS mask is drawn aside and then put in place, every frame,
 * which costs three times a plain one: cut it with `overflow`, not a mask.
 */
export const STEPS_A_SECOND = 30;

export type Frame = { transform: string } | { opacity: number; offset: number };

export interface Motion {
  target: Element;
  /** Fade generated text directly where the browser supports it. */
  pseudoElement?: "::before";
  keyframes: Frame[];
  /** Steps of one round; the round lasts as many thirtieths of a second. */
  steps: number;
}

/** A whole turn. */
export const TURN: Frame[] = [{ transform: "rotate(0deg)" }, { transform: "rotate(360deg)" }];

/** An opacity that takes, at each step of the round, what `at` says for the
 *  middle of that step (0 to 1). A step's progress is where it begins, so it
 *  lands on its own keyframe. */
export function fade(steps: number, at: (moment: number) => number): Frame[] {
  return Array.from({ length: steps + 1 }, (_, step) => ({
    opacity: +at(((step % steps) + 0.5) / steps).toFixed(3), offset: step / steps,
  }));
}

const onScreen = new Set<Element>(), motions = new Map<Element, () => Motion[]>(), moving = new Map<Element, Animation[]>(), deferred = new Set<Element>();
let deferredFrame = 0, reduced: MediaQueryList | undefined;

/** Resolving a pseudo-element can read layout. Resolve all of a mark's
 *  targets before any animation or CSS change invalidates the next read. */
function prepare({ target, pseudoElement, keyframes, steps }: Motion): () => Animation {
  const timing = {
    duration: (steps * 1000) / STEPS_A_SECOND, iterations: Infinity, easing: `steps(${steps})`,
  };
  let effect: KeyframeEffect | undefined;
  if (pseudoElement && typeof KeyframeEffect === "function" && typeof Animation === "function") {
    try {
      const candidate = new KeyframeEffect(target, keyframes as Keyframe[], { ...timing, pseudoElement });
      // Unsupported options may be silently ignored.
      if (candidate.pseudoElement === pseudoElement) effect = candidate;
    } catch { /* The clipping box can still fade. */ }
  }
  return () => {
    if (effect) {
      try {
        const animation = new Animation(effect);
        target.toggleAttribute("data-motion-before", true);
        return animation;
      } catch { /* The constructor is not available on every host. */ }
    }
    if (pseudoElement) target.toggleAttribute("data-motion-before", false);
    return target.animate(keyframes as Keyframe[], timing);
  };
}

function sync(mark: Element, animations: Animation[]) {
  const seen = onScreen.has(mark) && document.visibilityState !== "hidden";
  for (const a of animations) {
    // A start time on the grid runs it from where every mark is.
    if (seen) { if (a.startTime !== 0) a.startTime = 0; }
    else if (a.playState !== "paused") a.pause();
  }
}

function flushDeferred() {
  deferredFrame = 0;
  const due = [...deferred];
  deferred.clear();
  const ready: Array<[Element, Array<() => Animation>]> = [];
  for (const m of due) {
    if (motions.has(m) && !reduced?.matches && !moving.has(m)) ready.push([m, motions.get(m)!().map(prepare)]);
  }
  for (const [m, starters] of ready) {
    const a = starters.map((s) => s());
    moving.set(m, a);
    sync(m, a);
  }
}

/** Move `mark`, pause it, or take its motion away, as things are now. */
function settle(mark: Element) {
  let now = moving.get(mark);
  if (!motions.has(mark) || reduced?.matches) {
    deferred.delete(mark);
    if (!deferred.size && deferredFrame) { cancelAnimationFrame(deferredFrame); deferredFrame = 0; }
    for (const a of now ?? []) a.cancel();
    moving.delete(mark);
    return;
  }
  if (!now) {
    const spec = motions.get(mark)!();
    if (spec.some((m) => m.pseudoElement) && typeof requestAnimationFrame === "function") {
      deferred.add(mark);
      if (!deferredFrame) deferredFrame = requestAnimationFrame(flushDeferred);
      return;
    }
    now = spec.map(prepare).map((s) => s());
    moving.set(mark, now);
  }
  sync(mark, now);
}

function listen() {
  if (reduced || typeof window.matchMedia !== "function") return;
  const settleAll = () => motions.forEach((_, mark) => settle(mark));
  reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
  reduced.addEventListener?.("change", settleAll);
  document.addEventListener("visibilitychange", settleAll);
}

/** Runs the motion of `mark` whenever the mark can be seen; the answer ends
 *  it. Until the first report the mark counts as seen: it is put in the page
 *  where it is meant to be seen. Where the page cannot tell what is seen or
 *  cannot animate, the mark stands still. */
export function moveWhileSeen(mark: Element, motion: () => Motion[]): () => void {
  if (typeof IntersectionObserver === "undefined" || typeof mark.animate !== "function") return () => {};
  listen();
  motions.set(mark, motion);
  onScreen.add(mark);
  settle(mark);
  const observer = new IntersectionObserver((entries) => {
    if (entries.at(-1)?.isIntersecting) onScreen.add(mark);
    else onScreen.delete(mark);
    settle(mark);
  });
  observer.observe(mark);
  return () => {
    observer.disconnect();
    onScreen.delete(mark);
    motions.delete(mark);
    settle(mark);
  };
}
