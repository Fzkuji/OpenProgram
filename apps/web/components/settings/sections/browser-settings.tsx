"use client";

import { useEffect, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useTranslation } from "@/lib/i18n";
import { setShowBookmarksBar, showBookmarksBar, subscribeBrowserPrefs } from "@/lib/browser/browser-prefs";
import { BrowserImportDialog } from "@/components/center-tabs/browser/browser-home-page";
import { useSettingsData } from "@/lib/prefs/settings-cache";
import type { FeaturesReport } from "@/lib/settings/optional-features";
import { FEATURES_URL } from "@/lib/settings/settings-urls";
import { SettingsHeading, SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";
import { SchemaSettings } from "./schema-settings";
import { SiteRulesSection } from "./site-rules-section";

/**
 * The browsers found on this computer that the Agent can use with the user's
 * sign-ins, from the Features report (/api/features): detected, not
 * downloaded. Left out when none is found.
 */
function YourBrowsers() {
  const { text } = useTranslation();
  const browsers = useSettingsData<FeaturesReport>(FEATURES_URL)?.browsers ?? [];
  if (!browsers.length) return null;
  return (
    <SettingsSection
      title={text("Your browsers", "你的浏览器")}
      description={text(
        "Browsers found on this computer that the Agent can use with your sign-ins. Chrome and its relatives need the Playwright Extension.",
        "在这台电脑上检测到、Agent 可以带着你的登录状态使用的浏览器。Chrome 及同类浏览器需要安装 Playwright Extension。",
      )}
    >
      {browsers.map((browser) => (
        <SettingsRow key={browser.name} label={browser.label}>
          {browser.ready ? (
            <Badge variant="success" dot>
              {browser.engine === "chromium" ? text("Extension installed", "已安装扩展") : text("Ready", "可用")}
            </Badge>
          ) : <>
            <Badge variant="secondary">{text("Extension not installed", "未安装扩展")}</Badge>
            {browser.store_url ? (
              <Button variant="elevated" asChild>
                <a href={browser.store_url} target="_blank" rel="noopener noreferrer">
                  {text("Get the extension", "安装扩展")}
                </a>
              </Button>
            ) : null}
          </>}
        </SettingsRow>
      ))}
      <SchemaSettings group="Computer use" only="computer_use.chrome_extension_token" />
    </SettingsSection>
  );
}

export function BrowserSettings() {
  const { t, text } = useTranslation();
  const bridge = useDesktopBridge();
  const [showImport, setShowImport] = useState(false);
  const [clearHistory, setClearHistory] = useState(true);
  const [clearCookies, setClearCookies] = useState(true);
  const [clearing, setClearing] = useState(false);
  const [clearResult, setClearResult] = useState("");
  const [bookmarksVisible, setBookmarksVisible] = useState(showBookmarksBar);
  useEffect(
    () => subscribeBrowserPrefs(() => setBookmarksVisible(showBookmarksBar())),
    [],
  );

  async function clearData() {
    if (!bridge?.browserData || (!clearHistory && !clearCookies)) return;
    setClearing(true);
    setClearResult("");
    try {
      const result = await bridge.browserData.clear({
        history: clearHistory,
        cookies: clearCookies,
      });
      setClearResult(result.ok
        ? text("Selected browsing data was cleared.", "已清除所选浏览数据。")
        : text("Browsing data could not be cleared.", "无法清除浏览数据。"));
    } catch {
      setClearResult(text("Browsing data could not be cleared.", "无法清除浏览数据。"));
    } finally {
      setClearing(false);
    }
  }

  // Only the desktop bridge can clear browser storage.
  const canClear = Boolean(bridge?.browserData);

  return (
    <SettingsPage
      title={t("settings.tab.browser")}
      description={text(
        "The built-in browser's bookmarks bar, what the Agent may do on each website, importing and clearing local data, and your own browsers the Agent can use.",
        "内置浏览器的书签栏、Agent 在各个网站上可以做什么、导入和清除本地数据，以及 Agent 可以使用的你自己的浏览器。",
      )}
    >
      <SettingsSection title={text("Display", "显示")}>
        <SettingsRow label={text("Show bookmarks bar", "显示书签栏")} htmlFor="show-bookmarks-bar">
          <Switch id="show-bookmarks-bar" checked={bookmarksVisible} onCheckedChange={(checked) => setShowBookmarksBar(checked)} />
        </SettingsRow>
      </SettingsSection>

      <SiteRulesSection />

      {bridge?.browserImport ? (
        showImport ? (
          <section className="flex flex-col gap-3">
            <SettingsHeading title={text("Import", "导入")} />
            <BrowserImportDialog onDismiss={() => setShowImport(false)} />
          </section>
        ) : (
          <SettingsSection title={text("Import", "导入")}>
            <SettingsRow
              label={text("Import from another browser", "从其他浏览器导入")}
              description={bridge.platform === "win32"
                ? text("Copies history and bookmarks from a browser on this computer. Google Chrome on Windows does not let its cookies be read, so its sign-ins are not copied.", "从这台电脑上的浏览器复制历史和书签。Windows 上的 Google Chrome 不允许读取它的 Cookie，所以不会复制它的登录状态。")
                : text("Copies history, bookmarks and cookies from a browser on this computer.", "从这台电脑上的浏览器复制历史、书签和 Cookie。")}
            >
              <Button variant="elevated" onClick={() => setShowImport(true)}>
                {text("Import data", "导入资料")}
              </Button>
            </SettingsRow>
          </SettingsSection>
        )
      ) : null}

      <SettingsSection
        className="scroll-mt-6"
        title={<span id="clear-data">{text("Clear browsing data", "清除浏览数据")}</span>}
      >
        <SettingsRow label={text("Browsing history", "浏览历史")}>
          <Switch
            checked={clearHistory}
            disabled={!canClear}
            onCheckedChange={setClearHistory}
            aria-label={text("Browsing history", "浏览历史")}
          />
        </SettingsRow>
        <SettingsRow label={text("Cookies", "Cookie")}>
          <Switch
            checked={clearCookies}
            disabled={!canClear}
            onCheckedChange={setClearCookies}
            aria-label={text("Cookies", "Cookie")}
          />
        </SettingsRow>
        <SettingsRow
          label={text("Clear the selected data", "清除所选数据")}
          description={
            clearResult
              ? <span role="status">{clearResult}</span>
              : canClear
                ? text("Bookmarks are not removed.", "不会删除书签。")
                : text("Bookmarks are not removed. Clearing is available in the desktop app.", "不会删除书签。清除功能仅在桌面 App 中可用。")
          }
        >
          <Button
            variant="destructive"
            disabled={clearing || !canClear || (!clearHistory && !clearCookies)}
            onClick={() => void clearData()}
          >
            {clearing ? text("Clearing…", "正在清除…") : text("Clear data", "清除资料")}
          </Button>
        </SettingsRow>
      </SettingsSection>

      <YourBrowsers />
    </SettingsPage>
  );
}
