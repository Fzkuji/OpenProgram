import { useEffect, useState } from "react";

import { onStartupReady, startupReady } from "@/lib/net/startup-ready";

/** Whether the first screen has its content (`startup-ready.ts`), for a read
 *  that shows nothing there. */
export function useStartupReady(): boolean {
  const [ready, setReady] = useState(startupReady);
  useEffect(() => onStartupReady(() => setReady(true)), []);
  return ready;
}
