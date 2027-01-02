"use client";

/**
 * One group of the schema-driven settings — the SAME settings the TUI panel
 * and `openprogram config` edit, read from /api/settings (backed by
 * openprogram.state.settings), one SettingSpec server-side → one row here.
 * The web shows only the settings no page has controls of its own for, each on
 * the page it belongs to: "Models" on Model Services → Behavior, "Ports" on
 * General, single "Computer use" rows on Permissions and Browser.
 */
import { useState, type ReactNode } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Input } from "@/components/ui/input";
import { SecretInput } from "@/components/ui/secret-input";
import { SimpleSelect } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { renderInlineCode } from "@/lib/format-utils/inline-text";
import { useTranslation } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { setCachedSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { SETTINGS_URL } from "@/lib/settings/settings-urls";
import type { SettingRow } from "@/lib/settings/system-page-queries";
import { cn } from "@/lib/utils";
import { AutoModels } from "../providers/auto-models";
import { SettingsRow, SettingsSection } from "../settings-ui";

/** What saving one setting answers. */
interface SaveReply {
  applied?: string;
  value?: unknown;
  /** Of a secret: whether one is stored. Its value never comes back. */
  set?: boolean;
  note?: string;
  error?: unknown;
}

type SettingsReply = { settings?: SettingRow[] };

export function SchemaSettings({
  group,
  title,
  description,
  only,
}: {
  group: string;
  /** One setting of the group, as a row of the section around it. */
  only?: string;
  title?: ReactNode;
  description?: ReactNode;
}) {
  const { text } = useTranslation();
  const settings = useSettingsData<SettingsReply>(SETTINGS_URL);
  const [status, setStatus] = useState<Record<string, string>>({});
  const rows = (settings?.settings ?? []).filter((r) => r.group === group && (!only || r.key === only));

  async function save(key: string, value: unknown) {
    let res: SaveReply;
    try {
      res = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, value }),
      }).then((r) => r.json() as Promise<SaveReply>);
    } catch (e) {
      res = { error: String(e) };
    }
    if (res.error) {
      const reason = errorDetailText(res.error, text("Not saved", "未保存"));
      setStatus((s) => ({ ...s, [key]: `✗ ${reason}` }));
      return;
    }
    setCachedSettings<SettingsReply>(SETTINGS_URL, (prev) => prev && {
      ...prev,
      settings: (prev.settings ?? []).map((r) => (r.key === key ? { ...r, value: res.value, set: res.set } : r)),
    });
    const when = res.applied === "next_start"
      ? text("Saved · takes effect on next start", "已保存 · 下次启动后生效")
      : text("Saved", "已保存");
    const saved = `✓ ${when}${res.note ? ` · ${res.note}` : ""}`;
    setStatus((s) => ({ ...s, [key]: saved }));
    // "Takes effect on next start" stays true; a plain "Saved" is only news for a moment.
    if (res.applied !== "next_start") {
      window.setTimeout(() => {
        setStatus((s) => {
          if (s[key] !== saved) return s;
          const { [key]: _done, ...rest } = s;
          return rest;
        });
      }, 3000);
    }
  }

  if (!rows.length) return null;
  const drawn = rows.map((r) => (
    <SettingsRow
      key={r.key}
      stacked={isJsonField(r) || r.key === GLOSSARY}
      label={labelOf(r, text)}
      description={<Description row={r} status={status[r.key]} />}
    >
      <Control row={r} onSave={save} />
    </SettingsRow>
  ));
  return only ? <>{drawn}</> : <SettingsSection title={title} description={description}>{drawn}</SettingsSection>;
}

/** One term on each line. */
const GLOSSARY = "documents.glossary";

/** The stored list names what is left out; its switches here show what may be used. */
function labelOf(row: SettingRow, text: ReturnType<typeof useTranslation>["text"]): string {
  return row.key === "auto_model.exclude"
    ? text("Models Auto may use", "自动可以使用的模型")
    : text(row.label, row.label_zh || row.label);
}

function isJsonField(row: SettingRow): boolean {
  return row.widget === "json" || (row.widget !== "status" && row.widget !== "toggle" && row.widget !== "enum" && typeof row.value === "object" && row.value !== null);
}

/** Normalize legacy page name references from backend schema help prose. */
function normalizeSchemaHelp(source: string): string {
  return source
    .replaceAll("Third-Party Harnesses", "Third-Party Clients")
    .replaceAll("第三方 Harness", "第三方客户端");
}

