"use client";

import { useEffect, useMemo, useState } from "react";
import styles from "../plugins.module.css";
import { usePluginsStore } from "@/lib/abilities/plugins-store";
import { useTranslation } from "@/lib/i18n";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MorphLabel } from "@/components/ui/disclosure-motion";
import { SimpleSelect } from "@/components/ui/select";
import { Input } from "@/components/ui/input";
import { SecretInput } from "@/components/ui/secret-input";
import { Textarea } from "@/components/ui/textarea";
import { Checkbox } from "@/components/ui/checkbox";

interface Props {
  name: string;
  onClose: () => void;
}

// claude-code style PluginOptionSchema — each field declares type +
// metadata; sensitive fields are masked + never pre-populated.
interface FieldSchema {
  type?: "string" | "number" | "boolean";
  title?: string;
  description?: string;
  default?: unknown;
  required?: boolean;
  sensitive?: boolean;
  enum?: string[];
}

type Schema = Record<string, FieldSchema>;

interface PluginDetail {
  manifest?: { options?: Schema | { fields?: Schema; properties?: Schema } | null };
}

function normaliseSchema(raw: unknown): Schema {
  if (!raw || typeof raw !== "object") return {};
  // Accept either {field: schema, ...} directly, or {fields: {...}} /
  // {properties: {...}} for JSON-Schema compat.
  const obj = raw as Record<string, unknown>;
  if (obj.fields && typeof obj.fields === "object") return obj.fields as Schema;
  if (obj.properties && typeof obj.properties === "object") return obj.properties as Schema;
  // Otherwise the top-level keys are the fields themselves — but only
  // if each value looks like a field schema (has a known type).
  const out: Schema = {};
  for (const [k, v] of Object.entries(obj)) {
    if (v && typeof v === "object" && !Array.isArray(v)) {
      const f = v as Record<string, unknown>;
      if (
        typeof f.type === "string" &&
        ["string", "number", "boolean"].includes(f.type)
      ) {
        out[k] = f as FieldSchema;
      }
    }
  }
  return out;
}

