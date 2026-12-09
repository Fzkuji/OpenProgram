/**
 * Loads the programs' favorites and folders into the functions store.
 * The WS `functions_list` handler (use-ws.ts) calls it.
 */

import { jsonFetch } from "@/lib/net/fetch-client";
import { sharedRead } from "@/lib/net/shared-get";
import type { FunctionsMeta } from "@/lib/types";
import { runtimeState } from "../state";

export async function loadProgramsMeta(): Promise<void> {
  const { useFunctions } = await import("@/lib/abilities/functions-store");
  // A pin or unpin made while this read is in flight is newer than the
  // answer: keep it rather than overwrite it with what the server had.
  const before = useFunctions.getState().meta;
  let meta: FunctionsMeta;
  try {
    meta = (await sharedRead("/api/programs/meta", () => jsonFetch<FunctionsMeta>("/api/programs/meta"))) || { favorites: [], folders: {} };
  } catch {
    // A failed read changes nothing: the store and runtimeState keep the
    // same last-known meta, so the sidebar's pins do not blink away.
    return;
  }
  if (useFunctions.getState().meta !== before) return;
  runtimeState.programsMeta = { ...meta };
  useFunctions.getState().setMeta(meta);
}
