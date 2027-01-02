"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { RefreshCw } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Breadcrumb, BreadcrumbItem, BreadcrumbLink, BreadcrumbList, BreadcrumbPage, BreadcrumbSeparator } from "@/components/ui/breadcrumb";
import { Button } from "@/components/ui/button";
import { Turning } from "@/components/ui/spinner";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { ManageEmptyState } from "@/components/ui/manage-page";
import { Switch } from "@/components/ui/switch";
import { HoverTip } from "@/components/ui/tooltip";
import { SettingsHeading } from "@/components/settings/settings-ui";
import { useTranslation } from "@/lib/i18n";
import { agoText } from "@/lib/i18n/format";
import { errorDetailText } from "@/lib/net/error-text";
import { refreshSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { protocolLabel } from "@/lib/settings/provider-config";
import type { ProviderStatus, ProviderUsage } from "@/lib/settings/provider-status.generated";
import { providerConfigUrl, providerModelsUrl, providerUsageUrl } from "@/lib/settings/settings-urls";
import { settingsSend } from "@/lib/settings/settings-request";
import { cn } from "@/lib/utils";

import { BaseUrl } from "./auth/base-url";
import { Connectivity } from "./auth/connectivity";
import { CliInfo, SetupHint } from "./auth/setup-hint";
import { AddModelSection } from "./detail/add-model-section";
import { credentialUrl, readCredentials } from "./detail/credential-model";
import { CredentialsSection, type CredentialFix } from "./detail/credentials-section";
import { LocalServerSection } from "./detail/local-server-section";
import { RemoteAddresses, RemoteQuotas, RemoteSelfNotice, RemoteSharing, useRemoteProvider } from "./detail/remote-settings";
import { UsagePanel } from "./detail/usage-panel";
import { ProviderIcon } from "./icons/provider-icon";
import { ModelList } from "./model-list";
import { providerUpdatedAt } from "./status/model";
import { HealthChip } from "./status/parts";
import styles from "./status/status.module.css";
import type { Model, Provider } from "./types";

/** What reading a provider's models answers. */
interface ModelsReply { models?: Model[] }

/** What asking the provider for its model list answers. */
interface FetchModelsReply { fetched?: number; error?: unknown }

/** One provider's page (design §5): back to the list, its name, health,
 *  when its status was read and Refresh, the on switch; its credentials;
 *  usage; the models table; Remove provider at the foot. */
interface DetailProps {
  provider: Provider;
  status?: ProviderStatus | null;
  /** The fix a card sent here (Sign in again, Replace key). */
  fix?: CredentialFix | null;
  onBack?: () => void;
  onRefresh?: () => void | Promise<void>;
  onToggle: (enabled: boolean) => void;
  onChanged: () => void;
  onDeleted?: () => void;
}

export function Detail(props: DetailProps) {
  return <ProviderDetail key={`${props.provider.id}:${!!props.provider.remote_openprogram}`} {...props} />;
}

function ProviderDetail({
  provider,
  status = null,
  fix = null,
  onBack,
  onRefresh,
  onToggle,
  onChanged,
  onDeleted,
}: DetailProps) {
  const { text } = useTranslation();
  const isRemote = !!provider.remote_openprogram;
  const remote = useRemoteProvider(provider.id, isRemote);
  // Reopening a provider uses cached models while it refreshes.
  const modelsUrl = provider.kind === "cli" ? null : providerModelsUrl(provider.id);
  const models = useSettingsData<ModelsReply>(modelsUrl)?.models;
  // The usage panel's own read (30 days by day and model) also gives each
  // model's 30-day spend: one request serves both.
  const usage = useSettingsData<ProviderUsage>(providerUsageUrl(provider.id, 30));
  const spend = useMemo(
    () => Object.fromEntries((usage?.models ?? []).map((m) => [m.model_id, m.list_price_usd])),
    [usage],
  );
  // A subscription's calls are covered by the plan: their list price is not what was paid.
  const included = !!usage?.totals?.included;
  const [fetchStatus, setFetchStatus] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const reloadModels = useCallback(async () => {
    if (modelsUrl) await refreshSettings(modelsUrl);
  }, [modelsUrl]);

  useEffect(() => {
    const onModels = (event: Event) => {
      const changed = (event as CustomEvent<{ provider?: string }>).detail?.provider;
      if (!changed || changed === provider.id) void reloadModels();
    };
    window.addEventListener("op:provider-models-changed", onModels);
    return () => window.removeEventListener("op:provider-models-changed", onModels);
  }, [provider.id, reloadModels]);

  const changed = useCallback(() => { void reloadModels(); onChanged(); }, [reloadModels, onChanged]);

  async function fetchModels() {
    setFetchStatus(text("Fetching…", "获取中…"));
    try {
      const r = await fetch(`/api/providers/${encodeURIComponent(provider.id)}/fetch-models`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      const d = await r.json() as FetchModelsReply;
      if (d.error) { setFetchStatus(text("Failed: ", "失败：") + errorDetailText(d.error, String(r.status))); return; }
      const fetched = Number(d.fetched ?? 0);
      setFetchStatus(text(`Fetched ${fetched}`, `已获取 ${fetched} 个`));
      changed();
    } catch (e) {
      setFetchStatus(text("Failed: ", "失败：") + (e as Error).message);
    }
  }

  /** A custom provider is deleted; any other provider loses its saved keys
   *  and sign-ins and is switched off, so it leaves the connected list. */
  async function removeProvider() {
    if (!(await confirmAction({
      title: text(`Remove ${provider.label}?`, `移除 ${provider.label}？`),
      description: provider.custom
        ? text("The provider and its models are deleted.", "这个服务商和它的模型会被删除。")
        : text("Its saved keys and sign-ins are deleted from this computer and it is switched off.", "这台电脑上保存的密钥和登录信息会被删除，并停用它。"),
      confirmLabel: text("Remove", "移除"),
      destructive: true,
    }))) return;
    const failure = text("Could not remove this provider.", "无法移除这个服务商。");
    const id = encodeURIComponent(provider.id);
    if (provider.custom) {
      if ((await settingsSend(`/api/providers/custom/${id}`, { method: "DELETE", failure })) === null) return;
    } else {
      try {
        const list = await readCredentials(provider.id);
        for (const c of list.credentials) {
          if ((await settingsSend(credentialUrl(provider.id, c.id), { method: "DELETE", failure })) === null) return;
        }
      } catch { /* nothing saved to remove */ }
      if ((await settingsSend(`/api/providers/${id}/toggle`, { body: { enabled: false }, failure })) === null) return;
    }
    onDeleted?.();
  }

  async function refresh() {
    if (!onRefresh) return;
    setRefreshing(true);
    try {
      await onRefresh();
      if (provider.local) await refreshSettings(providerConfigUrl(provider.id));
    } finally { setRefreshing(false); }
  }

  const now = Date.now() / 1000;
  const updated = status ? providerUpdatedAt(status) : null;
  const hasKeys = !!provider.api_key_env || (provider.login_methods?.length ?? 0) > 0 || !!provider.local;

  return (
    <div className={styles.detail}>
      {onBack ? (
        <Breadcrumb>
          <BreadcrumbList>
            <BreadcrumbItem>
              <BreadcrumbLink asChild><button type="button" onClick={onBack}>{text("Model Services", "模型服务")}</button></BreadcrumbLink>
            </BreadcrumbItem>
            <BreadcrumbSeparator />
            <BreadcrumbItem><BreadcrumbPage>{provider.label}</BreadcrumbPage></BreadcrumbItem>
          </BreadcrumbList>
        </Breadcrumb>
      ) : null}
      <div className="flex flex-wrap items-center gap-[12px]">
        <ProviderIcon id={provider.id} size={32} />
        <h2 className={styles.detailTitle}>{provider.label}</h2>
        {status ? <HealthChip health={status.health} /> : null}
        <span className="flex-1" />
        {updated ? (
          <span className={cn(styles.xs, styles.muted)}>{text("Updated ", "更新于 ")}{agoText(text, updated, now)}</span>
        ) : null}
        {onRefresh ? (
          <HoverTip label={text("Read the sign-in, quota and health again", "重新读取登录、额度和状态")}>
            <Button variant="ghost" size="icon-sm" aria-label={text("Refresh", "刷新")} disabled={refreshing} onClick={() => void refresh()}>
              <Turning active={refreshing}><RefreshCw /></Turning>
            </Button>
          </HoverTip>
        ) : null}
        <Switch checked={provider.enabled} onCheckedChange={onToggle} aria-label={text("Enable this provider", "启用这个服务商")} />
      </div>

      {isRemote ? <RemoteSelfNotice remote={remote} onChanged={changed} /> : null}

      {/* How to connect, until the provider has a credential: the list says the rest. */}
      {provider.setup_hint && (provider.local || !provider.configured) ? (
        <SetupHint key={`${provider.id}:setup`} hint={provider.setup_hint} configured={!!provider.configured} local={!!provider.local} />
      ) : null}

      {hasKeys ? (
        <CredentialsSection key={`${provider.id}:credentials`} provider={provider} consoleUrl={status?.console_url ?? null} fix={fix} onChanged={changed} />
      ) : null}

      {provider.api_key_env || provider.local || isRemote ? (
        <section className="flex flex-col gap-3" aria-label={text("Endpoint", "接口地址")}>
          <SettingsHeading
            title={text("Endpoint", "接口地址")}
            action={(provider.custom || provider.local) && protocolLabel(provider.api, text) ? (
              <Badge variant="secondary" data-protocol={provider.api}>
                {protocolLabel(provider.api, text)}
              </Badge>
            ) : undefined}
          />
          <BaseUrl
            key={`${provider.id}:base-url`}
            provider={provider}
            onChanged={() => {
              changed();
              if (provider.local) void refreshSettings(providerConfigUrl(provider.id));
              if (isRemote) void remote.reload();
            }}
          />
          {isRemote ? <RemoteAddresses remote={remote} /> : null}
        </section>
      ) : null}

      {provider.local ? (
        <LocalServerSection key={`${provider.id}:local-server`} provider={provider} onChanged={changed} />
      ) : null}

      {isRemote ? <RemoteSharing remote={remote} name={provider.label} onChanged={changed} /> : null}

      <UsagePanel key={`${provider.id}:usage`} providerId={provider.id} status={status} />
      {isRemote ? <RemoteQuotas remote={remote} /> : null}

      {provider.local || provider.id === "google-vertex" || provider.id === "google-vertex-anthropic" ? (
        <Connectivity key={`${provider.id}:check`} providerId={provider.id} local={!!provider.local} />
      ) : null}

      {(provider.custom || provider.local) && provider.kind !== "cli" ? (
        <AddModelSection key={`${provider.id}:add-model`} provider={provider} onAdded={changed} />
      ) : null}

      {provider.kind === "cli" ? (
        <CliInfo provider={provider} />
      ) : !models ? null : models.length > 0 ? (
        <ModelList key={`${provider.id}:models`} provider={provider} models={models} spend={spend} included={included || !!status?.spend.included} defaultModel={status?.default_model ?? null} onReload={changed} />
      ) : (
        <section className="flex flex-col gap-3" aria-label={text("Models", "模型")}>
          <SettingsHeading title={text("Models", "模型")} />
          <ManageEmptyState compact title={text("No models yet", "还没有模型")} description={fetchStatus ?? undefined}
            action={provider.supports_fetch ? <Button size="sm" onClick={() => void fetchModels()}>{text("Fetch models", "获取模型")}</Button> : undefined} />
        </section>
      )}

      <div className="flex justify-end">
        <Button variant="destructive" size="sm" onClick={() => void removeProvider()}>
          {text("Remove provider", "移除服务商")}
        </Button>
      </div>
    </div>
  );
}
