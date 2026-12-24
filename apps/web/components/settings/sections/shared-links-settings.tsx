"use client";

/**
 * Shared links — every link this computer serves: what it shows, who can open
 * it and until when, how often it was opened, and its end
 * (lib/share/shared-links.ts). A link that ends leaves the list with its copy.
 */
import { useEffect, useState } from "react";
import { MoreHorizontal } from "lucide-react";

import { hoursOf, ShareAccess, type Access } from "@/components/share/share-access";
import { FirewallNote, ShareLink, useUntil } from "@/components/share/share-link";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { CopyButton } from "@/components/ui/copy-button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { MenuRow, type MenuGlyph } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { Spinner } from "@/components/ui/spinner";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { refreshSettings, useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import {
  changeShare, endShare, ONLY_WHILE_ON, shareProblem, SHARES_URL, updateShare, wayText, type Reach, type SharedLink, type SharesReply,
} from "@/lib/share/shared-links";
import { cn } from "@/lib/utils";
import { ReadFailed } from "../read-failed";
import { SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";

/** Views and the network change without a word of this window. */
const LOOK_MS = 10_000;

export function SharedLinksSettings() {
  const { t, text } = useTranslation();
  const page = useSettingsData<SharesReply>(SHARES_URL);
  const failure = useSettingsFailure(SHARES_URL);
  const [shown, setShown] = useState<{ id: string; as: "link" | "change" } | null>(null);
  const [busy, setBusy] = useState("");
  useEffect(() => {
    void refreshSettings(SHARES_URL);
    const timer = window.setInterval(() => { if (!document.hidden) void refreshSettings(SHARES_URL); }, LOOK_MS);
    return () => window.clearInterval(timer);
  }, []);

  /** Run one change and say what became of it. */
  async function act(id: string, work: () => Promise<unknown>, done: string) {
    setBusy(id);
    try {
      await work();
      showToast(done);
    } catch (error) {
      showToast(shareProblem(error, text), { tone: "error" });
      void refreshSettings(SHARES_URL);
    }
    setBusy("");
  }
  async function endAll() {
    const sure = await confirmAction({
      title: text("End all links?", "结束所有链接？"),
      description: text("Their addresses stop working at once and the copies are deleted.", "所有地址会立即失效，副本会被删除。"),
      confirmLabel: text("End all", "全部结束"), destructive: true,
    });
    if (sure) await act("all", () => endShare(), text("All links have ended", "所有链接已结束"));
  }

  const share = page?.shares.find((one) => one.id === shown?.id);
  return (
    <SettingsPage
      title={t("settings.tab.shares")}
      description={text(
        `Copies of conversations and pages that open by a link. ${ONLY_WHILE_ON.en}`,
        `可以通过链接打开的会话和页面副本。${ONLY_WHILE_ON.zh}`,
      )}
      actions={page && page.shares.length > 1 ? (
        <Button variant="elevated" disabled={busy !== ""} onClick={() => void endAll()}>{text("End all", "全部结束")}</Button>
      ) : null}
    >
      <SettingsSection>
        {!page ? (failure ? (
          <ReadFailed url={SHARES_URL} reason={failure}>{text("Couldn't read the shared links.", "无法读取分享链接。")}</ReadFailed>
        ) : <DelayedLoading loading rows={3} />) : page.shares.length === 0 ? (
          <p className="py-3 text-fs-base text-text-muted">
            {text(
              "No links yet. Choose Share in a conversation's menu, Share up to here under a reply, or Share above the preview of an HTML file.",
              "还没有链接。可在会话菜单中选择“分享”，在回复下方选择“分享到此处”，或在 HTML 文件预览上方选择“分享”。",
            )}
          </p>
        ) : page.shares.map((one) => (
          <LinkRow
            key={one.id}
            share={one}
            busy={busy === one.id || busy === "all"}
            onShow={(as) => setShown({ id: one.id, as })}
            onUpdate={() => void act(one.id, () => updateShare(one.id), text("The copy was updated", "副本已更新"))}
            onEnd={() => void act(one.id, () => endShare(one.id), text("The link has ended", "链接已结束"))}
          />
        ))}
        {page?.reach.warning ? <div className="py-3"><FirewallNote reach={page.reach} /></div> : null}
      </SettingsSection>
      {share && page && shown?.as === "link" ? <LinkDialog share={share} reach={page.reach} onClose={() => setShown(null)} /> : null}
      {share && page && shown?.as === "change" ? <ChangeDialog key={share.id} share={share} reach={page.reach} onClose={() => setShown(null)} /> : null}
    </SettingsPage>
  );
}

function LinkRow({ share, busy, onShow, onUpdate, onEnd }: {
  share: SharedLink; busy: boolean; onShow: (as: "link" | "change") => void; onUpdate: () => void; onEnd: () => void;
}) {
  const { text, locale } = useTranslation();
  const until = useUntil();
  const url = share.links.find((link) => link.url)?.url ?? "";
  const name = share.title || text("Untitled", "未命名");
  const opened = share.views
    ? text(`opened ${share.views} ${share.views === 1 ? "time" : "times"}, last ${formatRelativeTime(share.last_viewed_at ?? 0, "en")}`,
      `已打开 ${share.views} 次，最近一次${formatRelativeTime(share.last_viewed_at ?? 0, "zh")}`)
    : text("not opened yet", "尚未打开");
  const item = (glyph: MenuGlyph, label: string, onSelect: () => void, danger = false) => (
    <DropdownMenuItem className={cn(itemCls(false, danger), MENU_ITEM_STATES)} disabled={busy} onSelect={onSelect}>
      <MenuRow glyph={glyph} label={label} danger={danger} />
    </DropdownMenuItem>
  );
  return (
    <SettingsRow
      label={(
        <span className="flex min-w-0 flex-wrap items-center gap-2" data-share={share.id}>
          <span className="min-w-0 truncate">{name}</span>
          <Badge variant="secondary">{share.kind === "page" ? text("Page", "页面") : text("Conversation", "会话")}</Badge>
          {share.password ? <Badge variant="secondary">{text("Password", "有密码")}</Badge> : null}
          {url ? null : <Badge variant="warning">{text("Not reachable now", "当前无法打开")}</Badge>}
        </span>
      )}
      description={[share.ways.map((way) => wayText(way, text)).join(locale === "zh" ? "、" : ", "), until(share), opened].join(" · ")}
    >
      <div className="flex items-center gap-1">
        {busy ? <Spinner /> : null}
        {url ? <CopyButton size="icon-sm" value={url} label={text("Copy the address", "复制地址")} /> : null}
        <Button variant="elevated" size="sm" onClick={() => onShow("link")}>{text("Show", "显示")}</Button>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="icon-sm" aria-label={text(`Actions for ${name}`, `${name}的操作`)}><MoreHorizontal className="size-4" /></Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" sideOffset={4} className={cn(MENU_PANEL, "min-w-[190px] text-text-primary")}>
            {item("restart", text("Update the copy", "更新副本"), onUpdate)}
            {item("pen", text("Change access…", "更改访问方式…"), () => onShow("change"))}
            <DropdownMenuSeparator className={MENU_SEPARATOR} />
            {item("trash-bin-trash", text("End the link", "结束链接"), onEnd, true)}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </SettingsRow>
  );
}

/** The addresses again, and the files that are in the copy. */
function LinkDialog({ share, reach, onClose }: { share: SharedLink; reach: Reach; onClose: () => void }) {
  const { text } = useTranslation();
  const inside = share.kind === "page"
    ? text(`${share.files} files in the copy`, `副本中有 ${share.files} 个文件`)
    : text(`${share.messages} messages and ${share.files} files in the copy`, `副本中有 ${share.messages} 条消息和 ${share.files} 个文件`);
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{share.title || text("Untitled", "未命名")}</DialogTitle>
          <DialogDescription>{inside}</DialogDescription>
        </DialogHeader>
        <ShareLink share={share} reach={reach} />
        {share.names.length ? (
          <ul aria-label={text("Files in the copy", "副本中的文件")} className="max-h-40 overflow-y-auto rounded-md border border-border px-3 py-2 font-mono text-fs-sm text-text-secondary">
            {share.names.map((name, index) => <li key={`${index}:${name}`} className="break-all">{name}</li>)}
            {share.files > share.names.length ? <li>{text(`and ${share.files - share.names.length} more`, `以及另外 ${share.files - share.names.length} 个`)}</li> : null}
          </ul>
        ) : null}
        <DialogFooter showCloseButton />
      </DialogContent>
    </Dialog>
  );
}

