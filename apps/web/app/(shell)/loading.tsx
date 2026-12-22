import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import styles from "./shell-loading.module.css";

/**
 * Suspense fallback for every (shell) route without its own loading.tsx,
 * shown only while a route's chunk is still on its way. Matches the center
 * card's `--bg-primary` surface and stays completely blank on fast prefetched
 * loads (`warmRoutes` in components/app-shell.tsx), revealing calm token-bound
 * skeleton rows via `<DelayedLoading>` only if a chunk stalls past 250ms.
 */
export default function ShellLoading() {
  return (
    <div className={styles.wrap} data-route-pending="">
      <DelayedLoading delayMs={250} className="p-6" />
    </div>
  );
}
