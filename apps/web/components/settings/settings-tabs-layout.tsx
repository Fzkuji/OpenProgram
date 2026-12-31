"use client";

import { usePathname } from "next/navigation";
import { Ellipsis } from "lucide-react";
import { Fragment, useEffect, useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import styles from "./settings-page.module.css";
import { useTranslation } from "@/lib/i18n";
import { useSimpleView } from "@/lib/interface-view/store";
import { ensureMachines } from "@/lib/machines/store";
import { runPrefetchQueue } from "@/lib/settings/idle-slices";
import { SETTINGS_URL, settingsPrefetchReads } from "@/lib/settings/settings-urls";
import { prefetchSystemPage } from "@/lib/settings/system-page-queries";
import { prefetchSettings } from "@/lib/prefs/settings-cache";
import { versionsQuery } from "@/lib/settings/versions";
import { Button } from "../ui/button";
import { ManagePageHeader } from "../ui/manage-page";
import { RailGroupLabel, RailItem, RailSearch, RailSplit, RailToggle, SecondaryRail } from "../ui/secondary-rail";
import { filterSettingsGroups } from "./settings-nav-search";
import { SETTINGS_TAB_GROUPS, settingsTabOf, type SettingsTab } from "./settings-tabs";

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
  const active = settingsTabOf(pathname);

  const groups = SETTINGS_TAB_GROUPS.map((group) => ({
    label: text(...group.label),
    tabs: group.tabs.map(({ id, Icon }) => ({ id, href: `/settings/${id}`, label: t(`settings.tab.${id}`), Icon })),
  }));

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
  return (
    <div className="phone-settings-profile" aria-hidden="true">
      <span className="phone-settings-avatar">O</span>
      <span className="phone-settings-name">OpenProgram</span>
      <span className="phone-settings-line">{text("This computer", "本机")}</span>
    </div>
  );
}
