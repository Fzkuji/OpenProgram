"use client";

import { jsonFetch } from "@/lib/net/fetch-client";
import { useState } from "react";

import styles from "./channels.module.css";
import { SettingsHeading } from "../settings-ui";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { useTranslation } from "@/lib/i18n";
import { PLATFORM_LABEL } from "./types";
import type { ChannelAccessAccount } from "./types";

interface Props {
  access: ChannelAccessAccount[];
  onChange: () => void | Promise<void>;
}

export function AccessList({ access, onChange }: Props) {
  const { text } = useTranslation();
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const approve = async (account: ChannelAccessAccount, code: string) => {
    const key = `approve:${account.channel}:${account.account_id}:${code}`;
    setBusyKey(key);
    setError(null);
    try {
      await jsonFetch("/api/channels/access/approve", {
        method: "POST",
        body: JSON.stringify({
          channel: account.channel,
          account_id: account.account_id,
          code,
        }),
      });
      await onChange();
    } catch (e) {
      setError((e as Error).message || text("Approval failed", "批准失败"));
    } finally {
      setBusyKey(null);
    }
  };

  const revoke = async (account: ChannelAccessAccount, userId: string) => {
    if (!(await confirmAction({
      title: text(`Revoke "${userId}"?`, `撤销“${userId}”的配对？`),
      description: text(
        "This sender will no longer be able to reach the agent until approved again.",
        "撤销后该发送者将无法联系 Agent，需要重新批准配对。",
      ),
      confirmLabel: text("Revoke", "撤销"),
      destructive: true,
    }))) return;
    const key = `revoke:${account.channel}:${account.account_id}:${userId}`;
    setBusyKey(key);
    setError(null);
    try {
      const path = [account.channel, account.account_id, userId]
        .map(encodeURIComponent)
        .join("/");
      await jsonFetch(`/api/channels/access/${path}`, { method: "DELETE" });
      await onChange();
    } catch (e) {
      setError((e as Error).message || text("Revoke failed", "撤销失败"));
    } finally {
      setBusyKey(null);
    }
  };

  const pendingCount = access.reduce((count, row) => count + row.pending.length, 0);
  const pairedCount = access.reduce((count, row) => count + row.paired.length, 0);

  return (
    <>
      <SettingsHeading
        title={text("Step 2 - Paired senders", "步骤 2 - 已配对发送者")}
        description={text(
          "In direct messages, unknown senders receive an eight-character code and cannot reach the agent. Approve codes only here or in the local terminal. A paired sender acts as you, in direct messages and in groups.",
          "在私聊里，陌生发送者只会收到八位配对码，消息不会进入 Agent。配对码只能在此处或本机终端批准。已配对的发送者就是你本人，私聊和群聊都一样。",
        )}
        action={(
          <Button variant="elevated" onClick={() => onChange()} type="button">
            {text("Refresh", "刷新")}
          </Button>
        )}
      />

      {error && <div className={styles.formError} role="alert">{error}</div>}

      {pendingCount === 0 && pairedCount === 0 ? (
        <div className={styles.emptyHint}>
          {text(
            "No paired or pending senders. A sender's first message creates a code for one hour.",
            "当前没有已配对或待批准的发送者。发送者首次发消息后会生成一小时有效的配对码。",
          )}
        </div>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-border">
          <table className={styles.rowTable}>
            <thead>
              <tr>
                <th>{text("Bot account", "Bot 账号")}</th>
                <th>{text("Sender", "发送者")}</th>
                <th>{text("State", "状态")}</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {access.flatMap((account) => [
                ...account.pending.map((sender) => {
                  const key = `approve:${account.channel}:${account.account_id}:${sender.code}`;
                  return (
                    <tr key={key}>
                      <td data-label={text("Bot account", "Bot 账号")}>{PLATFORM_LABEL[account.channel] || account.channel} · <code>{account.account_id}</code></td>
                      <td data-label={text("Sender", "发送者")}>
                        {sender.display && sender.display !== sender.user_id ? <>{sender.display} · <code>{sender.user_id}</code></> : <code>{sender.user_id}</code>}
                      </td>
                      <td data-label={text("State", "状态")}><Badge variant="warning" dot>{sender.code}</Badge></td>
                      <td className={styles.actionCell}>
                        <Button
                          variant="default" size="xs"
                          disabled={busyKey !== null}
                          onClick={() => approve(account, sender.code)}
                          aria-label={text(`Approve ${sender.user_id}`, `批准 ${sender.user_id}`)}
                          type="button"
                        >
                          {busyKey === key ? text("Approving...", "批准中...") : text("Approve", "批准")}
                        </Button>
                      </td>
                    </tr>
                  );
                }),
                ...account.paired.map((sender) => {
                  const key = `revoke:${account.channel}:${account.account_id}:${sender.user_id}`;
                  return (
                    <tr key={key}>
                      <td data-label={text("Bot account", "Bot 账号")}>{PLATFORM_LABEL[account.channel] || account.channel} · <code>{account.account_id}</code></td>
                      <td data-label={text("Sender", "发送者")}>
                        {sender.display && sender.display !== sender.user_id ? <>{sender.display} · <code>{sender.user_id}</code></> : <code>{sender.user_id}</code>}
                      </td>
                      <td data-label={text("State", "状态")}><Badge variant="success" dot>{text("Paired", "已配对")}</Badge></td>
                      <td className={styles.actionCell}>
                        <Button
                          variant="destructive" size="xs"
                          disabled={busyKey !== null}
                          onClick={() => revoke(account, sender.user_id)}
                          aria-label={text(`Revoke ${sender.user_id}`, `撤销 ${sender.user_id}`)}
                          type="button"
                        >
                          {busyKey === key ? text("Revoking...", "撤销中...") : text("Revoke", "撤销")}
                        </Button>
                      </td>
                    </tr>
                  );
                }),
              ])}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
