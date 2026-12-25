"use client";

/** The collections the conversations of one project or Agent use, in that project's or Agent's settings. A switch
 *  applies at once: the choice is kept with the collection (openprogram/state/knowledge/collections.py). */
import { useCallback, useEffect, useState } from "react";

import { SettingsRow, SettingsSection } from "@/components/settings/settings-ui";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Switch } from "@/components/ui/switch";
import { isAbort, keep, lastKept, readUntilAnswered } from "@/lib/abilities/kept-read";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import {
  documentCount, KNOWLEDGE_KEY, KNOWLEDGE_TOPIC, readKnowledge, refusalText, setMember, type Collection, type KnowledgeList,
} from "@/lib/knowledge/collections";
import { navigate } from "@/lib/nav/navigate";
import { useChanged } from "@/lib/net/ws/changes";

export function KnowledgeUseSection({ kind, member }: { kind: "projects" | "agents"; member: string }) {
  const { text } = useTranslation();
  const [list, setList] = useState<KnowledgeList | null>(() => lastKept<KnowledgeList>(KNOWLEDGE_KEY) ?? null);
  const [refused, setRefused] = useState<string | null>(null);
  const [busy, setBusy] = useState("");
  const read = useCallback((signal?: AbortSignal) => readUntilAnswered(KNOWLEDGE_KEY, readKnowledge, signal).then(
    (answer) => { setList(answer); setRefused(null); },
    (error) => { if (!isAbort(error)) setRefused(refusalText(error, text)); },
  ), [text]);
  useEffect(() => {
    const abort = new AbortController();
    void read(abort.signal);
    return () => abort.abort();
  }, [read]);
  useChanged(KNOWLEDGE_TOPIC, () => read());

  async function use(collection: Collection, used: boolean) {
    setBusy(collection.id);
    try {
      const next = await setMember(collection.id, kind, member, used);
      setList((shown) => {
        if (!shown) return shown;
        const updated = { ...shown, collections: shown.collections.map((item) => (item.id === next.id ? { ...item, ...next } : item)) };
        keep(KNOWLEDGE_KEY, updated);
        return updated;
      });
    } catch (error) { showToast(refusalText(error, text), { tone: "error" }); } finally { setBusy(""); }
  }

  return (
    <SettingsSection
      title={text("Knowledge", "知识库")}
      description={kind === "projects"
        ? text("Collections the conversations of this project search. A switch applies at once.", "此项目的会话搜索的知识库。开关立即生效。")
        : text("Collections the conversations of this Agent search. A switch applies at once.", "此 Agent 的会话搜索的知识库。开关立即生效。")}
      action={<Button type="button" variant="elevated" onClick={() => navigate("/knowledge")}>{text("Manage", "管理")}</Button>}
    >
      {!list ? (refused ? <p role="alert" className="pt-4 text-fs-sm text-destructive">{refused}</p>
        : <DelayedLoading className="pt-4" label={text("Loading collections", "正在加载知识库")} />) : list.collections.length ? list.collections.map((item) => {
        const id = `knowledge-${kind}-${member}-${item.id}`;
        return (
          <SettingsRow key={item.id} label={item.name} htmlFor={id} description={[
            item.everywhere ? text("Used by every conversation", "所有会话都使用") : item.description, documentCount(item.documents, text),
          ].filter(Boolean).join(" · ")}>
            <Switch id={id} checked={item.everywhere || item[kind].includes(member)} disabled={item.everywhere || busy === item.id}
              onCheckedChange={(on) => void use(item, on)} />
          </SettingsRow>
        );
      }) : <p className="pt-4 text-fs-sm text-text-muted">{text("No collections yet.", "还没有知识库。")}</p>}
    </SettingsSection>
  );
}
