/** A window reads again when the Worker says something changed, not on a
 *  timer. The Worker sends `{type: "changed", topic, keys}` frames
 *  (openprogram/host/_platform/changes.py); `keys` names what changed (a
 *  conversation, a job) or is null for "anything under this topic". Every
 *  topic counts as changed once the socket reconnects, since frames sent
 *  while it was down are lost. A hidden window holds a change and reads once
 *  it shows again. */
import { useEffect, useRef } from "react";
import { onChanged, type Handler } from "@/lib/net/ws/change-bus";

export { dispatchChanged, dispatchMissed, dispatchOpened, dispatchReconnected, onChanged, onMissedEverything, onReconnected } from "@/lib/net/ws/change-bus";

function hidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

/** Run `refresh` when any of `topics` changes for one of `keys` (or for
 *  anything when `keys` is omitted). It gets the keys that changed, or null
 *  for anything. While the window is hidden or a refresh is running they are
 *  gathered, and one `refresh` follows. */
export function useChanged(
  topics: string | readonly string[],
  refresh: (changed: readonly string[] | null) => unknown,
  keys?: readonly string[] | null,
): void {
  const latest = useRef({ refresh, keys });
  latest.current = { refresh, keys };
  const topicList = (typeof topics === "string" ? [topics] : [...topics]).join("\n");
  useEffect(() => {
    // What changed and was not read since: some keys, or null for anything.
    let changed: ReadonlySet<string> | null = new Set();
    let running = false;
    let disposed = false;
    const run = async () => {
      if (disposed || running || hidden() || changed?.size === 0) return;
      running = true;
      const told = changed && [...changed];
      changed = new Set();
      try {
        await latest.current.refresh(told);
      } catch {
        /* the next change reads again */
      }
      running = false;
      void run();
    };
    const onChange: Handler = told => {
      const { keys: wanted } = latest.current;
      const mine = wanted && told ? told.filter(key => wanted.includes(key)) : told;
      changed = mine && changed && new Set([...changed, ...mine]);
      void run();
    };
    const offs = topicList.split("\n").map(topic => onChanged(topic, onChange));
    const onVisible = () => { void run(); };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      disposed = true;
      offs.forEach(off => off());
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [topicList]);
}
