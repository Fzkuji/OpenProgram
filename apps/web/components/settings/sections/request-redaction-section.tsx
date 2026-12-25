"use client";

/**
 * Settings → Model Services → Behavior → Hidden secrets: how much request
 * redaction hid and what, entries of the user's own, and the values the model
 * may see (/api/request-redaction, openprogram/operations/request_redaction.py).
 * No value is shown or sent back; one is only typed in to be hidden.
 */
import { useEffect, useRef, useState } from "react";
import { XIcon } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ManageIconButton } from "@/components/ui/manage-page";
import { SecretInput } from "@/components/ui/secret-input";
import { SimpleSelect } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { useChanged } from "@/lib/net/ws/changes";
import { refreshSettings, setCachedSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import {
  agentText, changeRedaction, checkText, placeText, redactionError, type FoundSecret, type OwnEntry, type RedactionOverview,
} from "@/lib/settings/request-redaction";
import { REQUEST_REDACTION_URL } from "@/lib/settings/settings-urls";
import { SettingsRow, SettingsSection } from "../settings-ui";

const LAST = { dateStyle: "medium", timeStyle: "short" } as const;
const WHEN = { en: new Intl.DateTimeFormat(undefined, LAST), zh: new Intl.DateTimeFormat("zh-CN", LAST) };

export function RequestRedactionSection() {
  const { text, locale } = useTranslation();
  const view = useSettingsData<RedactionOverview>(REQUEST_REDACTION_URL);
  const [kind, setKind] = useState<OwnEntry["kind"]>("value");
  const [name, setName] = useState("");
  const [entry, setEntry] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [sample, setSample] = useState("");
  const [found, setFound] = useState<FoundSecret[] | string | null>(null);
  const place = useRef<HTMLSpanElement>(null);
  useChanged("hidden_secrets", () => refreshSettings(REQUEST_REDACTION_URL));

  const loaded = !!view;
  useEffect(() => {
    if (loaded && window.location.hash === "#request-redaction") place.current?.scrollIntoView({ block: "start" });
  }, [loaded]);

  if (!view) return null;

  const change = async (path: string, body?: unknown, method = "POST") => {
    setBusy(true);
    setError("");
    try {
      const next = await changeRedaction(path, body, method);
      setCachedSettings<RedactionOverview>(REQUEST_REDACTION_URL, next);
      return true;
    } catch (failure) {
      const why = redactionError(failure, text);
      if (path === "own") setError(why);
      else showToast(why, { tone: "error" });
      return false;
    } finally {
      setBusy(false);
    }
  };
  const add = async () => {
    if (!busy && entry.trim() && await change("own", { name: name.trim(), kind, text: entry })) {
      setName("");
      setEntry("");
    }
  };
  const check = async () => {
    if (busy || !sample.trim()) return;
    setBusy(true);
    try {
      setFound((await checkText(sample)).found);
    } catch (failure) {
      setFound(redactionError(failure, text));
    } finally {
      setBusy(false);
    }
  };
  const when = (at: number) => WHEN[locale].format(at * 1000);
  const named = (row: { label: string; label_zh: string; name: string }) => (
    <span className="flex min-w-0 flex-wrap items-baseline gap-x-2">
      {text(row.label, row.label_zh)}
      {row.name ? <code className="font-mono text-fs-xs text-text-muted">{row.name}</code> : null}
    </span>
  );
  const { summary } = view;

  return (
    <SettingsSection
      className="scroll-mt-6"
      title={<span id="request-redaction" ref={place}>{text("Hidden secrets", "已隐去的密钥")}</span>}
      description={text(
        "What went to model providers as a placeholder. A list shows kinds and names, never a value.",
        "以占位符发给模型服务商的内容。列表只显示种类和名称，不显示值。",
      )}
    >
      {view.problem ? (
        <SettingsRow
          label={text("Your entries and allowed values have no effect", "你的条目和允许的值没有生效")}
          description={<span role="alert" className="break-words text-danger-soft">
            {text(`Their file cannot be read. Restore it from a backup, or move it away to start again. ${view.problem}`,
              `无法读取保存它们的文件。请从备份恢复该文件，或将其移走后重新添加。${view.problem}`)}
          </span>}
        />
      ) : null}
      <SettingsRow
        label={text(`Last ${summary.days} days`, `最近 ${summary.days} 天`)}
        description={summary.values
          ? text(`Replaced ${summary.values === 1 ? "once" : `${summary.values} times`} in ${summary.requests} ${summary.requests === 1 ? "request" : "requests"}`, `在 ${summary.requests} 个请求里替换了 ${summary.values} 次`)
            + (summary.different ? text(`, ${summary.different} different ${summary.different === 1 ? "value" : "values"}`, `，共 ${summary.different} 个不同的值`) : "")
          : view.enabled ? text("Nothing had to be hidden.", "没有需要隐去的内容。")
            : text("Redact secrets in requests is off: requests hold the real values.", "“隐去请求里的密钥”已关闭：请求包含真实值。")}
      >
        <span className="flex flex-wrap justify-end gap-1.5">
          {summary.kinds.slice(0, 6).map((row) => (
            <Badge key={row.kind} variant="secondary">{text(row.label, row.label_zh)} · {row.amount}</Badge>
          ))}
        </span>
      </SettingsRow>
      {view.recent.slice(0, 5).map((row) => (
        <SettingsRow key={row.placeholder} label={named(row)}
          description={[agentText(row, text), placeText(row.place, text), when(row.last)].filter(Boolean).join(" · ")}>
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => void change("allowed", { id: row.id })}
            aria-label={text(`Always show ${row.name || row.label} to the model`, `始终让模型看到 ${row.name || row.label_zh}`)}>
            {text("Always show", "始终可见")}
          </Button>
        </SettingsRow>
      ))}
      {view.allowed.map((row) => (
        <SettingsRow key={row.id} label={named(row)}
          description={row.scope === "always"
            ? text("Providers get the real value, in every conversation.", "服务商收到真实值，适用于所有会话。")
            : text(`Providers get the real value in ${row.project_name}.`, `在 ${row.project_name} 中，服务商收到真实值。`)}>
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => void change(`allowed/${row.id}`, undefined, "DELETE")}
            aria-label={text(`Hide ${row.name || row.label} again`, `重新隐去 ${row.name || row.label_zh}`)}>
            {text("Hide again", "重新隐去")}
          </Button>
        </SettingsRow>
      ))}
      {view.own.map((row) => (
        <SettingsRow key={row.id} label={row.name || text("Unnamed entry", "未命名条目")}
          description={row.unreadable
            ? <span className="text-danger-soft">{text("Hides nothing: it cannot be decrypted. Remove it and add it again.", "没有隐去任何内容：无法解密。请删除后重新添加。")}</span>
            : <>{row.kind === "pattern"
              ? <>{text("Hides ", "隐去 ")}<code className="font-mono">{row.pattern}</code></>
              : text(`Hides a value of ${row.length} characters`, `隐去一个 ${row.length} 个字符的值`)} · {when(row.created)}</>}>
          <ManageIconButton
            label={text(`Remove ${row.name || "entry"}`, `删除 ${row.name || "条目"}`)}
            tooltip={text("Remove", "删除")}
            disabled={busy}
            danger
            onClick={() => void change(`own/${row.id}`, undefined, "DELETE")}
          >
            <XIcon />
          </ManageIconButton>
        </SettingsRow>
      ))}
      <SettingsRow
        stacked
        label={text("Hide something of your own", "隐去你自己的内容")}
        description={error ? <span role="alert" className="text-danger-soft">{error}</span> : (kind === "value"
          ? text("This value is hidden wherever it stands. It is stored in this profile like an API key and is not shown again.",
            "这个值无论出现在哪里都会被隐去。它像 API key 一样保存在这个配置里，之后不再显示。")
          : text("* stands for any run of letters, digits, - and _, ? for one of them, as in acme_live_*.",
            "* 代表任意一串字母、数字、- 和 _，? 代表其中一个，例如 acme_live_*。"))}
      >
        <form className="flex flex-wrap gap-2" autoComplete="off" onSubmit={(event) => { event.preventDefault(); void add(); }}>
          <SimpleSelect
            value={kind}
            disabled={busy}
            onValueChange={(next) => { setKind(next); setEntry(""); }}
            aria-label={text("What to hide", "隐去什么")}
            options={[{ value: "value", label: text("A value", "一个值") }, { value: "pattern", label: text("A pattern", "一种模式") }]}
          />
          <Input type="text" className="min-w-32 flex-1" value={name} disabled={busy} maxLength={80}
            onChange={(event) => setName(event.target.value)}
            placeholder={text("Name, such as Customer number", "名称，例如 客户编号")} aria-label={text("Name", "名称")} />
          <div className="min-w-48 flex-1">
            {kind === "value" ? (
              <SecretInput value={entry} disabled={busy} onChange={(event) => setEntry(event.target.value)}
                placeholder={text("Value", "值")} aria-label={text("Value to hide", "要隐去的值")} />
            ) : (
              <Input type="text" value={entry} disabled={busy} spellCheck={false} onChange={(event) => setEntry(event.target.value)}
                placeholder="acme_live_*" aria-label={text("Pattern to hide", "要隐去的模式")} />
            )}
          </div>
          <Button type="submit" variant="elevated" disabled={busy || !entry.trim()}>{text("Add", "添加")}</Button>
        </form>
      </SettingsRow>
      <SettingsRow
        stacked
        label={text("Check a text", "检查一段文本")}
        description={text("Shows what a request would hide of it, with your own entries. The text is neither stored nor sent to a provider.",
          "显示请求会隐去其中哪些内容，包括你自己的条目。这段文本不会保存，也不会发给服务商。")}
      >
        <div className="flex flex-col items-start gap-2">
          <Textarea value={sample} disabled={busy} spellCheck={false} className="max-h-60 font-mono"
            onChange={(event) => { setSample(event.target.value); setFound(null); }}
            placeholder="DB_PASSWORD=…" aria-label={text("Text to check", "要检查的文本")} />
          <Button size="sm" variant="elevated" disabled={busy || !sample.trim()} onClick={() => void check()}>{text("Check", "检查")}</Button>
          <div role="status" className="flex flex-col gap-1 text-fs-sm text-text-muted">
            {typeof found === "string" ? <span className="text-danger-soft">{found}</span>
              : found?.length === 0 ? text("Nothing in it would be hidden.", "其中没有会被隐去的内容。")
                : found?.map((row, at) => (
                  <span key={at} className="flex flex-wrap items-baseline gap-x-2">
                    {text(`Line ${row.line}`, `第 ${row.line} 行`)}{named(row)}
                    {text(`${row.length} characters`, `${row.length} 个字符`)}
                  </span>
                ))}
          </div>
        </div>
      </SettingsRow>
      {summary.kept ? (
        <SettingsRow
          label={text("Values kept for sealed reasoning", "为加密推理保留的值")}
          description={text(
            `${summary.kept} values, encrypted, up to ${summary.kept_days} days after their last use. Reasoning only the provider can read may still name them after a restart.`,
            `${summary.kept} 个值，加密保存，最后一次使用后最多保留 ${summary.kept_days} 天。重启后，只有服务商能读的推理内容仍可能引用它们。`)}
        >
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => void change("forget")}>
            {text("Remove them", "删除这些值")}
          </Button>
        </SettingsRow>
      ) : null}
    </SettingsSection>
  );
}
