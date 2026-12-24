"use client";

/**
 * Says that the disk is almost full, before messages can no longer be saved.
 * The free space is read when the app opens, when the connection returns and
 * after a reply has ended, at most every five minutes, and at once after a
 * message was refused for it. Each level is said once until it changes.
 * Renders nothing itself: the notice is an ordinary toast.
 */
import { useEffect } from "react";

import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { useSessionStore } from "@/lib/session-store";
import { DISK_FULL_EVENT } from "@/lib/settings/disk-full";
import { STORAGE_URL } from "@/lib/settings/settings-urls";
import { diskWarning, type Disk } from "@/lib/settings/storage";

const SPACING_MS = 5 * 60_000;
const NOTICE_MS = 20_000;

export function DiskNotices() {
  const { text } = useTranslation();
  useEffect(() => {
    let said: Disk["level"] = "ok";
    let readAt = Number.NEGATIVE_INFINITY;
    let allowed = true;
    let stopped = false;
    const read = async (now = false) => {
      if (!allowed || stopped || (!now && Date.now() - readAt < SPACING_MS)) return;
      readAt = Date.now();
      try {
        const disk = await jsonFetch<Partial<Disk>>(`${STORAGE_URL}/disk`);
        if (stopped || !disk.level || disk.level === said) return;
        said = disk.level;
        const warning = diskWarning(disk, text);
        if (!warning) return;
        showToast(warning, {
          tone: disk.level === "full" ? "error" : "warn", duration: NOTICE_MS, key: "disk", uniformWidth: true,
          link: { label: text("Show what uses it", "查看占用情况"), href: "/settings/storage" },
        });
      } catch (error) {
        // Somebody who is not the owner is refused, and is not asked again.
        if (error instanceof HttpError && error.status === 403) allowed = false;
      }
    };
    void read();
    let running = Object.keys(useSessionStore.getState().runningTasks).length;
    const unsubscribe = useSessionStore.subscribe((state) => {
      const count = Object.keys(state.runningTasks).length;
      if (count < running) void read();
      running = count;
    });
    const onConnection = (event: Event) => {
      if ((event as CustomEvent<{ connected?: boolean }>).detail?.connected) void read();
    };
    const onFull = () => void read(true);
    window.addEventListener("op:browser-connection", onConnection);
    window.addEventListener(DISK_FULL_EVENT, onFull);
    return () => {
      stopped = true;
      unsubscribe();
      window.removeEventListener("op:browser-connection", onConnection);
      window.removeEventListener(DISK_FULL_EVENT, onFull);
    };
    // `text` follows the language; one reader for the page's life is enough.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return null;
}
