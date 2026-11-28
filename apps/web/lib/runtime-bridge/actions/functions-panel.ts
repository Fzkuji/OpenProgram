/**
 * Loads the programs' favorites and folders into the functions store.
 * The WS `functions_list` handler (use-ws.ts) calls it.
 */

import { jsonFetch } from "@/lib/net/fetch-client";
import { sharedRead } from "@/lib/net/shared-get";
import type { FunctionsMeta } from "@/lib/types";
import { runtimeState } from "../state";

export async function loadProgramsMeta(): Promise<void> {
  try {
    const meta = (await sharedRead("/api/programs/meta", () => jsonFetch<FunctionsMeta>("/api/programs/meta"))) || { favorites: [], folders: {} };
    runtimeState.programsMeta = { ...meta };
    const { useFunctions } = await import("@/lib/abilities/functions-store");
    useFunctions.getState().setMeta(meta);
  } catch {
    runtimeState.programsMeta = { favorites: [], folders: {} };
  }
}
