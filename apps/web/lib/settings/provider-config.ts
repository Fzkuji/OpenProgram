/**
 * Shared types and pure helpers for provider configuration endpoints
 * (`/api/providers/custom`, `/api/providers/{id}/config`,
 * `/api/providers/{id}/models`).
 */

export type ProviderApiProtocol = "openai-completions" | "anthropic-messages";

export const DEFAULT_LOCAL_CONTEXT_WINDOW = 32768;
export const DEFAULT_LOCAL_MAX_TOKENS = 8192;
export const DEFAULT_CUSTOM_CONTEXT_WINDOW = 128000;

export interface ProviderConfig {
  base_url: string;
  use_responses_api: boolean;
  api?: string;
  server_autostart?: boolean;
  server_command?: string | string[];
  server_default_command?: string;
  server_loopback?: boolean;
  server_running?: boolean;
}

export interface ProviderConfigPatch {
  base_url?: string | null;
  use_responses_api?: boolean;
  server_autostart?: boolean;
  server_command?: string;
}

export interface CustomProviderPayload {
  label: string;
  base_url: string;
  id?: string;
  local?: boolean;
  api?: ProviderApiProtocol;
}

export interface ModelUpsertPayload {
  id: string;
  name?: string;
  context_window?: number;
  max_tokens?: number;
  vision?: boolean;
  input?: string[];
  reasoning?: boolean;
  tools?: boolean | null;
}

export interface ModelUpsertResponse {
  ok?: boolean;
  provider?: string;
  model?: string;
  spec?: {
    id: string;
    name?: string;
    context_window?: number;
    max_tokens?: number;
    vision?: boolean;
    input?: string[];
    reasoning?: boolean;
    tools?: boolean | null;
  };
  error?: unknown;
}

const DEFAULT_LOCAL_COMMAND_HINTS: Record<string, string> = {
  ollama: "ollama serve",
  lmstudio: "lms server start",
  vllm: "vllm serve <model> --port 8000",
  llamacpp: "llama-server -m <model.gguf> --port 8080",
};

/** Whether a model accepts image input, checking both canonical `input` and
 *  legacy/catalogue `vision` / `input_modalities` fields. */
export function modelHasVision(model: {
  vision?: boolean;
  input?: string[];
  input_modalities?: string[];
}): boolean {
  if (Array.isArray(model.input)) {
    return model.input.includes("image") || Boolean(model.vision);
  }
  if (Array.isArray(model.input_modalities)) {
    return model.input_modalities.includes("image") || Boolean(model.vision);
  }
  return Boolean(model.vision);
}

/** Build the normalized `input` modality list while preserving any non-image
 *  modalities (such as `"audio"` or `"document"`). */
export function buildModelInputModalities(
  existing: string[] | undefined,
  vision: boolean,
): string[] {
  const base = (existing ?? []).filter((modality) => modality && modality !== "image");
  const modalities = base.includes("text") ? [...base] : ["text", ...base];
  if (vision) modalities.push("image");
  return modalities;
}

/** Convert a stored `server_command` (string or argv list) to an editable line. */
export function formatServerCommand(command: string | string[] | undefined): string {
  if (Array.isArray(command)) return command.filter(Boolean).join(" ");
  return typeof command === "string" ? command : "";
}

/** Built-in placeholder command shown for known local providers when the
 *  backend reports no detected binary default. */
export function defaultLocalServerCommandPlaceholder(providerId: string): string {
  return DEFAULT_LOCAL_COMMAND_HINTS[providerId] ?? "";
}

/** Parse a strictly positive integer token count from form input. */
export function parsePositiveInt(raw: string): number | null {
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const value = Number.parseInt(trimmed, 10);
  return Number.isSafeInteger(value) && value > 0 ? value : null;
}

/** Localized display label for a provider's wire protocol. */
export function protocolLabel(
  api: string | undefined,
  text: (en: string, zh: string) => string,
): string | null {
  if (api === "anthropic-messages") return text("Anthropic Compatible", "Anthropic 兼容");
  if (api === "openai-completions") return text("OpenAI Compatible", "OpenAI 兼容");
  return null;
}
