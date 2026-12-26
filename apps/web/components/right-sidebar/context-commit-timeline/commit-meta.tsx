/** The lines shown on the closed row of a request: the round and when it was
 *  sent, and the model. Once its items are read, how many there are, their
 *  size, and a badge for each state they are in. Used by CommitRow.
 *
 *  When the row belongs to a group, the caller passes a switcher element
 *  which is rendered next to the round. */
import { useTranslation } from "@/lib/i18n";
import { agoText, countText } from "@/lib/i18n/format";
import type { CommitItem, CommitMeta as Meta } from "./types";
import { countStates } from "./utils";
import { StateBadge } from "./state-badge";

export function CommitMetaContent(props: {
  meta: Meta;
  items?: CommitItem[];
  switcher?: React.ReactNode;
}) {
  const { text } = useTranslation();
  const { meta, items, switcher } = props;
  const tokens = items?.reduce((sum, item) => sum + item.tokens, 0) ?? 0;
  return (
    <>
      <div style={{ display: "flex", justifyContent: "space-between", gap: 6 }}>
        <span style={{ color: "var(--text-bright)" }}>
          {text(`Round ${meta.round} of ${meta.rounds}`, `第 ${meta.round} 轮，共 ${meta.rounds} 轮`)}
          {switcher}
        </span>
        <span style={{ color: "var(--text-muted)", fontSize: "var(--right-panel-meta-size, var(--fs-sm))" }}>{agoText(text, meta.created_at)}</span>
      </div>
      <div style={{ display: "flex", justifyContent: "space-between", gap: 6, color: "var(--text-muted)", fontSize: "var(--right-panel-meta-size, var(--fs-sm))" }}>
        <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{meta.model}</span>
        {items && (
          <span style={{ whiteSpace: "nowrap" }}>{countText(text, tokens)} {text("tok", "词元")} · {text(`${items.length} items`, `${items.length} 项`)}</span>
        )}
      </div>
      {items && items.length > 0 && (
        <div style={{ display: "flex", gap: 4, flexWrap: "wrap", marginTop: 2 }}>
          {[...countStates(items)].map(([state, count]) => (
            <StateBadge key={state} state={state} count={count} />
          ))}
        </div>
      )}
    </>
  );
}
