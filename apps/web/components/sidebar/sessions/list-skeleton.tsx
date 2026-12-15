import styles from "../sidebar.module.css";

/** Title widths of the placeholder rows, uneven as real titles are. */
const WIDTHS = ["74%", "58%", "82%", "64%", "48%", "70%"];

/** Rows standing in for the conversation list until the server's list has
 *  come (the store's sessionsListed): the sidebar keeps its shape, and a
 *  list still loading does not read "No conversations yet". */
export function ListSkeleton() {
  return (
    <div className={styles.listSkeleton} aria-hidden="true">
      {WIDTHS.map((width) => (
        <div key={width} className={styles.skeletonRow}>
          <span className={styles.skeletonBar} style={{ width }} />
        </div>
      ))}
    </div>
  );
}
