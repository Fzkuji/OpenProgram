type BootstrapLocation = Pick<Location, "hash" | "pathname" | "search">;
type BootstrapHistory = Pick<History, "state" | "replaceState">;
type BootstrapFetch = (
  input: string,
  init: RequestInit,
) => Promise<Pick<Response, "status">>;
type DesktopTokenRefresh = () => Promise<unknown>;

export interface OwnerAuthBootstrapCoordinator {
  wait(): Promise<void>;
  retry(): Promise<void>;
  adoptToken(next: string): Promise<void>;
  recentlyBootstrapped(windowMs?: number): boolean;
  isDesktop(): boolean;
}

interface BootstrapDependencies {
  location: BootstrapLocation;
  history: BootstrapHistory;
  fetch: BootstrapFetch;
  refreshDesktopToken?: DesktopTokenRefresh;
  getDesktopTokenRefresh?: () => DesktopTokenRefresh | undefined;
  sleep?: (ms: number) => Promise<void>;
  retryDelaysMs?: readonly number[];
}

const OWNER_TOKEN_FRAGMENT = /^#token=([A-Za-z0-9_-]{43})$/;
// A one-time pairing code from `openprogram web pair`: redeemed for a
// long-lived device cookie instead of the per-start owner cookie.
// The code, then each other address of the same computer (`&via=`), which a
// browser does not need: it already reached this one.
const PAIRING_CODE_FRAGMENT = /^#pair=([A-Za-z0-9_-]{43})(?:&via=[A-Za-z0-9._~%-]+)*$/;
const OWNER_TOKEN_VALUE = /^[A-Za-z0-9_-]{43}$/;
const DEFAULT_DESKTOP_RETRY_DELAYS_MS: readonly number[] = [0, 150, 350, 750, 1500, 2500];
const BOOTSTRAP_FAILURE =
  "Owner authentication failed. Open a new authenticated URL and try again.";
export const PAIRING_FAILURE =
  "This pairing link has expired or was already used. Create a new one on the computer.";

function defaultSleep(ms: number): Promise<void> {
  if (ms <= 0) return Promise.resolve();
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function resolveDesktopTokenRefresh(): DesktopTokenRefresh | undefined {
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
  refreshDesktopToken,
  getDesktopTokenRefresh,
  sleep = defaultSleep,
  retryDelaysMs = DEFAULT_DESKTOP_RETRY_DELAYS_MS,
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
  let failed = false;
  let inFlight = false;
  let generation = 0;

  function desktopRefresh(): DesktopTokenRefresh | undefined {
    return refreshDesktopToken ?? getDesktopTokenRefresh?.();
  }

  async function postBootstrapToken(candidate: string): Promise<"ok" | "unauthorized" | "transient"> {
    try {
      const response = await fetch("/api/auth/bootstrap", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: candidate }),
        credentials: "same-origin",
        cache: "no-store",
        redirect: "error",
        referrerPolicy: "no-referrer",
      });
      if (response.status === 204) return "ok";
      if (response.status === 401 || response.status === 403) return "unauthorized";
      return "transient";
    } catch {
      return "transient";
    }
  }

  async function safeRefreshToken(refresh: DesktopTokenRefresh): Promise<string | null> {
    try {
      const candidate = await refresh();
      return typeof candidate === "string" && OWNER_TOKEN_VALUE.test(candidate) ? candidate : null;
    } catch {
      return null;
    }
  }

  async function bootstrapTokenWithRecovery(initialToken: string | null, myGen: number): Promise<void> {
    let rejectedToken: string | null = null;
    let currentToken: string | null = initialToken;

    if (currentToken !== null) {
      const initialOutcome = await postBootstrapToken(currentToken);
      if (myGen !== generation) return;
      if (initialOutcome === "ok") {
        bootstrappedAt = Date.now();
        return;
      }
      if (initialOutcome === "unauthorized") {
        rejectedToken = currentToken;
        currentToken = null;
      }
    }

    const refresh = desktopRefresh();
    if (!refresh) {
      throw new Error(BOOTSTRAP_FAILURE);
    }

    for (const delayMs of retryDelaysMs) {
      if (myGen !== generation) return;
      await sleep(delayMs);
      if (myGen !== generation) return;

      const refreshed = await safeRefreshToken(refresh);
      if (myGen !== generation) return;
      if (refreshed !== null && refreshed !== rejectedToken) {
        currentToken = refreshed;
      }
      if (currentToken === null || currentToken === rejectedToken) {
        continue;
      }

      const outcome = await postBootstrapToken(currentToken);
      if (myGen !== generation) return;
      if (outcome === "ok") {
        bootstrappedAt = Date.now();
        return;
      }
      if (outcome === "unauthorized") {
        rejectedToken = currentToken;
        currentToken = null;
      }
    }

    throw new Error(BOOTSTRAP_FAILURE);
  }

  function startBootstrap(forceDesktopRefresh: boolean): Promise<void> {
    const myGen = ++generation;
    failed = false;
    inFlight = true;

    const promise = (async () => {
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

      if (token === null && !forceDesktopRefresh) return;

      const requestToken = token;
      token = null;
      await bootstrapTokenWithRecovery(requestToken, myGen);
    })();

    const tracked = promise.then(
      () => {
        if (myGen === generation) {
          inFlight = false;
          failed = false;
        }
      },
      (error: unknown) => {
        if (myGen === generation) {
          inFlight = false;
          failed = true;
        }
        throw error;
      },
    );
    readyPromise = tracked;
    return tracked;
  }

  return {
    isDesktop(): boolean {
      return Boolean(desktopRefresh());
    },
    recentlyBootstrapped(windowMs = 10_000): boolean {
      return bootstrappedAt > 0 && Date.now() - bootstrappedAt < windowMs;
    },
    wait(): Promise<void> {
      if (readyPromise) return readyPromise;
      return startBootstrap(false);
    },
    retry(): Promise<void> {
      if (invalidFragment) {
        return this.wait();
      }
      if (inFlight && readyPromise) {
        return readyPromise;
      }
      if (!failed && readyPromise) {
        return readyPromise;
      }
      if (token === null && !desktopRefresh()) {
        return this.wait();
      }
      return startBootstrap(true);
    },
    adoptToken(next: string): Promise<void> {
      if (!OWNER_TOKEN_VALUE.test(next)) {
        throw new Error(BOOTSTRAP_FAILURE);
      }
      invalidFragment = false;
      failed = false;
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
        getDesktopTokenRefresh: resolveDesktopTokenRefresh,
      });
if (browserCoordinator) void browserCoordinator.wait().catch(() => {});

/** Resolve only after the browser has exchanged any fragment token for its cookie. */
export function waitForOwnerAuthBootstrap(): Promise<void> {
  return browserCoordinator?.wait() ?? Promise.resolve();
}

/** Retry Desktop owner authentication by requesting a fresh token via IPC. */
export function retryOwnerAuthBootstrap(): Promise<void> {
  return browserCoordinator?.retry() ?? Promise.resolve();
}

/** Whether the page is running inside the Desktop shell with owner-token IPC refresh. */
export function isDesktopOwnerAuth(): boolean {
  return browserCoordinator?.isDesktop() ?? Boolean(resolveDesktopTokenRefresh());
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

/** Sign in anew when an answer brings a new owner token: this computer has left its list of devices, and what was
 *  open with the old one ends in a moment. */
export function adoptRenewedToken(answer: { token?: string } | null | undefined): void {
  if (answer?.token) void adoptOwnerAuthToken(answer.token).catch(() => {});
}
