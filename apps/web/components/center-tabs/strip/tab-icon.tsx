"use client";

import type { ReactNode } from "react";
import { Bookmark, CircleDot, CirclePlus, Download, FilePen, FileText, History, MessageCircle, TerminalSquare, Workflow } from "lucide-react";

import { ChromeIcon, FeatherIcon } from "@/components/animated-icons";
import { ApplicationTabGlyph } from "@/components/applications/application-glyph";
import { FileTypeIcon } from "@/components/files/file-type-icon";
import type { CenterTab } from "@/lib/tabs/center-tabs-store";
import { routePageIcon } from "../pages/route-page-icon";
import { WindowTabIcon } from "../window/window-tab-icon";
import { TabFavicon } from "./tab-favicon";

/** Shared icon resolver for center tabs (used by the strip, TabListMenu, and
 *  SplitViewPicker) so web favicons, route-page icons, files, and applications
 *  render identically across every tab picker. */
export function TabIcon({
  tab,
  size = 14,
  sessionIcon,
}: {
  tab: CenterTab;
  size?: 12 | 14 | 16;
  sessionIcon?: ReactNode;
}) {
  const routed = routePageIcon(tab.navigationRoute, size);
  if (routed) return <>{routed}</>;
  if (tab.kind === "session") {
    return <>{sessionIcon ?? <MessageCircle size={size} aria-hidden="true" />}</>;
  }
  if (tab.kind === "application") {
    return <ApplicationTabGlyph appId={tab.applicationId} size={size} />;
  }
  if (tab.kind === "window") {
    return <WindowTabIcon windowId={tab.nativeWindowId} size={size} />;
  }
  if (tab.kind === "run") {
    return <Workflow size={size} aria-hidden="true" />;
  }
  if (tab.kind === "file") {
    return <FileTypeIcon name={tab.path ?? ""} size={size} />;
  }
  if (tab.kind === "web") {
    return <TabFavicon url={tab.faviconUrl} />;
  }
  if (tab.kind === "builtin") {
    if (tab.page === "files") return <FileText size={size} aria-hidden="true" />;
    if (tab.page === "review") return <FeatherIcon size={size} aria-hidden="true" />;
    if (tab.page === "history") return <History size={size} aria-hidden="true" />;
    if (tab.page === "downloads") return <Download size={size} aria-hidden="true" />;
    if (tab.page === "office") return <FilePen size={size} aria-hidden="true" />;
    if (tab.page === "recording") return <CircleDot size={size} aria-hidden="true" />;
    if (tab.page === "browser") return <ChromeIcon size={size} aria-hidden="true" />;
    if (tab.page === "terminal" || tab.page === "claude") return <TerminalSquare size={size} aria-hidden="true" />;
    return <Bookmark size={size} aria-hidden="true" />;
  }
  return <CirclePlus size={size} aria-hidden="true" />;
}
