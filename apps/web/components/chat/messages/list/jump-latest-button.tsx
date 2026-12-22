"use client";

import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { ArrowDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useTranslation } from "@/lib/i18n";

const JUMP_LATEST_FADE_MS = 280;

/** Floating "Jump to latest" button shared by the main chat pane and split
 *  PeerSessionPane so both share one offset, alignment, fade and live-turn
 *  waveform indicator. */
export function JumpLatestButton({
  visible,
  isRunning,
  onJump,
  portalTarget,
}: {
  visible: boolean;
  isRunning: boolean;
  onJump: () => void;
  /** Main chat portals into `#chatView` (column, not the scroller); peer panes
   *  render inline inside `.peer-session-pane`. */
  portalTarget?: Element | null;
}) {
  const { text } = useTranslation();
  const [shown, setShown] = useState(visible);
  const [leaving, setLeaving] = useState(false);

  useEffect(() => {
    if (visible) {
      setLeaving(false);
      setShown(true);
      return;
    }
    if (!shown) return;
    setLeaving(true);
    const timer = window.setTimeout(() => {
      setShown(false);
      setLeaving(false);
    }, JUMP_LATEST_FADE_MS);
    return () => window.clearTimeout(timer);
  }, [visible, shown]);

  if (!shown) return null;

  const node = (
    <div
      className={[
        "jump-latest-anchor",
        isRunning ? "is-live" : "",
        leaving ? "is-leaving" : "",
      ].filter(Boolean).join(" ")}
    >
      <Button
        type="button"
        variant="elevated"
        size="icon-lg"
        className="jump-latest rounded-full text-primary"
        aria-label={text("Jump to latest", "跳到最新")}
        data-live={isRunning ? "" : undefined}
        onClick={onJump}
      >
        <ArrowDown className="jump-latest-arrow" aria-hidden="true" />
        {isRunning ? (
          <span className="jump-latest-live" aria-hidden="true">
            <i />
            <i />
            <i />
          </span>
        ) : null}
      </Button>
    </div>
  );

  if (portalTarget !== undefined) {
    return portalTarget ? createPortal(node, portalTarget) : null;
  }
  return node;
}
