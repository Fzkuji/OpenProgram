"use client";

import { jsonFetch } from "@/lib/net/fetch-client";
import { useEffect, useState } from "react";
import { Plus } from "lucide-react";

import { Button } from "@/components/ui/button";
import { FieldDescription, FieldError, FieldTitle } from "@/components/ui/field";
import { Input } from "@/components/ui/input";

import styles from "./provider-pane.module.css";
import { useTranslation } from "@/lib/i18n";
import { Checkbox } from "@/components/ui/checkbox";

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
    setError(null);
    setOpen(false);
  }

  async function submit() {
    setError(null);
    setBusy(true);
    try {
      const d = await jsonFetch<{ ok?: boolean; error?: string; id?: string }>("/api/providers/custom", {
        method: "POST",
        body: JSON.stringify({ label: label.trim(), base_url: baseUrl.trim(), local }),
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
        placeholder={text("Base URL (e.g. https://api.example.com)", "Base URL（如 https://api.example.com）")}
        value={baseUrl}
        onChange={(e) => setBaseUrl(e.target.value)}
      />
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