function ChangeDialog({ share, reach, onClose }: { share: SharedLink; reach: Reach; onClose: () => void }) {
  const { text } = useTranslation();
  const until = useUntil();
  const [access, setAccess] = useState<Access>({ ways: share.ways, lasting: "keep", password: "" });
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  async function save(change: Parameters<typeof changeShare>[1]) {
    setBusy(true);
    setProblem("");
    try {
      await changeShare(share.id, change);
      onClose();
    } catch (error) {
      setProblem(shareProblem(error, text));
      setBusy(false);
    }
  }
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{text("Change access", "更改访问方式")}</DialogTitle>
          <DialogDescription>{text("The address stays the same. After a new password, everyone is asked for it again.", "地址保持不变。设置新密码后，所有人都需要重新输入密码。")}</DialogDescription>
        </DialogHeader>
        <ShareAccess value={access} reach={reach} onChange={setAccess} keep={until(share)} hasPassword={share.password} />
        {problem ? <p role="alert" className="text-fs-base text-destructive">{problem}</p> : null}
        <DialogFooter>
          {share.password ? (
            <Button variant="ghost" className="sm:mr-auto" disabled={busy} onClick={() => void save({ password: "" })}>{text("Take the password away", "取消密码")}</Button>
          ) : null}
          <Button variant="elevated" onClick={onClose}>{text("Cancel", "取消")}</Button>
          <Button
            disabled={busy || !access.ways.length}
            onClick={() => void save({
              ways: access.ways,
              ...(access.lasting === "keep" ? {} : { hours: hoursOf(access.lasting) }),
              ...(access.password ? { password: access.password } : {}),
            })}
          >
            {busy ? <Spinner /> : null}{text("Save", "保存")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