/** A setting's help, then its save result or when a change takes effect. */
function Description({ row, status }: { row: SettingRow; status?: string }) {
  const { text } = useTranslation();
  const note = status || (row.apply === "next_start" ? text("Takes effect on next start", "下次启动后生效") : "");
  const tone = status?.startsWith("✗") ? "text-danger-soft" : status ? "text-accent-green" : "";
  const help = row.key === "auto_model.exclude"
    ? text(
      "Auto picks one of these for each message, by how demanding it is, and goes on to another when one fails before it writes anything. The class comes from the price. A model you enable later may be used too.",
      "“自动”按消息的复杂程度从这里为每条消息选一个；选中的模型在写出内容之前失败时，改由另一个回答。等级按价格划分。以后启用的模型默认也可以使用。",
    )
    : normalizeSchemaHelp(text(row.help ?? "", row.help_zh || row.help || ""));
  return (
    <>
      {renderInlineCode(help)}
      {note ? <span className={cn("mt-1 block", tone)}>{note}</span> : null}
    </>
  );
}

/** A stored secret shows only that it is there: typing replaces it, Remove deletes it. */
function SecretControl({ row, onSave }: { row: SettingRow; onSave: (k: string, v: unknown) => void | Promise<void> }) {
  const { text } = useTranslation();
  const [typed, setTyped] = useState("");
  const label = text(row.label, row.label_zh || row.label);
  return (
    <>
      <div
        className="w-48 max-[520px]:w-full"
        onBlur={(e) => {
          // Showing what was typed is no end of typing.
          if (e.currentTarget.contains(e.relatedTarget) || !typed.trim()) return;
          setTyped("");
          void onSave(row.key, typed.trim());
        }}
      >
        <SecretInput
          aria-label={label}
          value={typed}
          placeholder={row.set ? text("Stored; type to replace", "已保存；输入以替换") : text("Not set", "未设置")}
          onChange={(e) => setTyped(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") e.currentTarget.blur();
          }}
        />
      </div>
      {row.set ? (
        <Button type="button" variant="ghost" aria-label={text(`Remove ${label}`, `移除${label}`)} onClick={() => void onSave(row.key, "")}>
          {text("Remove", "移除")}
        </Button>
      ) : null}
    </>
  );
}

function Control({ row, onSave }: { row: SettingRow; onSave: (k: string, v: unknown) => void | Promise<void> }) {
  const { text } = useTranslation();
  if (row.widget === "status") {
    const ok = !!row.value;
    return ok ? (
      <Badge variant="success" dot>{text("Configured", "已配置")}</Badge>
    ) : (
      <span className="text-fs-xs text-text-muted">{text("Not configured", "未配置")}</span>
    );
  }
  if (row.set !== undefined) return <SecretControl row={row} onSave={onSave} />;
  if (row.widget === "toggle") {
    return (
      <Switch
        aria-label={text(row.label, row.label_zh || row.label)}
        checked={!!row.value}
        onCheckedChange={(v) => onSave(row.key, v)}
      />
    );
  }
  if (row.widget === "enum") {
    return (
      <SimpleSelect
        label={text(row.label, row.label_zh || row.label)}
        value={String(row.value)}
        onValueChange={(value) => onSave(row.key, value)}
        options={(row.choices || []).map((c) => {
          const localized = row.choice_labels?.[c];
          return {
            value: c,
            label: localized ? text(localized.en, localized.zh) : c,
          };
        })}
      />
    );
  }
  if (row.key === "auto_model.exclude") {
    return <AutoModels excluded={row.value} onSave={(refs) => onSave(row.key, refs)} />;
  }
  if (isJsonField(row)) {
    const initial = row.value === null || row.value === undefined
      ? "null"
      : typeof row.value === "object"
        ? JSON.stringify(row.value, null, 2)
        : String(row.value);
    return (
      <Textarea
        aria-label={text(row.label, row.label_zh || row.label)}
        spellCheck={false}
        data-kind="json"
        defaultValue={initial}
        className="min-h-20 font-mono"
        onBlur={(e) => {
          if (e.target.value !== initial) onSave(row.key, e.target.value);
        }}
      />
    );
  }
  if (row.key === GLOSSARY) {
    const terms = String(row.value ?? "");
    return (
      <Textarea
        key={terms}
        aria-label={text(row.label, row.label_zh || row.label)}
        spellCheck={false}
        defaultValue={terms}
        placeholder={text("Umsatz = revenue", "Umsatz = 营业收入")}
        className="min-h-20"
        onBlur={(e) => {
          if (e.target.value !== terms) onSave(row.key, e.target.value);
        }}
      />
    );
  }
  // Plain text input — a port number is typed, not nudged one at a time,
  // so no <input type="number"> spinner arrows; numbers get the numeric
  // keyboard. Text values (bind address) stay left-aligned monospace.
  const isNumber = row.widget === "number";
  const initial = String(row.value ?? "");
  return (
    <Input
      // A new value (one setting's default can follow another's value) is shown at once.
      key={initial}
      type="text"
      aria-label={text(row.label, row.label_zh || row.label)}
      inputMode={isNumber ? "numeric" : undefined}
      spellCheck={false}
      data-kind={isNumber ? "number" : "text"}
      defaultValue={initial}
      className={isNumber ? undefined : "font-mono"}
      onBlur={(e) => {
        if (e.target.value !== initial) onSave(row.key, e.target.value);
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter") (e.target as HTMLInputElement).blur();
      }}
    />
  );
}
