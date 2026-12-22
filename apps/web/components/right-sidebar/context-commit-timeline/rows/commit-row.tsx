/** One row per commit. Closed = plain bordered strip; open = same
 *  strip in bg-hover tint, with a roll-down popout below (grid-rows
 *  0fr↔1fr transition smoothly pushes following rows). */
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { useTranslation } from "@/lib/i18n";
import styles from "../styles.module.css";
import { CommitMetaContent } from "../commit-meta";
import { ItemList } from "./item-list";
import type { CommitDetail, CommitMeta } from "../types";
import { activateOnKey } from "@/lib/utils";

export function CommitRow(props: {
  meta: CommitMeta;
  switcher?: React.ReactNode;
  open: boolean;
  detail?: CommitDetail;
  onToggle: () => void;
}) {
  const { text } = useTranslation();
  const { meta, switcher, open, detail, onToggle } = props;
  const counts = meta.state_counts || {};
  return (
    <div style={{ borderBottom: "1px solid var(--border)" }}>
      <div
        onClick={onToggle}
        role="button"
        tabIndex={0}
        aria-expanded={open}
        onKeyDown={activateOnKey(onToggle)}
        style={{
          padding: "8px 10px",
          cursor: "pointer",
          display: "flex",
          flexDirection: "column",
          gap: 3,
          background: open ? "var(--bg-hover)" : "transparent",
          transition: "background 0.15s",
        }}
      >
        <CommitMetaContent meta={meta} counts={counts} switcher={switcher} />
      </div>
      <MotionDrawer open={open}>
        <div className={styles.popout}>
          {/* Nothing until the items arrive; a read that failed is asked again. */}
          {detail?.items && (
            <ItemList items={detail.items} />
          )}
          {detail && detail.items && detail.items.length === 0 && !detail.error && (
            <div className={styles.empty}>{text("(empty)", "（空）")}</div>
          )}
        </div>
      </MotionDrawer>
    </div>
  );
}
