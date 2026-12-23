/** Tiny coloured pill rendering an item or count badge by state. */
import { useTranslation } from "@/lib/i18n";
import { STATE_COLOR, type CommitItem, type StateName } from "./types";

export function StateBadge(props: { state: CommitItem["state"]; count?: number }) {
  const { text } = useTranslation();
  const { state, count } = props;
  const known = state in STATE_COLOR ? (state as StateName) : null;
  const c = STATE_COLOR[known ?? "full"];
  const labels: Record<StateName, string> = {
    full: text("full", "完整"),
    aged: text("aged", "衰减"),
    cleared: text("cleared", "已清理"),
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
      {known ? labels[known] : state}{count !== undefined ? ` ${count}` : ""}
    </span>
  );
}