export function PluginOptionsDialog({ name, onClose }: Props) {
  const { t, text } = useTranslation();
  const { getOptions, setOptions } = usePluginsStore();
  const [schema, setSchema] = useState<Schema>({});
  const [values, setValues] = useState<Record<string, string | number | boolean>>({});
  const [initial, setInitial] = useState<Record<string, unknown>>({});
  const [err, setErr] = useState("");
  const [loadedName, setLoadedName] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [rawMode, setRawMode] = useState(false);
  const [rawText, setRawText] = useState("{}");

  const loading = loadedName !== name;
  const effectiveRawMode = loading ? false : rawMode;
  const visibleErr = loading ? "" : err;

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        // Load both options (current values) and the plugin manifest
        // (schema for the form).
        const [opts, det] = await Promise.all([
          getOptions(name),
          fetch(`/api/plugins/${encodeURIComponent(name)}`).then((r) =>
            r.ok ? r.json() as Promise<PluginDetail> : null,
          ),
        ]);
        if (cancelled) return;
        const sch = normaliseSchema(det?.manifest?.options);
        setSchema(sch);
        setInitial(opts as Record<string, unknown>);
        setRawText(JSON.stringify(opts, null, 2));
        // Seed values from existing options + defaults, masking sensitive.
        const seeded: Record<string, string | number | boolean> = {};
        for (const [k, f] of Object.entries(sch)) {
          const existing = (opts as Record<string, unknown>)[k];
          if (f.sensitive) {
            seeded[k] = "";
            continue;
          }
          if (existing !== undefined) {
            seeded[k] = existing as string | number | boolean;
          } else if (f.default !== undefined) {
            seeded[k] = f.default as string | number | boolean;
          } else if (f.type === "boolean") {
            seeded[k] = false;
          } else {
            seeded[k] = "";
          }
        }
        setValues(seeded);
        setErr("");
        setRawMode(false);
      } catch (e) {
        if (!cancelled) {
          setErr(String(e));
          setRawMode(false);
        }
      } finally {
        if (!cancelled) setLoadedName(name);
      }
    })();
    return () => { cancelled = true; };
  }, [name, getOptions]);

  const hasSchema = useMemo(() => Object.keys(schema).length > 0, [schema]);

  const update = (k: string, v: string | number | boolean) => {
    setValues((s) => ({ ...s, [k]: v }));
  };

  const toggleMode = () => {
    setErr("");
    if (!effectiveRawMode) {
      // Sync current form draft into JSON before entering Raw JSON mode.
      const merged: Record<string, unknown> = { ...initial };
      for (const [k, f] of Object.entries(schema)) {
        const v = values[k];
        if (f.sensitive) {
          if (typeof v === "string" && v !== "") merged[k] = v;
          continue;
        }
        if (f.type === "number") {
          if (v === "" || v === null || v === undefined) {
            delete merged[k];
          } else {
            const n = Number(v);
            merged[k] = Number.isNaN(n) ? v : n;
          }
        } else if (f.type === "boolean") {
          merged[k] = Boolean(v);
        } else {
          merged[k] = v ?? "";
        }
      }
      setRawText(JSON.stringify(merged, null, 2));
      setRawMode(true);
      return;
    }
    // Sync valid Raw JSON edits back into the form draft.
    try {
      const parsed = JSON.parse(rawText);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        setErr(text("Raw JSON must be an object.", "原始 JSON 必须是一个对象。"));
        return;
      }
      const obj = parsed as Record<string, unknown>;
      const next: Record<string, string | number | boolean> = {};
      for (const [k, f] of Object.entries(schema)) {
        const incoming = obj[k];
        if (f.sensitive) {
          // Keep newly typed secrets; leave unchanged initial mask untouched.
          next[k] = typeof incoming === "string" && incoming !== initial[k] ? incoming : "";
        } else if (incoming !== undefined) {
          next[k] = f.type === "boolean" ? Boolean(incoming) : (incoming as string | number);
        } else if (f.default !== undefined) {
          next[k] = f.default as string | number | boolean;
        } else {
          next[k] = f.type === "boolean" ? false : "";
        }
      }
      setValues(next);
      setRawMode(false);
    } catch (e) {
      setErr(text(`JSON parse failed: ${(e as Error).message}`, `JSON 解析失败：${(e as Error).message}`));
    }
  };

  const save = async () => {
    setErr("");
    let payload: Record<string, unknown>;
    if (effectiveRawMode || !hasSchema) {
      try {
        payload = JSON.parse(rawText);
      } catch (e) {
        setErr(text(`JSON parse failed: ${(e as Error).message}`, `JSON 解析失败：${(e as Error).message}`));
        return;
      }
    } else {
      payload = {};
      for (const [k, f] of Object.entries(schema)) {
        const v = values[k];
        // Sensitive fields: empty input means "leave existing
        // untouched". Omit so the backend doesn't wipe a stored secret.
        if (f.sensitive && (v === "" || v === undefined)) {
          if (initial[k] !== undefined) continue;
        }
        if (f.type === "number") {
          if (v === "" || v === null || v === undefined) {
            if (f.required) {
              setErr(text(`Field ${k} is required`, `字段 ${k} 为必填项`));
              return;
            }
            continue;
          }
          const n = Number(v);
          if (Number.isNaN(n)) {
            setErr(text(`Field ${k} is not a valid number`, `字段 ${k} 不是有效数字`));
            return;
          }
          payload[k] = n;
        } else if (f.type === "boolean") {
          payload[k] = Boolean(v);
        } else {
          if (f.required && (v === "" || v === undefined)) {
            setErr(text(`Field ${k} is required`, `字段 ${k} 为必填项`));
            return;
          }
          payload[k] = v ?? "";
        }
      }
    }
    setBusy(true);
    try {
      await setOptions(name, payload);
      onClose();
    } catch (e) {
      setErr(String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className={styles.dialog} aria-describedby={undefined}>
        <div className="flex items-center justify-between gap-3 pr-8">
          <DialogHeader><DialogTitle>{text(`${name} options`, `${name} 选项`)}</DialogTitle></DialogHeader>
          {!loading && hasSchema && (
            <Button variant="ghost" onClick={toggleMode}>
              <MorphLabel text={effectiveRawMode ? text("Form", "表单") : text("Raw JSON", "原始 JSON")} />
            </Button>
          )}
        </div>
        <div className={styles.dialogBody}>
          {loading ? (
            <DelayedLoading loading rows={4} compact />
          ) : (!hasSchema || effectiveRawMode) ? (
            <Textarea
              className="min-h-[200px] font-mono text-fs-sm"
              value={rawText}
              onChange={(e) => setRawText(e.target.value)}
              spellCheck={false}
            />
          ) : (
            <div className="space-y-3">
              {Object.entries(schema).map(([k, f]) => (
                <div key={k} className="flex flex-col gap-1.5">
                  <label className="flex items-center text-fs-xs font-semibold text-text-bright">
                    <span>{f.title || k}</span>
                    {f.required && <span className="ml-1 text-accent-red">*</span>}
                    {f.sensitive && <Badge variant="warning" className="ml-2 uppercase">{text("sensitive", "敏感")}</Badge>}
                  </label>
                  {f.description && (
                    <div className="text-fs-2xs text-text-secondary">{f.description}</div>
                  )}
                  {f.type === "boolean" ? (
                    <label className="flex items-center gap-2 text-fs-base">
                      <Checkbox
                        checked={Boolean(values[k])}
                        onCheckedChange={(value) => update(k, value === true)}
                      />
                      <span className="text-text-secondary">{text("enabled", "已启用")}</span>
                    </label>
                  ) : f.enum && f.enum.length > 0 ? (
                    <SimpleSelect label={f.title || k}
                      value={String(values[k] ?? "")}
                      onValueChange={(v) => update(k, v)}
                      className="w-full max-w-none"
                      options={f.enum.map((opt) => ({ value: String(opt), label: String(opt) }))}
                    />
                  ) : f.sensitive ? (
                    <SecretInput
                      value={String(values[k] ?? "")}
                      onChange={(e) => update(k, e.target.value)}
                      placeholder={text("(unchanged)", "（不变）")}
                    />
                  ) : (
                    <Input
                      type={f.type === "number" ? "number" : "text"}
                      value={String(values[k] ?? "")}
                      onChange={(e) => update(k, e.target.value)}
                      placeholder={f.default !== undefined ? String(f.default) : ""}
                    />
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
        {visibleErr && <div role="alert" className="text-fs-xs text-(--error-form)">{visibleErr}</div>}
        <DialogFooter>
          <Button variant="elevated" onClick={onClose} disabled={busy}>{t("sidebar.cancel")}</Button>
          <Button onClick={save} disabled={busy || loading}>
            {busy ? text("Saving...", "保存中...") : text("Save", "保存")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
