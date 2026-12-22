import { adoptOwnerAuthToken } from "./owner-auth-bootstrap.ts";

// Spans the 20s Electron WORKER_RESTART_SETTLE_MS window with fast early probes
// so transient Worker restarts/deploys/self-updates recover seamlessly without
// premature expiry toasts, while still bounding genuine failures deterministically.
export const OWNER_AUTH_RECOVERY_DELAYS_MS: readonly number[] = [
  0, 200, 400, 750, 1250, 2000, 2500, 3000, 3000, 3500, 4000,
];
export const OWNER_AUTH_SETTLE_WINDOW_MS = 22_000;

export interface RecoverOwnerAuthOptions {
  signal?: AbortSignal;
  retryDelaysMs?: readonly number[];
  maxWaitMs?: number;
  sleep?: (ms: number, signal?: AbortSignal) => Promise<boolean>;
}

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

function defaultAbortableSleep(ms: number, signal?: AbortSignal): Promise<boolean> {
  if (signal?.aborted) return Promise.resolve(false);
  if (ms <= 0) return Promise.resolve(true);
  return new Promise((resolve) => {
    const onAbort = () => {
      clearTimeout(timer);
      resolve(false);
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve(!signal?.aborted);
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function awaitWithSignal(shared: Promise<boolean>, signal?: AbortSignal): Promise<boolean> {
  if (!signal) return shared;
  if (signal.aborted) return Promise.resolve(false);
  return new Promise((resolve) => {
    const onAbort = () => resolve(false);
    signal.addEventListener("abort", onAbort, { once: true });
    void shared.then(
      (ok) => {
        signal.removeEventListener("abort", onAbort);
        resolve(signal.aborted ? false : ok);
      },
      () => {
        signal.removeEventListener("abort", onAbort);
        resolve(false);
      },
    );
  });
}

/** Refresh the owner cookie after worker credential rotation. Desktop-only. */
export function recoverOwnerAuth(options?: RecoverOwnerAuthOptions): Promise<boolean> {
  if (options?.signal?.aborted) return Promise.resolve(false);
  const customTiming = Boolean(options?.retryDelaysMs || options?.maxWaitMs || options?.sleep);
  if (!customTiming && inFlightRecovery) {
    return awaitWithSignal(inFlightRecovery, options?.signal);
  }
  const refresh = desktopRefreshFn();
  if (!refresh) return Promise.resolve(false);

  const delays = options?.retryDelaysMs ?? OWNER_AUTH_RECOVERY_DELAYS_MS;
  const maxWaitMs = options?.maxWaitMs ?? OWNER_AUTH_SETTLE_WINDOW_MS;
  const sleep = options?.sleep ?? defaultAbortableSleep;
  const runSignal = customTiming ? options?.signal : undefined;

  const task = (async () => {
    const deadline = Date.now() + maxWaitMs;
    for (let i = 0; i < delays.length; i += 1) {
      if (runSignal?.aborted) return false;
      const rawDelay = delays[i];
      if (rawDelay > 0) {
        const remaining = deadline - Date.now();
        if (remaining <= 0) break;
        const ok = await sleep(Math.min(rawDelay, remaining), runSignal);
        if (!ok || runSignal?.aborted) return false;
      }

      let token: unknown = null;
      try {
        token = await refresh();
      } catch {
        token = null;
      }
      if (runSignal?.aborted) return false;
      if (typeof token !== "string" || !token) {
        continue;
      }

      try {
        await adoptOwnerAuthToken(token);
        return true;
      } catch {
        if (Date.now() >= deadline) break;
      }
    }
    return false;
  })();

  if (customTiming) {
    return awaitWithSignal(task, options?.signal);
  }

  // The next 401 after this one settles starts a recovery of its own.
  const shared = task.finally(() => {
    if (inFlightRecovery === shared) inFlightRecovery = null;
  });
  inFlightRecovery = shared;
  return awaitWithSignal(shared, options?.signal);
}
