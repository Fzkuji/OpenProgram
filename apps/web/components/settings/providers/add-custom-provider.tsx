"use client";

import { jsonFetch } from "@/lib/net/fetch-client";
import { useEffect, useState } from "react";
import { Plus } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Field, FieldDescription, FieldError, FieldTitle } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { useTranslation } from "@/lib/i18n";
import type { CustomProviderPayload, ProviderApiProtocol } from "@/lib/settings/provider-config";

import styles from "./provider-pane.module.css";

/** Preview of the id the backend derives from a name. Mirrors the server's
 *  _slugify — for display only; the response's id is authoritative. */
function slugify(name: string): string {
  return name
    .trim()
    .toLowerCase()
    .replace(/[\s_]+/g, "-")
    .replace(/[^a-z0-9-]/g, "")
    .replace(/-+/g, "-")
    .replace(/^-+|-+$/g, "");
}

/** "Add custom provider" — a small inline form under the sidebar search.
 *  Creates a config-only (tier-3) OpenAI-compatible provider via
 *  POST /api/providers/custom. The user gives a Name and Base URL; the id is
 *  derived server-side. On success calls onCreated(id) with the id from the
 *  response so the parent reloads the list and selects the new provider. */
export function AddCustomProvider({
  onCreated,
  defaultOpen = false,
  onCancel,
  embedded = false,
  formId,
  onStateChange,
}: {
  onCreated: (id: string) => void;
  /** Start with the form open (Add provider's Custom tile). */
  defaultOpen?: boolean;
  /** Cancel leaves the form this way instead of folding it. */
  onCancel?: () => void;
  /** Rendered inside a dialog that owns its own title and DialogFooter. */
  embedded?: boolean;
  /** Optional form id so an external DialogFooter submit button can submit this form. */
  formId?: string;
  /** Report submit readiness / busy state to a parent dialog footer. */
  onStateChange?: (state: { canSubmit: boolean; busy: boolean }) => void;
}) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(defaultOpen);
  const [label, setLabel] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [local, setLocal] = useState(false);
  const [api, setApi] = useState<ProviderApiProtocol>("openai-completions");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const derivedId = slugify(label);
  const canSubmit = label.trim().length > 0 && baseUrl.trim().length > 0;

  useEffect(() => {
    onStateChange?.({ canSubmit, busy });
  }, [canSubmit, busy, onStateChange]);

  function reset() {
    setLabel("");
    setBaseUrl("");
    setLocal(false);
    setApi("openai-completions");
    setError(null);
    setOpen(false);
  }

  async function submit() {
    setError(null);
    setBusy(true);
    try {
      const payload: CustomProviderPayload = {
        label: label.trim(),
        base_url: baseUrl.trim(),
        local,
        api,
      };
      const d = await jsonFetch<{ ok?: boolean; error?: string; id?: string }>("/api/providers/custom", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (!d.ok) {
        setError(d.error || text("Failed to create provider", "创建服务商失败"));
        return;
      }
      const newId = d.id as string;
      reset();
      onCreated(newId);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (!open) {
    return (
      <Button
        variant="elevated"
        className={styles.addCustomTrigger}
        onClick={() => setOpen(true)}
      >
        <Plus />
        {text("Add custom provider", "添加自定义服务商")}
      </Button>
    );
  }

  return (
    <form
      id={formId}
      className={styles.addCustomForm}
      data-embedded={embedded ? "" : undefined}
      onSubmit={(e) => {
        e.preventDefault();
        if (canSubmit && !busy) void submit();
      }}
    >
      {!embedded && <FieldTitle>{text("Add custom provider", "添加自定义服务商")}</FieldTitle>}
      <Input
        placeholder={text("Name (e.g. Frontier Intelligence)", "名称（如 Frontier Intelligence）")}
        value={label}
        onChange={(e) => setLabel(e.target.value)}
        autoFocus
      />
      {derivedId && (
        // A pasted API key has no break points: truncate keeps the one-word
        // "id" line from stretching the grid and the whole sidebar.
        <FieldDescription className="-mt-0.5 truncate">
          {text("id: ", "id：")}{derivedId}
        </FieldDescription>
      )}
      <Input
        placeholder={local
          ? api === "anthropic-messages"
            ? text("Base URL (e.g. http://127.0.0.1:11434)", "Base URL（如 http://127.0.0.1:11434）")
            : text("Base URL (e.g. http://127.0.0.1:11434/v1)", "Base URL（如 http://127.0.0.1:11434/v1）")
          : text("Base URL (e.g. https://api.example.com)", "Base URL（如 https://api.example.com）")}
        value={baseUrl}
        onChange={(e) => setBaseUrl(e.target.value)}
      />
      <Field className="gap-1.5 pt-1">
        <FieldTitle className="text-fs-xs text-text-secondary">{text("API protocol", "接口协议")}</FieldTitle>
        <ToggleGroup
          type="single"
          variant="segmented"
          size="sm"
          value={api}
          aria-label={text("API protocol", "接口协议")}
          onValueChange={(value) => {
            if (value === "openai-completions" || value === "anthropic-messages") {
              setApi(value);
            }
          }}
        >
          <ToggleGroupItem value="openai-completions">
            {text("OpenAI Compatible", "OpenAI 兼容")}
          </ToggleGroupItem>
          <ToggleGroupItem value="anthropic-messages">
            {text("Anthropic Compatible", "Anthropic 兼容")}
          </ToggleGroupItem>
        </ToggleGroup>
        <FieldDescription className="text-fs-xs">
          {api === "anthropic-messages"
            ? text(
              "Anthropic Messages API (e.g. Ollama, LM Studio, or llama.cpp Anthropic-compatible endpoints).",
              "Anthropic Messages 协议（适用于 Ollama、LM Studio 或 llama.cpp 的 Anthropic 兼容端点）。",
            )
            : text(
              "OpenAI Chat Completions API (standard /v1/chat/completions endpoint).",
              "OpenAI Chat Completions 协议（标准 /v1/chat/completions 端点）。",
            )}
        </FieldDescription>
      </Field>
      <label className="flex items-center gap-2 text-fs-xs"><Checkbox checked={local} onCheckedChange={(checked) => setLocal(checked === true)} />{text("Local server (API key optional)", "本地服务（API key 可选）")}</label>
      {error && <FieldError role="alert">{error}</FieldError>}
      {!embedded && (
        <div className="flex justify-end gap-2">
          <Button type="button" variant="elevated" onClick={() => { reset(); onCancel?.(); }} disabled={busy}>
            {text("Cancel", "取消")}
          </Button>
          <Button type="submit" disabled={!canSubmit || busy}>
            {busy ? text("Adding…", "添加中…") : text("Add", "添加")}
          </Button>
        </div>
      )}
    </form>
  );
}
