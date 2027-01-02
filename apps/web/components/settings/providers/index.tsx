"use client";

/**
 * Model Services settings (design: docs/reference/design/providers/provider-management.html).
 *
 * /settings/providers lists the connected providers as cards or compact
 * rows (the switch is remembered), one card or row per company with a
 * section per way it is connected, with Routing beside it; with nothing
 * connected it is the picker of popular providers. Add provider opens the
 * three-step dialog. /settings/providers/<id> is that provider's page.
 */
import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";
import { LayoutGrid, List, Plus, RefreshCw } from "lucide-react";

import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Turning } from "@/components/ui/spinner";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { HoverTip } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { agoText } from "@/lib/i18n/format";
import { dropAddressParam, useAddressParam } from "@/lib/nav/address-param";
import { pushPath } from "@/lib/nav/shallow-nav";
import { setProvidersView, useProvidersView, type ProvidersView } from "@/lib/prefs/providers-view";
import type { DetectedPaired, FixAction } from "@/lib/settings/provider-status.generated";
import { settingsSend } from "@/lib/settings/settings-request";
import { revalidateSettings } from "@/lib/prefs/settings-cache";

import { SettingsPage } from "../settings-ui";
import { AddProviderDialog, type AddStart } from "./add/add-provider-dialog";
import { choiceOf, DETECTED_URL, useAddData } from "./add/data";
import { STATUS_URL } from "./status/use-provider-status";
import { PickProvider } from "./add/pick";
import { Detail } from "./detail";
import { AddCredentialDialog } from "./detail/add-credential-dialog";
import { failingCredential } from "./detail/credential-model";
import type { CredentialFix } from "./detail/credentials-section";
import { RequestRedactionSection } from "../sections/request-redaction-section";
import { SchemaSettings } from "../sections/schema-settings";
import { RoutingOverview } from "./routing-overview";
import { Masonry } from "./status/masonry";
import { companyGroups, estimateCardHeight, updatedAt } from "./status/model";
import { CompanyCard } from "./status/provider-card";
import { ProviderRows } from "./status/provider-rows";
import styles from "./status/status.module.css";
import { useProviderStatus } from "./status/use-provider-status";
import { refreshAgentChip } from "./types";

// Re-export ApiKey for the search-providers page (the only other consumer).
export { ApiKey } from "./auth/api-key";
export type { Provider, Model } from "./types";

type Segment = "providers" | "routing" | "behavior";

