/**
 * Single client-side navigation entry for OS permissions: whenever any flow
 * needs user permission confirmation, it redirects to Settings -> Permissions
 * (`/settings/permissions`) with context about what capability is missing and
 * where to return afterward.
 */
import { hasNavigate, navigate } from "@/lib/nav/navigate";

export const PERMISSIONS_CONTEXT_EVENT = "op:permissions-context";

export type PermissionsRedirectSource = "wait" | "startup" | "recording" | "devices";

export interface PermissionsRedirectContext {
  capabilities: string[];
  targetApp?: string | null;
  returnTo?: string | null;
  source?: PermissionsRedirectSource;
}

const VALID_SOURCES = new Set<PermissionsRedirectSource>(["wait", "startup", "recording", "devices"]);

function normalizeCapabilities(capabilities: string[] | undefined): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const item of capabilities ?? []) {
    const id = item.trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    out.push(id);
  }
  return out;
}

export function sanitizeReturnTo(path: string | null | undefined): string | null {
  if (!path) return null;
  if (!path.startsWith("/") || path.startsWith("//") || path.startsWith("/settings/permissions")) {
    return null;
  }
  return path;
}

export function currentReturnPath(): string | null {
  if (typeof window === "undefined") return null;
  return sanitizeReturnTo(`${window.location.pathname || ""}${window.location.search || ""}`);
}

function normalizeContext(ctx: PermissionsRedirectContext): PermissionsRedirectContext {
  const app = ctx.targetApp?.trim();
  return {
    capabilities: normalizeCapabilities(ctx.capabilities),
    targetApp: app ? app : null,
    returnTo: sanitizeReturnTo(ctx.returnTo),
    source: ctx.source && VALID_SOURCES.has(ctx.source) ? ctx.source : undefined,
  };
}

export function buildPermissionsSettingsUrl(ctx: PermissionsRedirectContext): string {
  const normalized = normalizeContext(ctx);
  const params = new URLSearchParams();
  if (normalized.capabilities.length > 0) {
    params.set("need", normalized.capabilities.join(","));
  }
  if (normalized.targetApp) {
    params.set("app", normalized.targetApp);
  }
  if (normalized.returnTo) {
    params.set("returnTo", normalized.returnTo);
  }
  if (normalized.source) {
    params.set("source", normalized.source);
  }
  const query = params.toString();
  return query ? `/settings/permissions?${query}` : "/settings/permissions";
}

let latestContext: PermissionsRedirectContext | null = null;

export function readPermissionsRedirectContext(): PermissionsRedirectContext | null {
  if (typeof window !== "undefined" && window.location.pathname === "/settings/permissions" && window.location.search) {
    const params = new URLSearchParams(window.location.search);
    const need = normalizeCapabilities((params.get("need") || "").split(","));
    const app = params.get("app")?.trim() || null;
    const returnTo = sanitizeReturnTo(params.get("returnTo"));
    const rawSource = params.get("source") as PermissionsRedirectSource | null;
    const source = rawSource && VALID_SOURCES.has(rawSource) ? rawSource : undefined;
    if (need.length > 0 || app || returnTo || source) {
      return { capabilities: need, targetApp: app, returnTo, source };
    }
  }
  return latestContext;
}

export function clearPermissionsRedirectContext(): void {
  latestContext = null;
}

export function openPermissionsSettings(
  ctx: PermissionsRedirectContext,
  options?: { auto?: boolean },
): boolean {
  const normalized = normalizeContext(ctx);
  latestContext = normalized;
  const url = buildPermissionsSettingsUrl(normalized);
  if (typeof window === "undefined") {
    return false;
  }
  if (window.location.pathname === "/settings/permissions") {
    window.history?.replaceState?.(null, "", url);
    window.dispatchEvent(new Event(PERMISSIONS_CONTEXT_EVENT));
    return true;
  }
  if (options?.auto && !hasNavigate()) {
    return false;
  }
  navigate(url);
  window.dispatchEvent(new Event(PERMISSIONS_CONTEXT_EVENT));
  return true;
}
