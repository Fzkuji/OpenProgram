"use client";

import { useState } from "react";
import { setRecentsView, type RecentsView } from "@/lib/prefs/recents-view";

/** A month or a year: folded until opened, where other sections are open until folded. */
export const isOldBucketKey = (key: string) => key.startsWith("b-") || key.startsWith("c-");

/**
 * Which sections of the list are folded. Old date buckets are opened by the
 * user (kept in the view settings), by being the newest section there is,
 * or by holding the open chat; the last two can be closed for this visit.
 */
export function useSectionFolds(view: RecentsView, o: {
  anchorId: string | null;
  /** The section that opens by itself for being the newest. */
  newestOld: string | null;
  /** The section the open chat is in, when it is an old one. */
  activeOld: string | null;
  /** A section that starts folded: a computer that cannot be reached. Opened
   *  once, it stays open. */
  startsFolded?: (key: string) => boolean;
}) {
  const [closedNewest, setClosedNewest] = useState<string[]>([]);
  const [closedActive, setClosedActive] = useState<{ sessionId: string | null; keys: string[] }>({ sessionId: null, keys: [] });
  const closedActiveKeys = closedActive.sessionId === o.anchorId ? closedActive.keys : [];
  const without = (keys: string[], key: string) => (keys.includes(key) ? keys.filter((k) => k !== key) : keys);
  const withKey = (keys: string[], key: string) => (keys.includes(key) ? keys : [...keys, key]);

  const folded = (key: string): boolean => {
    if (!isOldBucketKey(key)) {
      return view.collapsedGroups.includes(key) || (!!o.startsFolded?.(key) && !view.openedOldBuckets.includes(key));
    }
    if (view.openedOldBuckets.includes(key)) return false;
    if (key === o.newestOld && !closedNewest.includes(key)) return false;
    return !(key === o.activeOld && !closedActiveKeys.includes(key));
  };
  const toggle = (key: string): void => {
    if (!isOldBucketKey(key)) {
      setRecentsView({
        collapsedGroups: folded(key) ? without(view.collapsedGroups, key) : withKey(view.collapsedGroups, key),
        ...(o.startsFolded?.(key) ? {
          openedOldBuckets: folded(key) ? withKey(view.openedOldBuckets, key) : without(view.openedOldBuckets, key),
        } : null),
      });
    } else if (folded(key)) {
      setClosedNewest((keys) => without(keys, key));
      setClosedActive((prev) => (prev.sessionId === o.anchorId && prev.keys.includes(key)
        ? { sessionId: prev.sessionId, keys: without(prev.keys, key) } : prev));
      setRecentsView({ openedOldBuckets: withKey(view.openedOldBuckets, key) });
    } else {
      if (view.openedOldBuckets.includes(key)) setRecentsView({ openedOldBuckets: without(view.openedOldBuckets, key) });
      if (key === o.newestOld) setClosedNewest((keys) => withKey(keys, key));
      if (key === o.activeOld) {
        setClosedActive((prev) => ({
          sessionId: o.anchorId, keys: withKey(prev.sessionId === o.anchorId ? prev.keys : [], key),
        }));
      }
    }
  };
  return { folded, toggle };
}
