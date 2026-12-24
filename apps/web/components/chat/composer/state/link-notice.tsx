"use client";

import { useEffect } from "react";
import { X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { clearLinkNotice, useLinkNotices } from "@/lib/chat/chat-link/link-notice";
import { useTranslation } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";
import styles from "../harness-sign-in/harness-sign-in.module.css";

/** Above the message box of a chat a link prepared: where its text comes from, and which project or
 *  model the link named that is not here. It goes when the message is sent. */
export function LinkNotice({ chat }: { chat: string | null }) {
  const { text } = useTranslation();
  const sent = useSessionStore((s) => Boolean(chat && s.messageOrder[chat]?.length));
  const notice = useLinkNotices((s) => (chat ? s.byChat[chat] : undefined));
  useEffect(() => { if (chat && sent) clearLinkNotice(chat); }, [chat, sent]);
  if (!chat || !notice || sent) return null;
  const missing = [
    notice.noProject ? text(`No project here is called “${notice.noProject}”, so none was chosen.`,
      `此处没有唯一对应“${notice.noProject}”的项目，因此未选择项目。`) : "",
    notice.noModel ? text(`The model “${notice.noModel}” is not enabled, so your own model stays.`,
      `模型“${notice.noModel}”未启用，因此保留你当前的模型。`) : "",
    ...(notice.unset ?? []).map((name) => text(`“${name}” could not be set. Choose it yourself.`, `未能设置“${name}”，请自行选择。`)),
  ].filter(Boolean).join(" ");
  return (
    <section className={styles.card} role="status" data-link-notice="">
      <span className={styles.words}>
        {text("A link prepared this message. Read it before you send it.", "此消息由链接准备。发送前请先阅读。")}
        {missing ? ` ${missing}` : ""}
      </span>
      <Button variant="ghost" size="icon-xs" className="shrink-0" aria-label={text("Dismiss", "关闭")} onClick={() => clearLinkNotice(chat)}>
        <X size={14} aria-hidden="true" />
      </Button>
    </section>
  );
}
