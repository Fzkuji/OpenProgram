/**
 * Unified 3-level model picker grouping:
 *   Level 1: canonical provider (merging local + paired remote OpenProgram models)
 *   Level 2: deduplicated model name under that provider
 *   Level 3: selectable sources & keys (local keys + remote computers and their keys)
 *
 * Pure data helper — zero React imports so it can be tested directly and shared
 * between desktop menus and mobile sheets.
 */

import type { Model } from "@/lib/types";

export interface UnifiedModelRow {
  /** Canonical model id under the canonical provider (e.g. "claude-opus-4-6" or "qwen4:35b"). */
  canonicalId: string;
  name: string;
  capabilities: Model["capabilities"];
  context?: number;
  /** Local (on this computer) entry, if enabled locally. */
  localModel?: Model;
  /** Remote OpenProgram entries serving this same canonical model. */
  remoteModels: Model[];
}

export interface UnifiedProviderGroup {
  /** Canonical provider id (e.g. "anthropic", "ollama", "envdraft"). */
  provider: string;
  /** Display label for Level 1. */
  label: string;
  /** Local provider id when this computer also has this provider enabled. */
  localProviderId?: string;
  hasLocal: boolean;
  hasRemote: boolean;
  models: UnifiedModelRow[];
}

/** Extract canonical (providerId, modelId) for a local or remote OpenProgram model. */
export function canonicalModelKey(m: Model): { provider: string; providerLabel?: string; modelId: string } {
  if (m.remoteOpenProgram) {
    const slash = m.id.indexOf("/");
    const fallbackProv = slash > 0 ? m.id.slice(0, slash) : m.provider;
    const fallbackModel = slash > 0 ? m.id.slice(slash + 1) : m.id;
    return {
      provider: m.remoteProvider || fallbackProv,
      providerLabel: m.remoteProviderLabel,
      modelId: m.remoteModelId || fallbackModel,
    };
  }
  return {
    provider: m.provider,
    providerLabel: m.providerLabel,
    modelId: m.id,
  };
}

/** Merge flat enabled models (local + remote OpenProgram) into canonical Level 1 -> Level 2 groups. */
export function groupUnifiedModels(
  models: readonly Model[],
  resolveLocalName: (providerId: string) => string,
): UnifiedProviderGroup[] {
  const groups: UnifiedProviderGroup[] = [];
  const byProvider = new Map<string, UnifiedProviderGroup>();

  for (const m of models) {
    const { provider, providerLabel, modelId } = canonicalModelKey(m);
    let group = byProvider.get(provider);
    if (!group) {
      const label = m.remoteOpenProgram
        ? (providerLabel || resolveLocalName(provider))
        : resolveLocalName(provider);
      group = {
        provider,
        label,
        localProviderId: m.remoteOpenProgram ? undefined : m.provider,
        hasLocal: !m.remoteOpenProgram,
        hasRemote: Boolean(m.remoteOpenProgram),
        models: [],
      };
      byProvider.set(provider, group);
      groups.push(group);
    } else if (!m.remoteOpenProgram) {
      group.hasLocal = true;
      if (!group.localProviderId) {
        group.localProviderId = m.provider;
        group.label = resolveLocalName(provider);
      }
    } else {
      group.hasRemote = true;
    }

    let row = group.models.find((r) => r.canonicalId === modelId);
    if (!row) {
      row = {
        canonicalId: modelId,
        name: m.name || modelId,
        capabilities: m.capabilities,
        context: m.context,
        localModel: m.remoteOpenProgram ? undefined : m,
        remoteModels: m.remoteOpenProgram ? [m] : [],
      };
      group.models.push(row);
    } else if (m.remoteOpenProgram) {
      if (!row.remoteModels.some((r) => r.provider === m.provider && r.id === m.id)) {
        row.remoteModels.push(m);
      }
      if (!row.context && m.context) row.context = m.context;
    } else {
      row.localModel = m;
      if (m.name) row.name = m.name;
      if (m.capabilities.length) row.capabilities = m.capabilities;
      if (m.context) row.context = m.context;
    }
  }

  return groups;
}

/** How many distinct choices a single remote OpenProgram model offers in Level 3. */
export function remoteRouteCount(m: Model, canPin: boolean): number {
  const creds = m.remoteCredentials ?? [];
  return canPin && creds.length >= 2 ? creds.length : 1;
}

/** Total selectable routes (local keys + remote machines/keys) under one model row. */
export function totalModelRoutes(row: UnifiedModelRow, localCredCount: number, canPin: boolean): number {
  const localCount = row.localModel ? (canPin && localCredCount >= 2 ? localCredCount : 1) : 0;
  const remoteCount = row.remoteModels.reduce((sum, r) => sum + remoteRouteCount(r, canPin), 0);
  return localCount + remoteCount;
}

/** Level 3 submenu opens only when a model actually has >= 2 routes/keys to choose between. */
export function modelNeedsThirdLevel(row: UnifiedModelRow, localCredCount: number, canPin: boolean): boolean {
  return totalModelRoutes(row, localCredCount, canPin) >= 2;
}

/** Composite session pin key for pinning a specific credential on a remote computer. */
export function remotePinKey(remoteProviderId: string, origProvider: string): string {
  return `${remoteProviderId}/${origProvider}`;
}
