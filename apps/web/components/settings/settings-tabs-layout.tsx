"use client";

import { usePathname } from "next/navigation";
import {
  ArchiveRestore,
  Blocks,
  Bot,
  ChartNoAxesColumn,
  Brain,
  Ellipsis,
  HardDrive,
  History,
  Import,
  Keyboard,
  Mic,
  Package,
  Palette,
  RadioTower,
  Server,
  Search,
  Share2,
  ShieldCheck,
  SlidersHorizontal,
  Workflow,
} from "lucide-react";
import { Fragment, useEffect, useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import styles from "./settings-page.module.css";
import { useTranslation } from "@/lib/i18n";
import { useHidePersonal, useSimpleView } from "@/lib/interface-view/store";
import { ensureMachines } from "@/lib/machines/store";
import { mobileBridge } from "@/lib/mobile/bridge";
import { runPrefetchQueue } from "@/lib/settings/idle-slices";
import { SETTINGS_URL, settingsPrefetchReads } from "@/lib/settings/settings-urls";
import { prefetchSystemPage } from "@/lib/settings/system-page-queries";
import { prefetchSettings } from "@/lib/prefs/settings-cache";
import { versionsQuery } from "@/lib/settings/versions";
import { ChromeIcon } from "../animated-icons";
import { Button } from "../ui/button";
import { ManagePageHeader } from "../ui/manage-page";
import { RailGroupLabel, RailItem, RailSearch, RailSplit, RailToggle, SecondaryRail } from "../ui/secondary-rail";
import { filterSettingsGroups } from "./settings-nav-search";

export type SettingsTab = "providers" | "usage" | "harnesses" | "search" | "machines" | "shares" | "channels" | "browser" | "features" | "voice" | "keyboard" | "memory" | "import" | "backup" | "storage" | "hooks" | "general" | "permissions" | "appearance" | "versions";

/** Pages about how the Agent is wired, which the simple view lists on request. */
const TECHNICAL_TABS: ReadonlySet<SettingsTab> = new Set(["features", "keyboard", "harnesses", "hooks", "search"]);

/** Keeps the pre-rail storage key, `settingsNavOpen`. */
const SETTINGS_RAIL = "settings";

/**
 * Shell for the Settings tabs — labeled nav column and content slot.
 * Splits the previous SettingsPage's state-driven tab switching
 * into URL-routed subpages so refresh/back-button persist the active
 * tab.
 *
 * Each subpage at /settings/{providers,search,machines,channels,import,general,appearance,…}
 * renders one of these with the matching `active` prop and the
 * section component as `children`.
 */
export function SettingsTabsLayout({
  children,
}: {
  children: ReactNode;
}) {
  const { t, text } = useTranslation();
  const queryClient = useQueryClient();
  const [searchQuery, setSearchQuery] = useState("");

  // Every tab's data is read as Settings opens, so clicking a tab finds its
  // answer already kept and the page appears filled. The open tab's own reads
  // start at once (a child's effects run before this one); the rest wait for
  // a brief settle window and run with bounded concurrency (2 in flight) so
  // they never saturate the Worker or the browser's 6-connection pool.
  // The slowest read (this computer's system access probe) runs last.
  useEffect(() => runPrefetchQueue([
    () => prefetchSettings(SETTINGS_URL),
    () => queryClient.prefetchQuery(versionsQuery),
    ...settingsPrefetchReads(),
    () => ensureMachines().then(() => {}, () => {}),
    () => prefetchSystemPage(queryClient),
  ], { concurrency: 2, initialDelayMs: 200 }), [queryClient]);

  // Derive the active tab from the current URL instead of taking it
  // as a prop. Each page now only renders the section body; the
  // layout's nav highlights itself.
  const pathname = usePathname() || "";
  const active: SettingsTab = (() => {
    if (pathname.startsWith("/settings/usage")) return "usage";
    if (pathname.startsWith("/settings/harnesses")) return "harnesses";
    if (pathname.startsWith("/settings/search")) return "search";
    if (pathname.startsWith("/settings/machines")) return "machines";
    if (pathname.startsWith("/settings/shares")) return "shares";
    if (pathname.startsWith("/settings/channels")) return "channels";
    if (pathname.startsWith("/settings/browser")) return "browser";
    if (pathname.startsWith("/settings/features")) return "features";
    if (pathname.startsWith("/settings/voice")) return "voice";
    if (pathname.startsWith("/settings/keyboard")) return "keyboard";
    if (pathname.startsWith("/settings/memory")) return "memory";
    if (pathname.startsWith("/settings/import")) return "import";
    if (pathname.startsWith("/settings/backup")) return "backup";
    if (pathname.startsWith("/settings/storage")) return "storage";
    if (pathname.startsWith("/settings/permissions")) return "permissions";
    if (pathname.startsWith("/settings/hooks")) return "hooks";
    if (pathname.startsWith("/settings/general")) return "general";
    if (pathname.startsWith("/settings/appearance")) return "appearance";
    if (pathname.startsWith("/settings/versions")) return "versions";
    if (pathname.startsWith("/settings/providers")) return "providers";
    return "general";
  })();

  // Grouped by what the reader is looking for: themselves, the models and
  // what they can do, the computers and connections they reach, and the data
  // kept. A collapsed rail hides the group labels and keeps the icons.
  const groups = [
    {
      label: text("Personal", "个人"),
      tabs: [
        { id: "general" as const, href: "/settings/general", label: t("settings.tab.general"), Icon: SlidersHorizontal },
        { id: "permissions" as const, href: "/settings/permissions", label: t("settings.tab.permissions"), Icon: ShieldCheck },
        { id: "features" as const, href: "/settings/features", label: t("settings.tab.features"), Icon: Package },
        { id: "appearance" as const, href: "/settings/appearance", label: t("settings.tab.appearance"), Icon: Palette },
        { id: "keyboard" as const, href: "/settings/keyboard", label: t("settings.tab.keyboard"), Icon: Keyboard },
      ],
    },
    {
      label: text("Models and abilities", "模型与能力"),
      tabs: [
        { id: "providers" as const, href: "/settings/providers", label: t("settings.tab.providers"), Icon: Bot },
        { id: "usage" as const, href: "/settings/usage", label: t("settings.tab.usage"), Icon: ChartNoAxesColumn },
        { id: "harnesses" as const, href: "/settings/harnesses", label: t("settings.tab.harnesses"), Icon: Blocks },
        { id: "hooks" as const, href: "/settings/hooks", label: t("settings.tab.hooks"), Icon: Workflow },
        { id: "memory" as const, href: "/settings/memory", label: t("settings.tab.memory"), Icon: Brain },
        { id: "search" as const, href: "/settings/search", label: t("settings.tab.search"), Icon: Search },
        { id: "voice" as const, href: "/settings/voice", label: t("settings.tab.voice"), Icon: Mic },
      ],
    },
    {
      label: text("Computers and connections", "电脑与连接"),
      tabs: [
        { id: "machines" as const, href: "/settings/machines", label: t("settings.tab.machines"), Icon: Server },
        { id: "shares" as const, href: "/settings/shares", label: t("settings.tab.shares"), Icon: Share2 },
        { id: "browser" as const, href: "/settings/browser", label: t("settings.tab.browser"), Icon: ChromeIcon },
        { id: "channels" as const, href: "/settings/channels", label: t("settings.tab.channels"), Icon: RadioTower },
      ],
    },
    {
      label: text("Data", "数据"),
      tabs: [
        { id: "import" as const, href: "/settings/import", label: t("settings.tab.import"), Icon: Import },
        { id: "backup" as const, href: "/settings/backup", label: t("settings.tab.backup"), Icon: ArchiveRestore },
        { id: "storage" as const, href: "/settings/storage", label: t("settings.tab.storage"), Icon: HardDrive },
        { id: "versions" as const, href: "/settings/versions", label: t("settings.tab.versions"), Icon: History },
      ],
    },
  ];

  // The simple view lists the ordinary pages, the open one, and with a
  // search every page that matches; the last row lists all of them.
  const simple = useSimpleView();
  const [showAll, setShowAll] = useState(false);
  const shortened = simple && !showAll && !searchQuery.trim();
  const visibleGroups = filterSettingsGroups(groups, searchQuery)
    .map((group) => shortened
      ? { ...group, tabs: group.tabs.filter((tab) => tab.id === active || !TECHNICAL_TABS.has(tab.id)) } : group)
    .filter((group) => group.tabs.length > 0);

  return (
    <div className="main">
      <div className={styles.view} data-settings-view="">
        <ManagePageHeader
          title={t("settings.title")}
          railToggle={(
            <RailToggle
              railKey={SETTINGS_RAIL}
              controls="settings-nav-items"
              label={{
                collapse: text("Collapse settings navigation", "收起设置导航"),
                expand: text("Expand settings navigation", "展开设置导航"),
              }}
            />
          )}
        />
        {/* On the phone, Telegram's Settings header: the big avatar, the
            name and a line under it, here the computer the phone runs on.
            The desktop does not draw it (phone-app.css). */}
        <PhoneSettingsProfile />
        <RailSplit railKey={SETTINGS_RAIL}>
          <SecondaryRail railKey={SETTINGS_RAIL} id="settings-nav-items" label={t("settings.title")}>
            <RailSearch
              value={searchQuery}
              onChange={setSearchQuery}
              placeholder={text("Search settings…", "搜索设置…")}
              aria-label={text("Search settings", "搜索设置")}
            />
            {visibleGroups.length === 0 ? (
              <p className="px-2 py-3 text-fs-sm text-text-muted">
                {text("No matching settings.", "没有匹配的设置。")}
              </p>
            ) : visibleGroups.map((group) => (
              <Fragment key={group.label}>
                <RailGroupLabel>{group.label}</RailGroupLabel>
                {group.tabs.map(({ id, href, label, Icon }) => (
                  <RailItem key={id} href={href} icon={<Icon size={20} />} label={label} active={active === id} />
                ))}
              </Fragment>
            ))}
            {shortened ? (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="mt-2 w-full justify-start overflow-hidden text-text-muted"
                aria-label={text("Show all settings", "显示全部设置")}
                onClick={() => setShowAll(true)}
              >
                <Ellipsis aria-hidden="true" />
                <span className="truncate">{text("Show all settings", "显示全部设置")}</span>
              </Button>
            ) : null}
          </SecondaryRail>
          <div className="p-[0] min-w-0 min-h-0 flex flex-col">{children}</div>
        </RailSplit>
      </div>
    </div>
  );
}

function PhoneSettingsProfile() {
  const { text } = useTranslation();
  // Read once mounted: the static page is drawn without the app's bridge.
  const [computer, setComputer] = useState<{ name: string; via: string } | null>(null);
  useEffect(() => {
    const timer = window.setTimeout(() => setComputer(mobileBridge()?.computer ?? null), 0);
    return () => window.clearTimeout(timer);
  }, []);
  const name = computer?.name || "OpenProgram";
  const hidden = useHidePersonal();
  const line = hidden ? text("Personal information hidden", "个人信息已隐藏") : computer
    ? computer.via === "lan" ? text("Same Wi-Fi", "同一 Wi-Fi") : text("Anywhere", "远程")
    : text("This computer", "本机");
  return (
    <div className="phone-settings-profile" aria-hidden="true">
      <span className="phone-settings-avatar" data-personal="">{[...name.trim()][0]?.toUpperCase() ?? "?"}</span>
      <span className="phone-settings-name" data-personal={computer?.name ? "" : undefined}>{name}</span>
      <span className="phone-settings-line">{line}</span>
    </div>
  );
}
