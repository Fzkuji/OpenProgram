/** Tiny coloured pill rendering an item or count badge by state. */
import { useTranslation } from "@/lib/i18n";
import { STATE_COLOR, type StateName } from "./types";

export function StateBadge(props: { state: StateName; count?: number }) {
  const { text } = useTranslation();
  const { state, count } = props;
  const c = STATE_COLOR[state];
  const labels: Record<StateName, string> = {
    full: text("full", "完整"),
    aged: text("aged", "衰减"),
    cleared: text("cleared", "已清理"),
    summarized: text("summarized", "已摘要"),
    summary: text("summary", "摘要"),
  };
  return (
    <span
      style={{
        background: c.bg,
        color: c.fg,
        padding: "1px 6px",
        borderRadius: "var(--radius-2xs)",
        fontSize: "var(--right-panel-meta-size, var(--fs-2xs))",
        whiteSpace: "nowrap",
      }}
    >
      {labels[state] ?? state}{count !== undefined ? ` ${count}` : ""}
    </span>
  );
}
