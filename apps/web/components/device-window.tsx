"use client";

import { startTransition, Suspense, useEffect, useState, type ComponentType, type ReactNode } from "react";
import { useTouchPhone } from "@/lib/layout/phone";

type Shell = ComponentType<{ children: ReactNode }>;

const RETRY_MS = 2_000;

/** Whether this page's server answers. */
const answers = () => fetch("/healthz", { cache: "no-store" }).then((reply) => reply.status < 500, () => false);

/** The window of this device. A phone turned on its side has room for the
 *  desktop's: the one shown stays until the other's code is there. The bundler
 *  never reads a file again that it failed to read, so the other's code is
 *  asked for only once the server answers. */
export function DeviceWindow({ desktop, phone, empty, children }: {
  desktop: () => Promise<Shell>;
  phone: () => Promise<Shell>;
  empty: ReactNode;
  children: ReactNode;
}) {
  const wanted = useTouchPhone() ? phone : desktop;
  const [shown, setShown] = useState<{ read: typeof wanted; Shell: Shell } | null>(null);
  const [failure, setFailure] = useState<{ cause: unknown } | null>(null);
  const first = !shown;
  const missing = shown?.read !== wanted;
  useEffect(() => {
    if (!missing) return;
    let left = false;
    void (async () => {
      while (!first && !await answers()) {
        await new Promise((again) => setTimeout(again, RETRY_MS));
        if (left) return;
      }
      if (left) return;
      try {
        const Shell = await wanted();
        if (!left) startTransition(() => setShown({ read: wanted, Shell }));
      } catch (cause) {
        if (first && !left) setFailure({ cause });
      }
    })();
    return () => { left = true; };
  }, [wanted, missing, first]);
  // With no window to keep, the page says that it could not load.
  if (failure && !shown) throw failure.cause;
  return <Suspense fallback={empty}>{shown ? <shown.Shell>{children}</shown.Shell> : empty}</Suspense>;
}
