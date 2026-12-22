export interface PhoneSessionTabDeps {
  findTab: (sessionId: string) => { id: string; sessionId?: string } | undefined;
  openSessionTab: (sessionId: string, title: string) => void;
  preloadSession: (sessionId: string) => void;
  getTitle?: (sessionId: string) => string;
}

/**
 * Ensures a center-tabs session tab exists for a phone conversation route
 * (e.g. cold load or reload directly on `/s/<id>`). Returns `true` if a tab
 * was created and preloading was triggered.
 */
export function ensurePhoneSessionTab(
  sessionId: string | null | undefined,
  deps: PhoneSessionTabDeps,
): boolean {
  if (!sessionId) return false;
  if (deps.findTab(sessionId)) return false;
  deps.preloadSession(sessionId);
  deps.openSessionTab(sessionId, deps.getTitle?.(sessionId) ?? "");
  return true;
}
