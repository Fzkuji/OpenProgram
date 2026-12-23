import styles from "../sidebar.module.css";

/** Title widths of the placeholder rows, uneven as real titles are. */
const WIDTHS = ["74%", "58%", "82%", "64%", "48%", "70%"];

/** Rows standing in for the conversation list until the server's list has
 *  come (the store's sessionsListed): the sidebar keeps its shape, and a
 *  list still loading does not read "No conversations yet". They pulse only
 *  with `loading`: the rows at the list's end are there for as long as there
 *  are older chats, mostly out of view with nothing being read. */
export function ListSkeleton({ rows = WIDTHS.length, loading = true }: { rows?: number; loading?: boolean }) {
  return (
    <div className="flex flex-col gap-px" aria-hidden="true">
      {WIDTHS.slice(0, rows).map((width) => (
        <div key={width} className="flex items-center h-(--ui-list-h) px-2 py-1.5">
          <span className={styles.skeletonBar} data-pulse={loading ? "" : undefined} style={{ width }} />
        </div>
      ))}
    </div>
  );
}
