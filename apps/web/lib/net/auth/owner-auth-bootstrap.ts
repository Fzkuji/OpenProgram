type BootstrapLocation = Pick<Location, "hash" | "pathname" | "search">;
type BootstrapHistory = Pick<History, "state" | "replaceState">;
type BootstrapFetch = (
  input: string,
  init: RequestInit,
) => Promise<Pick<Response, "status">>;

export interface OwnerAuthBootstrapCoordinator {
  wait(): Promise<void>;
  adoptToken(next: string): Promise<void>;
  recentlyBootstrapped(windowMs?: number): boolean;
}

interface BootstrapDependencies {
  location: BootstrapLocation;
  history: BootstrapHistory;
  fetch: BootstrapFetch;
}

const OWNER_TOKEN_FRAGMENT = /^#token=([A-Za-z0-9_-]{43})$/;
// A one-time pairing code from `openprogram web pair`: redeemed for a
// long-lived device cookie instead of the per-start owner cookie.
// The code, then each other address of the same computer (`&via=`), which a
// browser does not need: it already reached this one.
const PAIRING_CODE_FRAGMENT = /^#pair=([A-Za-z0-9_-]{43})(?:&via=[A-Za-z0-9._~%-]+)*$/;
const OWNER_TOKEN_VALUE = /^[A-Za-z0-9_-]{43}$/;
const BOOTSTRAP_FAILURE =
  "Owner authentication failed. Open a new authenticated URL and try again.";
export const PAIRING_FAILURE =
  "This pairing link has expired or was already used. Create a new one on the computer.";

function fragmentContainsToken(hash: string): boolean {
  if (!hash.startsWith("#")) return false;
  const params = new URLSearchParams(hash.slice(1));
  return params.has("token") || params.has("pair");
}

/**
 * Prepare the browser's one-time owner credential and provide a shared gate.
 *
 * Preparation is intentionally synchronous: if a token parameter is present,
 * the fragment is removed from the address bar and history before `wait()` can
 * issue the bootstrap request. The token remains only in this closure until
 * that one request settles; it is never written to Web Storage or a URL.
 */
export function createOwnerAuthBootstrapCoordinator({
  location,
  history,
  fetch,
}: BootstrapDependencies): OwnerAuthBootstrapCoordinator {
  const fragment = location.hash;
  const hasToken = fragmentContainsToken(fragment);
  let token: string | null = null;
  let pairingCode: string | null = null;
  let invalidFragment = false;

  if (hasToken) {
    history.replaceState(history.state, "", `${location.pathname}${location.search}`);
    const match = OWNER_TOKEN_FRAGMENT.exec(fragment);
    const pairing = PAIRING_CODE_FRAGMENT.exec(fragment);
    if (match) token = match[1];
    else if (pairing) pairingCode = pairing[1];
    else invalidFragment = true;
  }

  let readyPromise: Promise<void> | null = null;
  let bootstrappedAt = 0;

  return {
    recentlyBootstrapped(windowMs = 10_000): boolean {
      return bootstrappedAt > 0 && Date.now() - bootstrappedAt < windowMs;
    },
    wait(): Promise<void> {
      if (readyPromise) return readyPromise;

      readyPromise = (async () => {
        if (invalidFragment) {
          throw new Error("Invalid owner authentication URL.");
        }
        if (pairingCode !== null) {
          const code = pairingCode;
          pairingCode = null;
          let status = 0;
          try {
            const response = await fetch("/api/auth/pair", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ code }),
              credentials: "same-origin",
              cache: "no-store",
              redirect: "error",
              referrerPolicy: "no-referrer",
            });
            status = response.status;
          } catch {
            status = 0;
          }
          if (status === 204) {
            bootstrappedAt = Date.now();
            return;
          }
          // An old link opened again on a device that is already paired:
          // its cookie still signs it in, so there is nothing to report.
          try {
            const session = await fetch("/api/auth/session", {
              method: "GET",
              credentials: "same-origin",
              cache: "no-store",
              redirect: "error",
              referrerPolicy: "no-referrer",
            });
            if (session.status === 204) return;
          } catch {
            // Fall through to the pairing failure.
          }
          throw new Error(PAIRING_FAILURE);
        }
        if (token === null) return;

        const requestToken = token;
        try {
          const response = await fetch("/api/auth/bootstrap", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token: requestToken }),
            credentials: "same-origin",
            cache: "no-store",
            redirect: "error",
            referrerPolicy: "no-referrer",
          });
          if (response.status !== 204) throw new Error(BOOTSTRAP_FAILURE);
          bootstrappedAt = Date.now();
        } catch {
          throw new Error(BOOTSTRAP_FAILURE);
        } finally {
          token = null;
        }
      })();

      return readyPromise;
    },
    adoptToken(next: string): Promise<void> {
      if (!OWNER_TOKEN_VALUE.test(next)) {
        throw new Error(BOOTSTRAP_FAILURE);
      }
      invalidFragment = false;
      token = next;
      readyPromise = null;
      return this.wait();
    },
  };
}

const browserCoordinator =
  typeof window === "undefined"
    ? null
    : createOwnerAuthBootstrapCoordinator({
        location: window.location,
        history: window.history,
        fetch: window.fetch.bind(window),
      });
if (browserCoordinator) void browserCoordinator.wait().catch(() => {});

/** Resolve only after the browser has exchanged any fragment token for its cookie. */
export function waitForOwnerAuthBootstrap(): Promise<void> {
  return browserCoordinator?.wait() ?? Promise.resolve();
}

/** Whether this page exchanged a fragment token or pairing code for an auth cookie moments ago. */
export function ownerAuthJustBootstrapped(windowMs = 10_000): boolean {
  return browserCoordinator?.recentlyBootstrapped(windowMs) ?? false;
}

/** Exchange a fresh in-memory owner token for a new cookie after credential rotation. */
export function adoptOwnerAuthToken(next: string): Promise<void> {
  if (!browserCoordinator) return Promise.resolve();
  return browserCoordinator.adoptToken(next);
}
