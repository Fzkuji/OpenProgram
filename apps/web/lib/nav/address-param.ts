import { useSyncExternalStore } from "react";

const never = () => () => {};

/** What the link that opened the page asks for in its address (`?show=behavior`);
 *  null in the exported page, which is drawn without a browser. */
export function useAddressParam(name: string): string | null {
  return useSyncExternalStore(never, () => new URLSearchParams(window.location.search).get(name), () => null);
}

/** The page did what the address asked for: a reload does not do it again. */
export function dropAddressParam(name: string): void {
  const url = new URL(window.location.href);
  url.searchParams.delete(name);
  window.history.replaceState(window.history.state, "", url);
}
