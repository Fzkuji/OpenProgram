"use client";

/**
 * The "Thinking…" status shown while a reply has not started: the row of a
 * running tool group (execution-strip.tsx) with its shimmering label, or,
 * with the code rain style on, the green label raining in like a new
 * message (components/chat/welcome/code-rain-style.tsx). It has nothing to
 * open yet, so it is no button and has no ›; the row that can open comes
 * with the reply's first thinking or tool call. The spinning activity mark
 * lives on the chat's sidebar row instead.
 */
import { Loader2 } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { CodeRainText, useCodeRainStyle } from "../../welcome/code-rain-style";
import { ShimmerText } from "./shimmer-text";

export function ThinkingStatus({ label }: { label?: string } = {}) {
  const { text } = useTranslation();
  const codeRain = useCodeRainStyle();
  const display = label ?? text("Thinking…", "思考中…");
  return (
    <span className="tl-toggle is-static thinking-status">
      {codeRain
        ? <CodeRainText className="tl-label" text={display} />
        : <ShimmerText className="tl-label" text={display} />}
    </span>
  );
}

/** Claude Code-style centred hairline divider for in-progress operations
 *  (e.g. "Compacting context…"), matching CompactionCard's geometry so
 *  settling into the finished divider never jumps. */
export function OperationDivider({ label }: { label: string }) {
  const codeRain = useCodeRainStyle();
  return (
    <div className="compaction-card-bar compaction-live-bar" role="status" aria-live="polite">
      <span className="compaction-card-rule compaction-live-rule" aria-hidden="true" />
      <span className="compaction-card-content">
        <Loader2 size={12} className="compaction-live-spinner" aria-hidden="true" />
        {codeRain
          ? <CodeRainText className="compaction-live-label" text={label} />
          : <ShimmerText className="compaction-live-label" text={label} />}
      </span>
      <span className="compaction-card-rule compaction-live-rule" aria-hidden="true" />
    </div>
  );
}
