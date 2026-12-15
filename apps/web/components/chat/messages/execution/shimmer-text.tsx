import type { CSSProperties } from "react";

/** Spaces between the copies the light passes through: enough that the
 *  steps of their opacities cannot be told from one moving gradient. */
const SPACES = 12;

/** One copy's place across the label, 0 to 1, and its part of the cycle: the
 *  light's peak reaches it at 15% + 50% of its place, and its opacity rises
 *  and falls over 15% each side. All copies keep one cycle, with the
 *  difference in the easing: a page with an `animationiteration` listener
 *  (React's) is woken at each cycle's end, and 13 separate delays kept the
 *  main thread at 70 style passes a second. */
const COPIES = Array.from({ length: SPACES + 1 }, (_, i) => {
  const at = i / SPACES;
  const peak = 15 + 50 * at;
  const stop = (value: number, percent: number) => `${value} ${+percent.toFixed(2)}%`;
  return {
    "--at": +at.toFixed(4),
    "--pass": `linear(0, ${stop(0, peak - 15)}, ${stop(1, peak)}, ${stop(0, peak + 15)}, 0)`,
  } as CSSProperties;
});

/**
 * A label with light passing over it, left to right, while its work runs.
 * The text itself is still and muted. Over it lie copies in the bright
 * colour, each masked to its own short stretch, and each fades in and out as
 * the light reaches it (.tl-label-shimmer in
 * app/styles/chat/execution/execution-strip.css): opacity alone changes, so
 * the compositor runs it without the main thread. The copies are generated
 * content, out of the label's text, its selection and the accessibility tree.
 */
export function ShimmerText({ className, text }: { className: string; text: string }) {
  return (
    <span className={className + " tl-label-shimmer"}>
      {text}
      <span className="tl-shimmer-light" aria-hidden="true">
        {COPIES.map((style, i) => <i key={i} style={style} data-text={text} />)}
      </span>
    </span>
  );
}
