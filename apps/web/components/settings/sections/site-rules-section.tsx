"use client";

/**
 * Settings → Browser → Websites: what the Agent may do on each website, and
 * whether it asks on sign-in and payment pages. A website is a pair of global
 * permission rules (lib/browser/site-rules.ts), so the same rules show in
 * Settings → Permissions. With no website listed nothing is asked or blocked.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { XIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ManageIconButton } from "@/components/ui/manage-page";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { retryDelay } from "@/lib/abilities/kept-read";
import { siteRows, type RuleLists, type SiteBehavior, type SiteRow } from "@/lib/browser/site-rules";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { refreshSettings, setCachedSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { SETTINGS_URL } from "@/lib/settings/settings-urls";
import type { SettingRow } from "@/lib/settings/system-page-queries";
import { SettingsRow, SettingsSection } from "../settings-ui";

const GLOBAL = "__global__";
const SENSITIVE = "computer_use.ask_on_sensitive_pages";

type Reply = RuleLists & { project_id?: string; status?: string; error?: string };
type SettingsReply = { settings?: SettingRow[] };

function request(action: string, payload: Record<string, unknown> = {}): Promise<Reply | null> {
  return wsRequest<Reply>(action, { scope: "global", project_id: GLOBAL, ...payload }, "permission_rules",
    (reply) => reply.project_id === GLOBAL, 10000, { requestId: true });
}

export function SiteRulesSection() {
  const { text } = useTranslation();
  const [rows, setRows] = useState<SiteRow[]>([]);
  const [host, setHost] = useState("");
  const [behavior, setBehavior] = useState<SiteBehavior>("ask");
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const busy = useRef(false);
  const settings = useSettingsData<SettingsReply>(SETTINGS_URL);
  const sensitive = settings?.settings?.find((row) => row.key === SENSITIVE)?.value === true;

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      for (let attempt = 0; !controller.signal.aborted; attempt++) {
        const reply = await request("list_permission_rules");
        if (controller.signal.aborted) return;
        if (reply && reply.status !== "error") {
          setRows(siteRows(reply));
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, retryDelay(attempt)));
      }
    })();
    const changed = (event: WindowEventMap["op:permission-rules"]) => {
      const reply = event.detail as Reply;
      if (reply?.project_id === GLOBAL && reply.status !== "error") setRows(siteRows(reply));
    };
    window.addEventListener("op:permission-rules", changed);
    return () => {
      controller.abort();
      window.removeEventListener("op:permission-rules", changed);
    };
  }, []);

  const save = useCallback(async (site: string, next: SiteBehavior | "") => {
    if (busy.current) return false;
    busy.current = true;
    setPending(true);
    setError("");
    try {
      const reply = await request("set_site_rule", { host: site, behavior: next });
      if (!reply || reply.status === "error") {
        setError(reply?.error?.startsWith("Enter a website")
          ? text("Enter a website such as example.com.", "请输入网站，例如 example.com。")
          : reply?.error || text("Not saved. Try again after reconnecting.", "未保存。请在恢复连接后重试。"));
        return false;
      }
      setRows(siteRows(reply));
      return true;
    } finally {
      busy.current = false;
      setPending(false);
    }
  }, [text]);

  async function add() {
    if (host.trim() && await save(host.trim(), behavior)) setHost("");
  }

  async function setSensitive(on: boolean) {
    setCachedSettings<SettingsReply>(SETTINGS_URL, (previous) => previous && {
      ...previous,
      settings: (previous.settings ?? []).map((row) => (row.key === SENSITIVE ? { ...row, value: on } : row)),
    });
    await jsonFetch(SETTINGS_URL, { method: "POST", body: JSON.stringify({ key: SENSITIVE, value: on }) })
      .catch(() => setError(text("Not saved. Try again after reconnecting.", "未保存。请在恢复连接后重试。")));
    await refreshSettings(SETTINGS_URL);
  }

  const name = (value: SiteBehavior | null) => value === "allow" ? text("Allow", "允许")
    : value === "ask" ? text("Ask", "询问")
      : value === "deny" ? text("Block", "阻止") : text("No rule", "无规则");
  const options = (["allow", "ask", "deny"] as const).map((value) => ({ value, label: name(value) }));

  return (
    <SettingsSection
      className="scroll-mt-6"
      title={<span id="websites">{text("Websites", "网站")}</span>}
      description={text(
        "What the Agent may do on a website and its subdomains, in the built-in browser, your own browsers and when it reads a page as text. Websites not listed work as before.",
        "Agent 在某个网站及其子域名上可以做什么，适用于内置浏览器、你自己的浏览器，以及它把网页读成文字时。没有列出的网站不受影响。",
      )}
    >
      <SettingsRow
        htmlFor="ask-on-sensitive-pages"
        label={text("Ask on sign-in and payment pages", "登录页和付款页先询问")}
        description={text(
          "The Agent asks before it opens, reads or acts on such a page in a browser, in every permission mode. Websites set to Allow are not asked about.",
          "Agent 在浏览器里打开、读取或操作这类页面之前先询问，在每种权限模式下都是如此。设为“允许”的网站不询问。",
        )}
      >
        <Switch
          id="ask-on-sensitive-pages"
          data-setting={SENSITIVE}
          aria-label={text("Ask on sign-in and payment pages", "登录页和付款页先询问")}
          checked={sensitive}
          disabled={!settings}
          onCheckedChange={(on) => void setSensitive(on)}
        />
      </SettingsRow>
      {rows.map((row) => (
        <SettingsRow
          key={row.host}
          label={row.host}
          description={row.browser === row.fetch ? undefined : text(
            `Browsers: ${name(row.browser)}. Pages read as text: ${name(row.fetch)}. Choosing one sets both.`,
            `浏览器：${name(row.browser)}。读成文字的网页：${name(row.fetch)}。选择后两者一起设置。`,
          )}
        >
          <SimpleSelect
            size="sm"
            value={row.browser ?? row.fetch ?? "ask"}
            disabled={pending}
            onValueChange={(value) => void save(row.host, value)}
            aria-label={text(`Rule for ${row.host}`, `${row.host} 的规则`)}
            options={options}
          />
          <ManageIconButton
            label={text(`Remove ${row.host}`, `删除 ${row.host}`)}
            tooltip={text("Remove", "删除")}
            disabled={pending}
            danger
            onClick={() => void save(row.host, "")}
          >
            <XIcon />
          </ManageIconButton>
        </SettingsRow>
      ))}
      <SettingsRow
        stacked
        label={text("Add a website", "添加网站")}
        description={error ? <span role="alert" className="text-danger-soft">{error}</span> : undefined}
      >
        <div className="flex flex-wrap gap-2">
          <Input
            className="min-w-48 flex-1"
            value={host}
            disabled={pending}
            onChange={(event) => setHost(event.target.value)}
            onKeyDown={(event) => { if (event.key === "Enter") void add(); }}
            placeholder="example.com"
            aria-label={text("Website", "网站")}
          />
          <SimpleSelect
            value={behavior}
            disabled={pending}
            onValueChange={setBehavior}
            aria-label={text("Rule", "规则")}
            options={options}
          />
          <Button variant="elevated" disabled={pending || !host.trim()} onClick={() => void add()}>
            {text("Add", "添加")}
          </Button>
        </div>
      </SettingsRow>
    </SettingsSection>
  );
}
