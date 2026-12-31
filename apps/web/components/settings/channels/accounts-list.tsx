"use client";

import { settingsSend } from "@/lib/settings/settings-request";
import { useState } from "react";

import styles from "./channels.module.css";
import { SettingsHeading } from "../settings-ui";
import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { PlusIcon } from "@/components/animated-icons";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { deliveryFailureReason } from "@/lib/channels/delivery-failure";
import { AddAccountDialog } from "./add-account-dialog";
import { PLATFORMS, PLATFORM_LABEL } from "./types";
import type { ChannelAccount, ChannelForms, ChannelHealthStatus, StatusMap } from "./types";
import { confirmAction } from "@/components/ui/confirm-dialog";

interface Props {
  accounts: ChannelAccount[];
  forms: ChannelForms;
  statuses: StatusMap;
  onChange: () => void | Promise<void>;
}

function describeStatus(
  status: ChannelHealthStatus | undefined,
  text: (english: string, chinese: string) => string,
): { variant: BadgeVariant; label: string; hint?: string; needsSignIn?: boolean } | null {
  switch (status?.state) {
    case "alive":
      return { variant: "success", label: text("Running", "运行中") };
    case "off":
      return { variant: "secondary", label: text("Turned off", "已关闭") };
    case "no_token":
      return {
        variant: "secondary",
        label: text("Not signed in", "未登录"),
        hint: text("Run this to sign in:", "运行这条命令登录："),
        needsSignIn: true,
      };
    case "signed_out":
      return {
        variant: "destructive",
        label: text("Signed out", "已退出登录"),
        hint: text(
          "Its token or login stopped working, so messages no longer arrive. Run this to sign in again:",
          "它的 token 或登录已失效，收不到消息了。运行这条命令重新登录：",
        ),
        needsSignIn: true,
      };
    case "failed":
      return {
        variant: "destructive",
        label: text("Stopped by an error", "因错误停止"),
        hint: text(
          "Messages no longer arrive. Restart OpenProgram to try again.",
          "收不到消息了。重启 OpenProgram 再试一次。",
        ),
      };
    case "reconnecting":
      return {
        variant: "warning",
        label: text("Reconnecting", "正在重连"),
        hint: text(
          "It has no connection to the platform and keeps trying by itself. Messages arrive, and waiting replies go out, once it connects.",
          "现在连不上平台，正在自动重试。连上之后会收到消息，等待发送的回复也会发出。",
        ),
      };
    case "stale":
      return {
        variant: "destructive",
        label: text("Not responding", "没有响应"),
        hint: text(
          "Messages may not arrive. Restart OpenProgram to reconnect.",
          "可能收不到消息。重启 OpenProgram 重新连接。",
        ),
      };
    case "unknown":
      return {
        variant: "secondary",
        label: text("Not started yet", "尚未启动"),
        hint: text(
          "It starts within a few seconds while OpenProgram runs in the background.",
          "OpenProgram 在后台运行时，几秒内就会启动。",
        ),
      };
    default:
      // Not read yet: the cell stays empty until it is.
      return null;
  }
}

function undeliveredText(
  last: NonNullable<ChannelHealthStatus["undelivered"]>, text: (english: string, chinese: string) => string,
): string {
  const at = dateText(text, last.at * 1000, "dayTime");
  const reason = deliveryFailureReason(last.error_kind, text);
  return text(
    `A message did not arrive (${at}): ${reason}. The reply stays in its conversation here.`,
    `有一条消息没有送达（${at}）：${reason}。回复仍保存在这里的对话中。`,
  );
}

