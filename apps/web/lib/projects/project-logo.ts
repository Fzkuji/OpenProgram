"use client";

import { useCallback, useEffect, useState } from "react";
import { onStartupReady } from "@/lib/net/startup-ready";

export interface ImageModelOption {
  id: string;
  name: string;
  images?: boolean;
}

export interface ProjectLogoCapabilities {
  available: boolean;
  default_model: string;
  models: ImageModelOption[];
  auto_generate: boolean;
  generating: string[];
}

export interface GenerateLogoReply {
  ok: boolean;
  project_id?: string;
  logo_url?: string;
  logo_version?: string;
  model?: string;
  concept?: string;
  project?: {
    id: string;
    name: string;
    path: string;
    icon?: string;
    logo_url?: string;
    logo_version?: string;
    description?: string;
    source_folders?: string[];
  };
  error?: string;
  code?: string;
}

export interface BatchGenerateLogosReply {
  ok: boolean;
  model?: string;
  generated?: string[];
  skipped?: string[];
  failed?: Array<{ project_id: string; error: string; code?: string }>;
  error?: string;
  code?: string;
}

const EMPTY_CAPABILITIES: ProjectLogoCapabilities = {
  available: false,
  default_model: "",
  models: [],
  auto_generate: false,
  generating: [],
};

const CAPABILITIES_TTL_MS = 30_000;
let cachedCapabilities: ProjectLogoCapabilities | null = null;
let lastFetchedAt = 0;
let inFlightCapabilities: Promise<ProjectLogoCapabilities> | null = null;
const capabilitySubscribers = new Set<(next: ProjectLogoCapabilities) => void>();

function publishCapabilities(next: ProjectLogoCapabilities): void {
  cachedCapabilities = next;
  lastFetchedAt = Date.now();
  for (const subscriber of capabilitySubscribers) {
    subscriber(next);
  }
}

export async function ensureProjectLogoCapabilities(
  force = false,
): Promise<ProjectLogoCapabilities> {
  if (!force && cachedCapabilities && Date.now() - lastFetchedAt < CAPABILITIES_TTL_MS) {
    return cachedCapabilities;
  }
  if (!force && inFlightCapabilities) {
    return inFlightCapabilities;
  }
  const request = fetchProjectLogoCapabilities()
    .then((next) => {
      publishCapabilities(next);
      return next;
    })
    .finally(() => {
      if (inFlightCapabilities === request) {
        inFlightCapabilities = null;
      }
    });
  inFlightCapabilities = request;
  return request;
}

const onSharedProjectChanged = (): void => {
  void ensureProjectLogoCapabilities(true);
};

/** Test-only reset for singleton capabilities cache. */
export function resetProjectLogoCapabilitiesCacheForTest(): void {
  cachedCapabilities = null;
  lastFetchedAt = 0;
  inFlightCapabilities = null;
}

function sameCapabilities(a: ProjectLogoCapabilities, b: ProjectLogoCapabilities): boolean {
  if (
    a.available !== b.available
    || a.default_model !== b.default_model
    || a.auto_generate !== b.auto_generate
    || a.generating.length !== b.generating.length
    || a.models.length !== b.models.length
  ) {
    return false;
  }
  for (let i = 0; i < a.generating.length; i += 1) {
    if (a.generating[i] !== b.generating[i]) return false;
  }
  for (let i = 0; i < a.models.length; i += 1) {
    const am = a.models[i];
    const bm = b.models[i];
    if (am.id !== bm.id || am.name !== bm.name || am.images !== bm.images) return false;
  }
  return true;
}

