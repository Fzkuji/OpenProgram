import { onReconnected } from "@/lib/net/ws/change-bus";
import { wsFire } from "@/lib/net/ws/ws-request";

/** Views of each application this window shows. */
const views = new Map<string, number>();
let telling = false;

/** The Worker keeps processes ready for the applications a window shows, so
 *  it is told all of them: on each change and each time the socket opens. */
function tell(): void {
  if (telling) return;
  telling = true;
  // A view that replaces another of the same application is no change.
  queueMicrotask(() => {
    telling = false;
    wsFire("application_windows", { applications: [...views.keys()] });
  });
}

onReconnected(() => { if (views.size) tell(); });

/** A view shows `applicationId`; returns what ends it. */
export function showApplication(applicationId: string): () => void {
  const count = views.get(applicationId) ?? 0;
  views.set(applicationId, count + 1);
  if (count === 0) tell();
  return () => {
    const left = (views.get(applicationId) ?? 1) - 1;
    if (left > 0) views.set(applicationId, left);
    else {
      views.delete(applicationId);
      tell();
    }
  };
}
