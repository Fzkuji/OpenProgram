import { adoptOwnerAuthToken } from "./owner-auth-bootstrap.ts";

let inFlightRecovery: Promise<boolean> | null = null;

function desktopRefreshFn(): (() => Promise<unknown>) | undefined {
  if (typeof window === "undefined") return undefined;
  const desktop = window.openprogramDesktop as
    | (typeof window.openprogramDesktop & { auth?: { refreshOwnerToken?: () => Promise<unknown> } })
    | undefined;
  if (typeof desktop?.refreshOwnerAuth === "function") {
    return () => desktop.refreshOwnerAuth!();
  }
  if (typeof desktop?.auth?.refreshOwnerToken === "function") {
    return () => desktop.auth!.refreshOwnerToken!();
  }
  return undefined;
}

/** Refresh the owner cookie after worker credential rotation. Desktop-only. */
export function recoverOwnerAuth(): Promise<boolean> {
  if (inFlightRecovery) return inFlightRecovery;
  const refresh = desktopRefreshFn();
  if (!refresh) return Promise.resolve(false);

  inFlightRecovery = (async () => {
    let token: unknown;
    try {
      token = await refresh();
    } catch {
      return false;
    }
    if (typeof token !== "string") return false;
    try {
      await adoptOwnerAuthToken(token);
      return true;
    } catch {
      return false;
    }
  })().finally(() => {
    inFlightRecovery = null;
  });
  return inFlightRecovery;
}
