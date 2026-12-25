"use client";

/**
 * Web-search provider settings — pick + configure backends like
 * Tavily, Exa, DuckDuckGo. Originally a 526-line single file;
 * split into one file per subcomponent for maintainability.
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import { LayoutGroup } from "framer-motion";
import { ArrowLeft } from "lucide-react";

import { SettingsPage } from "../settings-ui";
import { SchemaSettings } from "../sections/schema-settings";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import styles from "../providers/provider-pane.module.css";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { ManageEmptyState } from "@/components/ui/manage-page";
import { SearchInput } from "@/components/ui/search-input";
import { dropAddressParam, useAddressParam } from "@/lib/nav/address-param";
import { jsonFetch } from "@/lib/net/fetch-client";
import { invalidate, refreshSettings, setCachedSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { useTranslation } from "@/lib/i18n";
import { SEARCH_PROVIDERS_URL } from "@/lib/settings/settings-urls";
import { SearchProviderDetail } from "./detail";
import { SearchProviderItem } from "./item";
import type { SearchProvider } from "./types";

type SearchProviderList = { providers?: SearchProvider[]; default?: string | null };

const NO_PROVIDERS: SearchProvider[] = [];

export function SearchProvidersSection() {
  const { t, text } = useTranslation();
  // Kept across visits and read as Settings opens: the list shows at once.
  const data = useSettingsData<SearchProviderList>(SEARCH_PROVIDERS_URL);
  const providers = data?.providers ?? NO_PROVIDERS;
  const defaultId = data?.default ?? null;
  const [picked, setPicked] = useState<string | null>(null);
  const [mobileView, setMobileView] = useState<"list" | "detail">("list");
  const [search, setSearch] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [segment, setSegment] = useState<"backends" | "research">("backends");
  // ?show=research opens that segment: links to the research settings come here.
  const asksSegment = useAddressParam("show") === "research";
  const [followed, setFollowed] = useState(false);
  if (followed !== asksSegment) {
    setFollowed(asksSegment);
    if (asksSegment) setSegment("research");
  }
  useEffect(() => { if (asksSegment) dropAddressParam("show"); }, [asksSegment]);
  const subnav = (
    <Tabs value={segment} onValueChange={(value) => setSegment(value as typeof segment)}>
      <TabsList aria-label={text("Section", "分区")}>
        <TabsTrigger value="backends" className="px-3">{text("Search backends", "搜索后端")}</TabsTrigger>
        <TabsTrigger value="research" className="px-3">{text("Research", "研究")}</TabsTrigger>
      </TabsList>
    </Tabs>
  );

  // Until a row is picked: the configured default, then the first available
  // backend, then the first row. Picking ``list[0]`` blindly lands on Tavily
  // (priority 100) which is typically un-configured — confusing.
  const selectedId = picked ?? (
    defaultId && providers.some((p) => p.id === defaultId) ? defaultId
      : providers.find((p) => p.available)?.id ?? providers[0]?.id ?? null
  );
  const setSelectedId = setPicked;

  const load = useCallback(() => refreshSettings(SEARCH_PROVIDERS_URL).then(() => {}), []);

  const setDefault = useCallback(async (id: string | null) => {
    setSaving(true);
    setError(null);
    try {
      await jsonFetch("/api/search-providers/default", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider: id }),
      });
      // Refresh `is_default` flags on every row, then read the list again.
      setCachedSettings<SearchProviderList>(SEARCH_PROVIDERS_URL, (prev) => prev && {
        ...prev,
        default: id,
        providers: (prev.providers ?? []).map((p) => ({ ...p, is_default: p.id === id })),
      });
      invalidate(SEARCH_PROVIDERS_URL);
    } catch {
      setError(text("Could not save the search provider. Retry after reconnecting.", "无法保存搜索后端，请在重新连接后重试。"));
    } finally {
      setSaving(false);
    }
  }, [text]);

  const matches = useCallback(
    (p: SearchProvider) =>
      !search.trim() ||
      p.name.toLowerCase().includes(search.toLowerCase()) ||
      p.id.toLowerCase().includes(search.toLowerCase()),
    [search],
  );

  const { active, inactive } = useMemo(() => {
    const visible = providers.filter(matches).sort((a, b) => a.priority - b.priority);
    return {
      active: visible.filter((p) => p.available),
      inactive: visible.filter((p) => !p.available),
    };
  }, [providers, matches]);

  const selected = providers.find((p) => p.id === selectedId);

  if (segment === "research") return (
    <SettingsPage
      title={t("settings.tab.search")}
      description={text(
        "For /research: a plan, a report with numbered sources, and what each research may spend at most. The change holds for the next one.",
        "用于 /research：先计划，再写带编号来源的报告，并限制每次研究的用量。修改对下一次研究生效。",
      )}
      subnav={subnav}
    >
      <SchemaSettings group="Research" />
    </SettingsPage>
  );

  return (
    <SettingsPage
      title={t("settings.tab.search")}
      subnav={subnav}
      description={text(
        "Pick which backend handles web_search calls. Most need an API key; DuckDuckGo needs none and answers when no other backend does.",
        "选择由哪个后端处理 web_search 调用。多数需要 API key；DuckDuckGo 不需要，其他后端都没有结果时用它。",
      )}
      bodyClassName="gap-0 overflow-hidden p-0"
      wide
    >
      {error && <p role="alert" className="border-b border-border px-5 py-3 text-fs-sm text-destructive">{error}</p>}
      {data ? (
        <div className={`${styles.providersLayoutWrap} h-full min-h-0`}>
          <div className={styles.providersLayout} data-mobile-view={mobileView}>
            <div className={styles.providersSidebar}>
              <div className="p-[0_0_8px]">
                <div className="flex items-center w-full min-w-0">
                  <div className="w-full min-w-0">
                    <SearchInput
                      placeholder={text("Search backends...", "搜索后端...")}
                      value={search}
                      onChange={setSearch}
                    />
                  </div>
                </div>
              </div>
              <LayoutGroup id="search-providers">
                <div className={`${styles.providerListItems} flex flex-col gap-[1px]`}>
                  {active.length > 0 && (
                    <>
                      <div className={styles.providersGroupLabel}>{text("Available", "可用")}</div>
                      {active.map((p) => (
                        <SearchProviderItem
                          key={p.id}
                          p={p}
                          active={selectedId === p.id}
                          onSelect={() => { setSelectedId(p.id); setMobileView("detail"); }}
                        />
                      ))}
                    </>
                  )}
                  {inactive.length > 0 && (
                    <>
                      <div className={styles.providersGroupLabel}>{text("Not configured", "未配置")}</div>
                      {inactive.map((p) => (
                        <SearchProviderItem
                          key={p.id}
                          p={p}
                          active={selectedId === p.id}
                          onSelect={() => { setSelectedId(p.id); setMobileView("detail"); }}
                        />
                      ))}
                    </>
                  )}
                  {active.length === 0 && inactive.length === 0 && (
                    <ManageEmptyState
                      compact
                      dense
                      title={text("No matching backends", "没有匹配的搜索后端")}
                      description={text("Try another backend name.", "换一个搜索后端名称试试。")}
                    />
                  )}
                </div>
              </LayoutGroup>
            </div>

            <div className={styles.detail}>
              <div className={styles.mobileBackBar}>
                <Button type="button" variant="ghost" size="sm" onClick={() => setMobileView("list")}>
                  <ArrowLeft size={14} aria-hidden="true" />
                  {text("Backends", "搜索后端")}
                </Button>
              </div>
              {selected ? (
                <SearchProviderDetail
                  provider={selected}
                  defaultId={defaultId}
                  saving={saving}
                  onSetDefault={setDefault}
                  onChanged={load}
                />
              ) : (
                <div className={`${styles.detailSurface} flex flex-col gap-[16px] min-w-0 p-[16px_20px_20px]`}>
                  <div className={styles.detailEmpty}>
                    {text("Select a search backend on the left", "选择左侧搜索后端")}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      ) : (
        <DelayedLoading delayMs={180} rows={4} className="p-6" />
      )}
    </SettingsPage>
  );
}