export function AccountsList({ accounts, forms, statuses, onChange }: Props) {
  const { t, text } = useTranslation();
  const [addOpen, setAddOpen] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const handleDelete = async (channel: string, account_id: string) => {
    if (!(await confirmAction({
      title: text(`Delete ${channel}:${account_id}?`, `删除 ${channel}:${account_id}？`),
      description: text("Any rules using this bot will also be removed.", "使用这个 bot 的规则也会被移除。"),
      confirmLabel: text("Delete", "删除"),
      destructive: true,
    }))) return;
    const key = `${channel}:${account_id}`;
    setBusyKey(key);
    try {
      const deleted = await settingsSend(
        `/api/channels/accounts/${encodeURIComponent(channel)}/${encodeURIComponent(account_id)}`,
        { method: "DELETE", failure: text("Delete failed", "删除失败") },
      );
      if (deleted !== null) await onChange();
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <>
      <SettingsHeading
        title={text("Step 1 - Bot accounts", "步骤 1 - Bot 账号")}
        description={text(
          "Add your bot accounts (Telegram / Discord / Slack / WeChat / Feishu / DingTalk). One platform can hold multiple bots. Give each one a short name to tell them apart.",
          "添加 bot 账号（Telegram / Discord / Slack / 微信 / 飞书 / 钉钉）。一个平台可以有多个 bot，请给每个 bot 一个短名称方便区分。",
        )}
        action={(
          <Button
            variant={accounts.length === 0 ? "default" : "elevated"}
            onClick={() => setAddOpen(true)}
            type="button"
          >
            <PlusIcon size={16} aria-hidden />{text("Add bot", "添加 bot")}
          </Button>
        )}
      />

      {accounts.length === 0 ? (
        <div className={styles.emptyHint}>
          {text(
            'No bots yet. Click "Add bot" to paste a token or scan a WeChat QR code.',
            "还没有 bot。点击“添加 bot”粘贴 token 或扫描微信二维码登录。",
          )}
        </div>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-border">
          <table className={styles.rowTable}>
            <thead>
              <tr>
                <th>{text("Platform", "平台")}</th>
                <th>{text("Account name", "账号名称")}</th>
                <th>{text("Status", "状态")}</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {PLATFORMS.flatMap((platform) =>
                accounts
                  .filter((a) => a.channel === platform)
                  .map((a) => {
                    const key = `${a.channel}:${a.account_id}`;
                    const busy = busyKey === key;
                    const status = statuses[key];
                    const signIn = `openprogram channels accounts login ${a.channel} --id ${a.account_id}`;
                    const shown = describeStatus(status, text);
                    return (
                      <tr key={key}>
                        <td data-label={text("Platform", "平台")}>{PLATFORM_LABEL[a.channel] || a.channel}</td>
                        <td data-label={text("Account name", "账号名称")}><code>{a.account_id}</code></td>
                        <td data-label={text("Status", "状态")}>
                          {shown ? (
                            <>
                              <Badge variant={shown.variant} dot>{shown.label}</Badge>
                              {shown.hint && <div className={styles.statusHint}>{shown.hint}</div>}
                              {status?.waiting ? (
                                <div className={styles.statusHint}>
                                  {text(`Messages waiting to be sent: ${status.waiting}`, `等待发送的消息：${status.waiting} 条`)}
                                </div>
                              ) : null}
                              {status?.undelivered ? (
                                <div className={styles.statusHint}>{undeliveredText(status.undelivered, text)}</div>
                              ) : null}
                              {shown.needsSignIn && <div className={styles.statusHint}><code>{signIn}</code></div>}
                            </>
                          ) : null}
                        </td>
                        <td className={styles.actionCell}>
                          <Button
                            variant="destructive" size="xs"
                            onClick={() => handleDelete(a.channel, a.account_id)}
                            disabled={busy}
                            type="button"
                          >
                            {busy ? text("Deleting...", "删除中...") : t("sidebar.delete")}
                          </Button>
                        </td>
                      </tr>
                    );
                  }),
              )}
            </tbody>
          </table>
        </div>
      )}

      {addOpen && (
        <AddAccountDialog
          forms={forms}
          onClose={() => setAddOpen(false)}
          onAdded={async () => {
            setAddOpen(false);
            await onChange();
          }}
        />
      )}
    </>
  );
}