export async function fetchProjectLogoCapabilities(
  signal?: AbortSignal,
): Promise<ProjectLogoCapabilities> {
  if (typeof fetch !== "function") return EMPTY_CAPABILITIES;
  try {
    const response = await fetch("/api/projects/logo-capabilities", {
      cache: "no-store",
      signal,
    });
    if (!response.ok) return EMPTY_CAPABILITIES;
    const data = (await response.json()) as Partial<ProjectLogoCapabilities> | null;
    if (!data || typeof data !== "object") return EMPTY_CAPABILITIES;
    return {
      available: Boolean(data.available),
      default_model: typeof data.default_model === "string" ? data.default_model : "",
      models: Array.isArray(data.models) ? data.models : [],
      auto_generate: Boolean(data.auto_generate),
      generating: Array.isArray(data.generating) ? data.generating : [],
    };
  } catch {
    return EMPTY_CAPABILITIES;
  }
}

export function useProjectLogoCapabilities(options?: {
  deferred?: boolean;
}): {
  capabilities: ProjectLogoCapabilities;
  refresh: () => Promise<void>;
} {
  const deferred = Boolean(options?.deferred);
  const [capabilities, setCapabilities] = useState<ProjectLogoCapabilities>(
    () => cachedCapabilities ?? EMPTY_CAPABILITIES,
  );

  const applyCapabilities = useCallback((next: ProjectLogoCapabilities) => {
    setCapabilities((prev) => (sameCapabilities(prev, next) ? prev : next));
  }, []);

  const refresh = useCallback(async () => {
    await ensureProjectLogoCapabilities(true);
  }, []);

  useEffect(() => {
    const firstSubscriber = capabilitySubscribers.size === 0;
    capabilitySubscribers.add(applyCapabilities);
    if (firstSubscriber && typeof window !== "undefined") {
      window.addEventListener("project-changed", onSharedProjectChanged);
    }

    let cancelWait: (() => void) | null = null;
    if (cachedCapabilities && Date.now() - lastFetchedAt < CAPABILITIES_TTL_MS) {
      applyCapabilities(cachedCapabilities);
    } else if (deferred) {
      cancelWait = onStartupReady(() => {
        void ensureProjectLogoCapabilities();
      });
    } else {
      void ensureProjectLogoCapabilities();
    }

    return () => {
      cancelWait?.();
      capabilitySubscribers.delete(applyCapabilities);
      if (capabilitySubscribers.size === 0 && typeof window !== "undefined") {
        window.removeEventListener("project-changed", onSharedProjectChanged);
      }
    };
  }, [applyCapabilities, deferred]);

  return { capabilities, refresh };
}

export async function generateProjectLogo(
  projectId: string,
  options: { model?: string; hint?: string } = {},
): Promise<GenerateLogoReply> {
  const response = await fetch(
    `/api/projects/${encodeURIComponent(projectId)}/logo/generate`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ...(options.model ? { model: options.model } : {}),
        ...(options.hint ? { hint: options.hint } : {}),
      }),
    },
  );
  const data = (await response.json().catch(() => null)) as GenerateLogoReply | null;
  if (!response.ok || !data?.ok) {
    throw new Error(data?.error || `HTTP ${response.status}`);
  }
  return data;
}

export async function deleteProjectLogo(projectId: string): Promise<GenerateLogoReply> {
  const response = await fetch(`/api/projects/${encodeURIComponent(projectId)}/logo`, {
    method: "DELETE",
  });
  const data = (await response.json().catch(() => null)) as GenerateLogoReply | null;
  if (!response.ok || !data?.ok) {
    throw new Error(data?.error || `HTTP ${response.status}`);
  }
  return data;
}

export async function generateAllProjectLogos(
  options: { model?: string; overwrite?: boolean } = {},
): Promise<BatchGenerateLogosReply> {
  const response = await fetch("/api/projects/logos/generate-all", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      ...(options.model ? { model: options.model } : {}),
      overwrite: Boolean(options.overwrite),
    }),
  });
  const data = (await response.json().catch(() => null)) as BatchGenerateLogosReply | null;
  if (!response.ok || !data?.ok) {
    throw new Error(data?.error || `HTTP ${response.status}`);
  }
  return data;
}
