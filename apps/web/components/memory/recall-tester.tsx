"use client";

import { useState, type FormEvent } from "react";
import { ChevronRight, Search } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { ManageEmptyState } from "@/components/ui/manage-page";
import { SimpleSelect } from "@/components/ui/select";
import { useTranslation } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { cn } from "@/lib/utils";
import { useMemoryUrl } from "./data/api";
import type { RecallHit, RecallResponse } from "./data/types";
import { renderMarkdown } from "./markdown/markdown";
import styles from "./memory-page.module.css";

function normalizeBlockId(raw: string | undefined): string | null {
  if (!raw) return null;
  return raw.split(":", 1)[0]?.replace(/^\^/, "") || null;
}

function normalizeTopicPath(raw: string | undefined): string {
  if (!raw) return "";
  const bare = raw.includes(":") ? raw.split(":").slice(1).join(":") : raw;
  return bare.replace(/^topics\//, "");
}

function scoreChips(hit: RecallHit): string[] {
  const chips: string[] = [];
  if (typeof hit.final_score === "number") chips.push(`final ${hit.final_score.toFixed(4)}`);
  else if (typeof hit.score === "number") chips.push(`score ${hit.score.toFixed(4)}`);
  if (typeof hit.bm25_score === "number") chips.push(`bm25 ${hit.bm25_score.toFixed(2)}`);
  else if (typeof hit.lexical_score === "number") chips.push(`lex ${hit.lexical_score.toFixed(2)}`);
  if (typeof hit.coverage === "number") chips.push(`cov ${hit.coverage.toFixed(2)}`);
  if (typeof hit.similarity === "number") chips.push(`sim ${hit.similarity.toFixed(3)}`);
  return chips;
}

export function RecallTester({
  initialQuery = "",
  onOpenTopic,
}: {
  initialQuery?: string;
  onOpenTopic: (topicPath: string, blockId: string | null) => void;
}) {
  const { text } = useTranslation();
  const api = useMemoryUrl();
  const [query, setQuery] = useState(initialQuery);
  const [method, setMethod] = useState<"auto" | "bm25" | "embedding" | "hybrid">("auto");
  const [topK, setTopK] = useState("5");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<RecallResponse | null>(null);
  const [showFiltered, setShowFiltered] = useState(false);

  async function runRecall(event?: FormEvent) {
    event?.preventDefault();
    const q = query.trim();
    if (!q || running) return;
    setRunning(true);
    setError("");
    try {
      const response = await fetch(api("/api/memory/recall"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          query: q,
          method,
          top_k: Number(topK) || 5,
          explain: true,
        }),
      });
      const data = await response.json() as RecallResponse & { error?: unknown };
      if (!response.ok) {
        throw new Error(errorDetailText(data.error, `HTTP ${response.status}`));
      }
      setResult(data);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setRunning(false);
    }
  }

  const passedHits = (result?.results ?? []).filter((hit) => hit.passed_recall !== false);
  const filteredHits = result?.filtered_out ?? [];

  return (
    <div className={styles.editor}>
      <div className={styles.editorHeader}>
        <div className={styles.editorHeaderLeft}>
          <Search size={14} aria-hidden="true" />
          <span className={styles.editorTitle}>{text("Recall tester", "检索测试")}</span>
        </div>
        {result && (
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge variant="secondary">{result.resolved_method}</Badge>
            {result.embedding_model && (
              <Badge variant={result.multilingual ? "success" : "warning"}>
                {result.embedding_model.split("/").pop()}
                {result.multilingual ? "" : text(" · EN only", " · 仅英文")}
              </Badge>
            )}
            {result.cjk_bypassed && (
              <Badge variant="warning">{text("CJK bypassed embeddings", "中文已绕过英文向量")}</Badge>
            )}
          </div>
        )}
      </div>

      <form onSubmit={runRecall} className="flex flex-wrap items-center gap-2 border-b border-border bg-bg-secondary px-4 py-3">
        <div className="min-w-48 flex-1">
          <Input
            aria-label={text("Recall test query", "检索测试查询")}
            placeholder={text("Ask what would be recalled for a message or topic…", "输入一句话或关键词，测试会召回哪些记忆…")}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
        <SimpleSelect
          aria-label={text("Recall test method", "测试检索方法")}
          value={method}
          onValueChange={(v) => setMethod(v as typeof method)}
          className="w-auto"
          options={[
            { value: "auto", label: text("Auto", "自动") },
            { value: "bm25", label: "BM25" },
            { value: "embedding", label: text("Semantic", "语义") },
            { value: "hybrid", label: text("Hybrid", "混合") },
          ]}
        />
        <SimpleSelect
          aria-label={text("Recall test top K", "测试返回数量")}
          value={topK}
          onValueChange={setTopK}
          className="w-auto"
          options={[3, 5, 8, 10].map((k) => ({ value: String(k), label: text(`Top ${k}`, `前 ${k} 条`) }))}
        />
        <Button type="submit" disabled={running || !query.trim()}>
          <Search size={14} aria-hidden="true" />
          {running ? text("Testing…", "测试中…") : text("Test recall", "测试召回")}
        </Button>
      </form>

      {error && (
        <div role="alert" className={styles.editorNotice}>
          {error}
        </div>
      )}

      <div className="flex-1 overflow-y-auto min-h-0 p-4">
        {!result ? (
          <ManageEmptyState
            compact
            icon={<Search size={20} />}
            title={text("Test live memory recall", "测试实时记忆召回")}
            description={text(
              "Enter any prompt or keywords to inspect which records would be recalled, their BM25/semantic scores, and why lower-scoring matches were filtered out.",
              "输入任意对话内容或关键词，查看会被召回的记忆段落、BM25/语义得分，以及低分结果被过滤的原因。",
            )}
          />
        ) : passedHits.length === 0 && filteredHits.length === 0 ? (
          <ManageEmptyState
            compact
            icon={<Search size={20} />}
            title={text("No matching memories", "没有匹配的记忆")}
            description={text("Try broader terms or switch the retrieval method.", "尝试更宽泛的词或切换检索方法。")}
          />
        ) : (
          <div className="mx-auto flex max-w-3xl flex-col gap-3">
            <div className="flex items-center justify-between text-fs-xs text-text-muted">
              <span>
                {text(
                  `${passedHits.length} recalled · ${filteredHits.length} filtered out`,
                  `命中 ${passedHits.length} 条 · 过滤 ${filteredHits.length} 条`,
                )}
              </span>
            </div>

            {passedHits.map((hit, index) => {
              const tpath = normalizeTopicPath(hit.path);
              const bid = normalizeBlockId(hit.event_id);
              const chips = scoreChips(hit);
              return (
                <div
                  key={`${hit.path ?? ""}-${hit.event_id ?? index}`}
                  className="flex flex-col gap-2 rounded-lg border border-border bg-bg-primary p-3"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge variant="success" dot>{text("Recalled", "已召回")}</Badge>
                    {tpath && (
                      <button
                        type="button"
                        className={styles.recentTopicLink}
                        onClick={() => onOpenTopic(tpath, bid)}
                      >
                        {hit.path}{bid ? `#^${bid}` : ""}
                      </button>
                    )}
                    <div className="ml-auto flex flex-wrap items-center gap-1">
                      {(hit.matched_by ?? []).map((src) => (
                        <Badge key={src} variant="secondary">{src}</Badge>
                      ))}
                      {chips.map((chip) => (
                        <Badge key={chip} variant="outline">{chip}</Badge>
                      ))}
                    </div>
                  </div>
                  <div
                    className={styles.recentEventContent}
                    dangerouslySetInnerHTML={{ __html: renderMarkdown(hit.content || "") }}
                  />
                </div>
              );
            })}

            {filteredHits.length > 0 && (
              <div className="rounded-lg border border-border bg-bg-secondary p-3">
                <button
                  type="button"
                  className="flex w-full items-center gap-1.5 text-left text-fs-xs font-medium text-text-muted hover:text-text-bright"
                  aria-expanded={showFiltered}
                  onClick={() => setShowFiltered((prev) => !prev)}
                >
                  <ChevronRight
                    size={12}
                    aria-hidden="true"
                    className={cn("op-disclosure-chev", showFiltered && "rotate-90")}
                  />
                  {text(
                    `Filtered out (${filteredHits.length})`,
                    `已过滤的候选记录（${filteredHits.length}）`,
                  )}
                </button>
                <MotionDrawer open={showFiltered}>
                  <div className="mt-2 flex flex-col gap-2">
                    {filteredHits.map((hit, index) => {
                      const tpath = normalizeTopicPath(hit.path);
                      const bid = normalizeBlockId(hit.event_id);
                      const chips = scoreChips(hit);
                      return (
                        <div
                          key={`filtered-${hit.path ?? ""}-${hit.event_id ?? index}`}
                          className="flex flex-col gap-1.5 rounded-md border border-border bg-bg-primary p-2.5"
                        >
                          <div className="flex flex-wrap items-center gap-2">
                            <Badge variant="muted">{hit.filter_reason || text("Below threshold", "低于阈值")}</Badge>
                            {tpath && (
                              <button
                                type="button"
                                className={styles.recentTopicLink}
                                onClick={() => onOpenTopic(tpath, bid)}
                              >
                                {hit.path}{bid ? `#^${bid}` : ""}
                              </button>
                            )}
                            <div className="ml-auto flex flex-wrap gap-1">
                              {chips.map((chip) => (
                                <Badge key={chip} variant="outline">{chip}</Badge>
                              ))}
                            </div>
                          </div>
                          <p className="m-0 text-fs-xs text-text-muted">{hit.content}</p>
                        </div>
                      );
                    })}
                  </div>
                </MotionDrawer>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