export function ProvidersSection({ initialProviderId }: { initialProviderId?: string } = {}) {
  const { t, text } = useTranslation();
  const queryClient = useQueryClient();
  const { payload, refreshing, reload, refresh, refreshOne } = useProviderStatus();
  const { detected, catalogue, reload: reloadCatalogue } = useAddData();
  const view = useProvidersView();
  const [segment, setSegment] = useState<Segment>("providers");
  const [dialog, setDialog] = useState<{ open: boolean; start: AddStart }>({ open: false, start: { step: "pick" } });
  // Cleared after a removal so the page falls back to the list before the URL catches up.
  const [left, setLeft] = useState<string | null>(null);
  const selectedId = initialProviderId && initialProviderId !== left ? initialProviderId : null;
  // A card's Sign in again or Replace key opens the page on that credential.
  const [fix, setFix] = useState<(CredentialFix & { provider: string }) | null>(null);
  const [adding, setAdding] = useState<{ open: boolean; provider: string }>({ open: false, provider: "" });

  const openProvider = useCallback((id: string, action?: FixAction, credential?: string | null) => {
    setLeft(null);
    const keys = payload?.providers.find((p) => p.id === id)?.keys ?? [];
    setFix(action === "sign_in" || action === "replace_key" || action === "top_up"
      ? { provider: id, action, credential: credential ?? failingCredential(keys, action) }
      : null);
    pushPath(`/settings/providers/${encodeURIComponent(id)}`);
  }, [payload]);
  const showList = useCallback(() => { pushPath("/settings/providers"); }, []);
  const addCredential = useCallback((id: string) => setAdding({ open: true, provider: id }), []);
  // Local servers (Ollama, LM Studio…) start and stop without telling the
  // Worker, so opening the page or Add provider asks them again; what was
  // kept is drawn meanwhile, and an unchanged answer redraws nothing.
  useEffect(() => {
    void revalidateSettings(STATUS_URL, 15_000);
    void revalidateSettings(DETECTED_URL, 15_000);
  }, []);
  const openAdd = (start: AddStart = { step: "pick" }) => {
    void revalidateSettings(DETECTED_URL);
    setDialog({ open: true, start });
  };
  const connect = (id: string) => {
    const p = catalogue.find((c) => c.id === id);
    if (p) openAdd({ step: "connect", choice: choiceOf(p, detected) });
    else openProvider(id);
  };

  // ?show=behavior opens that segment: the model picker's "Models Auto uses" links here.
  const asksSegment = useAddressParam("show") === "behavior";
  const [followed, setFollowed] = useState(false);
  if (followed !== asksSegment) {
    setFollowed(asksSegment);
    if (asksSegment) setSegment("behavior");
  }
  useEffect(() => { if (asksSegment) dropAddressParam("show"); }, [asksSegment]);

  // ?add=1 (or ?add=<provider>) opens Add provider on arrival — the model
  // picker and the "no model" notice link here — and leaves the address clean.
  const catalogueReady = catalogue.length > 0;
  useEffect(() => {
    const wanted = new URLSearchParams(window.location.search).get("add");
    if (!wanted) return;
    if (wanted !== "1" && !catalogueReady) return;
    const url = new URL(window.location.href);
    url.searchParams.delete("add");
    window.history.replaceState(window.history.state, "", url);
    if (wanted === "1") openAdd();
    else connect(wanted);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs once per arrival
  }, [catalogueReady]);

  const reloadAll = useCallback(() => {
    void reload(true);
    void reloadCatalogue(true);
    void queryClient.invalidateQueries({ queryKey: ["models-enabled"] });
    refreshAgentChip();
  }, [reload, reloadCatalogue, queryClient]);

  async function toggleProvider(id: string, enabled: boolean) {
    await settingsSend(`/api/providers/${encodeURIComponent(id)}/toggle`, {
      body: { enabled },
      failure: text("Could not change this provider. Try again.", "无法更改这个服务商，请重试。"),
    });
    reloadAll();
  }

  const now = Date.now() / 1000;
  const connected = payload?.providers ?? [];
  const selected = selectedId ? catalogue.find((p) => p.id === selectedId) ?? null : null;
  const updated = payload ? updatedAt(connected, payload.generated_at) : 0;

  const dialogEl = (
    <AddProviderDialog
      open={dialog.open}
      start={dialog.start}
      detected={detected}
      catalogue={catalogue}
      onOpenChange={(open) => setDialog((d) => ({ ...d, open }))}
      onConnected={reloadAll}
      onOpenProvider={(id) => { setDialog((d) => ({ ...d, open: false })); reloadAll(); openProvider(id); }}
    />
  );
  const addingProvider = catalogue.find((p) => p.id === adding.provider) ?? null;
  const addingStatus = connected.find((p) => p.id === adding.provider) ?? null;
  const credentialDialog = addingProvider ? (
    <AddCredentialDialog
      open={adding.open}
      onOpenChange={(open) => setAdding((a) => ({ ...a, open }))}
      provider={addingProvider}
      intent={{ mode: "add", prefer: addingStatus?.billing === "subscription" ? "login" : "key" }}
      consoleUrl={addingStatus?.console_url ?? null}
      onDone={reloadAll}
    />
  ) : null;

  const [connectingPaired, setConnectingPaired] = useState<string | null>(null);

  const connectPaired = useCallback(async (row: DetectedPaired) => {
    setConnectingPaired(row.machine_id);
    try {
      const r = await fetch("/api/providers/remote-machine", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ machine_id: row.machine_id }),
      });
      const d = await r.json().catch(() => ({})) as { ok?: boolean; id?: string };
      if (r.ok && d.ok && d.id) {
        reloadAll();
        openProvider(d.id);
      }
    } finally {
      setConnectingPaired(null);
    }
  }, [openProvider, reloadAll]);

  if (selectedId) {
    return (
      <SettingsPage title={t("settings.tab.providers")} wide>
        {selected ? (
          <Detail
            key={selected.id}
            provider={selected}
            status={connected.find((p) => p.id === selected.id) ?? null}
            fix={fix?.provider === selected.id ? fix : null}
            onBack={showList}
            onRefresh={() => refreshOne(selected.id)}
            onToggle={(en) => void toggleProvider(selected.id, en)}
            onChanged={reloadAll}
            onDeleted={() => { setLeft(selected.id); reloadAll(); showList(); }}
          />
        ) : (
          <DelayedLoading delayMs={180} rows={4} />
        )}
        {dialogEl}
      </SettingsPage>
    );
  }

  const empty = payload !== null && connected.length === 0;
  const actions = (
    <div className="flex flex-wrap items-center justify-end gap-[8px]">
      {payload && !empty ? <span className={styles.updated}>{text("Updated ", "更新于 ")}{agoText(text, updated, now)}</span> : null}
      {!empty ? (
        <HoverTip label={text("Read every sign-in and quota again", "重新读取所有登录和额度")}>
          <Button variant="ghost" size="icon-sm" aria-label={text("Refresh", "刷新")} disabled={refreshing} onClick={() => void refresh()}>
            <Turning active={refreshing}><RefreshCw /></Turning>
          </Button>
        </HoverTip>
      ) : null}
      {segment === "providers" && !empty ? (
        <Tabs value={view} onValueChange={(v) => setProvidersView(v as ProvidersView)}>
          <TabsList aria-label={text("View", "视图")}>
            <HoverTip label={text("Cards", "卡片")}>
              <TabsTrigger value="cards" className="px-2" aria-label={text("Cards", "卡片")}><LayoutGrid /></TabsTrigger>
            </HoverTip>
            <HoverTip label={text("Rows", "列表")}>
              <TabsTrigger value="rows" className="px-2" aria-label={text("Rows", "列表")}><List /></TabsTrigger>
            </HoverTip>
          </TabsList>
        </Tabs>
      ) : null}
      <Button size="sm" onClick={() => openAdd()}><Plus aria-hidden="true" />{text("Add provider", "添加服务商")}</Button>
    </div>
  );

  const subnav = !empty ? (
    <Tabs value={segment} onValueChange={(v) => setSegment(v as Segment)}>
      <TabsList aria-label={text("Section", "分区")}>
        <TabsTrigger value="providers" className="px-3">{text("Providers", "服务商")}</TabsTrigger>
        <TabsTrigger value="routing" className="px-3">{text("Routing", "路由")}</TabsTrigger>
        <TabsTrigger value="behavior" className="px-3">{text("Behavior", "行为")}</TabsTrigger>
      </TabsList>
    </Tabs>
  ) : undefined;

  return (
    <SettingsPage
      title={t("settings.tab.providers")}
      subnav={subnav}
      actions={actions}
      wide
    >
      {empty ? (
        <div className="flex flex-col gap-[14px] w-full max-w-[640px] mx-auto mt-[24px]" data-empty>
          <h3 className={styles.emptyTitle}>{text("Connect a model provider", "连接一个模型服务商")}</h3>
          <PickProvider
            detected={detected}
            catalogue={catalogue}
            connectingPaired={connectingPaired}
            onPick={(choice) => openAdd({ step: "connect", choice })}
            onUseEnv={(row) => openAdd({ step: "env", row })}
            onConnectPaired={(row) => { void connectPaired(row); }}
            onCustom={() => openAdd({ step: "custom" })}
          />
        </div>
      ) : segment === "routing" ? (
        <RoutingOverview providers={catalogue} onSelectProvider={openProvider} />
      ) : segment === "behavior" ? (
        <>
          <SchemaSettings group="Models" />
          <RequestRedactionSection />
        </>
      ) : payload ? (
        <div className={styles.listWrap} data-view={view}>
          {view === "rows" ? (
            <ProviderRows providers={connected} now={now} onOpen={openProvider} onConnect={connect} />
          ) : (
            <Masonry items={companyGroups(connected)} keyOf={(g) => g.family} estimate={estimateCardHeight}>
              {(group) => <CompanyCard group={group} now={now} onOpen={openProvider} onConnect={connect} onAddCredential={addCredential} />}
            </Masonry>
          )}
        </div>
      ) : (
        <DelayedLoading delayMs={180} rows={4} />
      )}
      {dialogEl}
      {credentialDialog}
    </SettingsPage>
  );
}
