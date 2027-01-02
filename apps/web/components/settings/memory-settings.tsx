"use client";

import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Database, PencilLine, Search, Sparkles } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { HoverTip } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { api } from "@/lib/net/api";
import { errorDetailText } from "@/lib/net/error-text";
import { PICKER_QUERY_KEY } from "@/lib/models/provider-state";
import { setCachedSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { getQueryClient } from "@/lib/query-client";
import { MEMORY_STATUS_URL, SETTINGS_URL } from "@/lib/settings/settings-urls";
import type { Model } from "@/lib/types";
import styles from "./memory-settings.module.css";
import { SettingsPage, SettingsRow, SettingsSection } from "./settings-ui";
import { SchemaSettings } from "./sections/schema-settings";

type SettingRow = {
  key: string;
  value?: unknown;
  apply: "live" | "next_start";
};

type MemoryStatus = {
  workspace_path?: string;
  embedding_available?: boolean;
  embedding_packages?: boolean;
  /** What Install downloads, as Settings > Features says it. */
  embedding_size?: string;
  embedding_size_zh?: string;
};

const KEYS = [
  "memory.backend",
  "memory.writer.model",
  "memory.writer.extract_model",
  "memory.writer.enabled",
  "memory.writer.trigger",
  "memory.writer.trigger_tokens",
  "memory.writer.trigger_turns",
  "memory.writer.idle_minutes",
  "memory.writer.imported_sessions",
  "memory.writer.verify",
  "memory.organize.daily_tokens",
  "memory.retrieval.method",
  "memory.retrieval.embedding_model",
  "memory.retrieval.top_k",
  "memory.retrieval.hybrid.weighting",
  "memory.retrieval.hybrid.file_boost",
  "memory.layers.project",
  "memory.layers.project_writes",
  "memory.core.inject",
  "memory.core.max_tokens",
  "memory.recent.limit",
] as const;

const EMBEDDING_PRESET_VALUES = new Set([
  "",
  "multilingual-e5-small",
  "bge-small-zh",
  "paraphrase-multilingual-minilm",
]);

type SettingsReply = { settings?: SettingRow[] };
type SaveReply = { value?: unknown; error?: unknown };
type InstallReply = { embedding_available?: boolean; error?: unknown };

/** The enabled models from the last visit: the writer list shows them at once. */
let keptModels: Model[] = [];

export function MemorySettings() {
  const { t, text } = useTranslation();
  // Kept across visits and read as Settings opens: the form shows at once.
  // The status probe fills in its row when it answers; nothing waits on it.
  const settings = useSettingsData<SettingsReply>(SETTINGS_URL);
  const memoryStatus = useSettingsData<MemoryStatus>(MEMORY_STATUS_URL);
  /** Changes on their way to the server, shown over the kept settings. */
  const [pendingValues, setPendingValues] = useState<Record<string, unknown>>({});
  const [models, setModels] = useState<Model[]>(keptModels);
  const [saving, setSaving] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [message, setMessage] = useState("");

  useEffect(() => {
    let alive = true;
    getQueryClient().ensureQueryData({ queryKey: PICKER_QUERY_KEY, queryFn: api.listPickerModels }).then((p) => p.models).then(
      (value) => { keptModels = value; if (alive) setModels(value); },
      (error: unknown) => console.warn("Memory settings: the enabled models could not be read", error),
    );
    return () => { alive = false; };
  }, []);

  const draft = useMemo<Record<string, unknown>>(() => {
    const rows = (settings?.settings ?? []).filter((row) => KEYS.includes(row.key as typeof KEYS[number]));
    return { ...Object.fromEntries(rows.map((row) => [row.key, row.value])), ...pendingValues };
  }, [settings, pendingValues]);

  function settle(key: string) {
    setPendingValues((current) => {
      const { [key]: _settled, ...rest } = current;
      return rest;
    });
  }

  async function update(key: string, value: unknown) {
    if (!settings || saving || installing) return;
    setPendingValues((current) => ({ ...current, [key]: value }));
    setSaving(true);
    setMessage("");
    try {
      const response = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, value }),
      });
      const result = await response.json() as SaveReply;
      if (!response.ok || result.error) {
        throw new Error(errorDetailText(result.error, `${key}: ${response.status}`));
      }
      const saved = result.value !== undefined ? result.value : value;
      setCachedSettings<SettingsReply>(SETTINGS_URL, (prev) => prev && {
        ...prev,
        settings: (prev.settings ?? []).map((row) => (row.key === key ? { ...row, value: saved } : row)),
      });
    } catch (error) {
      setMessage(text(`Save failed: ${error}`, `保存失败：${error}`));
    } finally {
      // A refused save falls back to the kept value.
      settle(key);
      setSaving(false);
    }
  }

  async function installEmbedding() {
    setInstalling(true);
    setMessage("");
    try {
      const response = await fetch("/api/memory/embedding/install", { method: "POST" });
      const result = await response.json() as InstallReply;
      if (!response.ok || !result.embedding_available) {
        throw new Error(errorDetailText(result.error, `HTTP ${response.status}`));
      }
      setCachedSettings<MemoryStatus>(MEMORY_STATUS_URL, (current) => ({ ...current, embedding_available: true, embedding_packages: true }));
    } catch (error) {
      setMessage(text(`Embedding install failed: ${error}`, `向量模型安装失败：${error}`));
    } finally {
      setInstalling(false);
    }
  }

  const pageTitle = t("settings.tab.memory");
  const pageDescription = text(
    "Configure how OpenProgram writes, stores, and recalls long-term memory.",
    "配置 OpenProgram 写入、存储和检索长期记忆的方式。",
  );

  if (!settings) {
    return <SettingsPage title={pageTitle} description={pageDescription}>{null}</SettingsPage>;
  }

  const backend = String(draft["memory.backend"] ?? "local");
  const writerModel = String(draft["memory.writer.model"] ?? "");
  const extractModel = String(draft["memory.writer.extract_model"] ?? "");
  const writerTrigger = String(draft["memory.writer.trigger"] ?? "auto");
  const embeddingModel = String(draft["memory.retrieval.embedding_model"] ?? "");
  const embeddingIsEnglishOnly = !embeddingModel || embeddingModel === "all-minilm" || embeddingModel === "sentence-transformers/all-MiniLM-L6-v2";
  const retrieval = String(draft["memory.retrieval.method"] ?? "auto");
  const embeddingAvailable = memoryStatus?.embedding_available === true;
  /** Checked and not there (before the check answers, nothing is claimed). */
  const embeddingMissing = !!memoryStatus && !embeddingAvailable;
  const writerLabel = writerModel || text("Automatic", "自动");
  const projectMemory = Boolean(draft["memory.layers.project"]);
  const dailyOrganizeTokens = String(draft["memory.organize.daily_tokens"] ?? 300000);
  const idleMinutes = String(draft["memory.writer.idle_minutes"] ?? 20);
  const triggerTurns = String(draft["memory.writer.trigger_turns"] ?? 12);
  const coreMaxTokens = String(draft["memory.core.max_tokens"] ?? 2000);
  const recallLabel =
    retrieval === "auto"
      ? embeddingAvailable
        ? text("Auto (Hybrid)", "自动（混合）")
        : text("Auto (BM25)", "自动（BM25）")
      : retrieval === "agent"
        ? "Agent"
        : retrieval === "bm25"
          ? "BM25"
          : retrieval === "embedding"
            ? text("Semantic", "语义")
            : text("Hybrid", "混合");
  const controlsDisabled = saving || installing;

  return (
    <SettingsPage title={pageTitle} description={pageDescription}>
        {message && <p className={styles.error} role="alert">{message}</p>}
        <div className={styles.lifecycleWrap}>
          <div className={styles.lifecycle} aria-label={text("Memory lifecycle", "记忆生命周期")}>
            <LifecycleStep icon={<Database size={16} />} label={text("Capture", "采集")} value={text("Conversation archive", "对话归档")} />
            <LifecycleStep icon={<PencilLine size={16} />} label={text("Write", "写入")} value={writerLabel} />
            <LifecycleStep icon={<Sparkles size={16} />} label={text("Store", "存储")} value={backend === "local" ? text("Local + Git", "本地 + Git") : text("Disabled", "已关闭")} />
            <LifecycleStep icon={<Search size={16} />} label={text("Recall", "检索")} value={recallLabel} warn={(retrieval === "embedding" || retrieval === "hybrid") && embeddingMissing} />
          </div>
        </div>

        <SettingsSection title={text("Memory service", "记忆服务")}>
          <SettingsRow label={text("Enable Memory", "启用记忆")} description={text("Turns on recall, background writing, organization, and Memory tools. Changing this switch requires restarting OpenProgram.", "启用检索、后台写入、整理和记忆工具。更改此开关后需要重启 OpenProgram 才会生效。") }>
            <Badge variant="warning" dot>{text("Restart required", "需重启生效")}</Badge>
            <Switch aria-label={text("Enable Memory", "启用记忆")} disabled={controlsDisabled} checked={backend === "local"} onCheckedChange={(checked) => update("memory.backend", checked ? "local" : "none")} />
          </SettingsRow>
          <SettingsRow label={text("Storage", "存储")} description={text("Topic Markdown with derived views and Git history.", "使用主题 Markdown、派生视图和 Git 历史。") }>
            <span className={styles.chromeValue}>{backend === "local" ? text("Local workspace · Git enabled", "本地工作区 · Git 已启用") : text("Disabled", "已关闭")}</span>
          </SettingsRow>
        </SettingsSection>

        <SettingsSection title={text("Background writing", "后台写入")}>
          <SettingsRow label={text("Writer model", "写入模型")} description={text("Automatic writes each conversation on the model it chatted with. Selecting a fast model reduces background token cost.", "自动：每段对话用它自己聊天的模型写入。选择一个轻量快速模型可显著降低后台写入开销。") }>
            <SimpleSelect aria-label={text("Writer model", "写入模型")} disabled={controlsDisabled} value={writerModel} onValueChange={(value) => update("memory.writer.model", value)} options={[
              { value: "", label: text("Automatic", "自动") },
              // A saved model that has since been turned off stays visible.
              ...(writerModel && !models.some((model) => `${model.provider}/${model.id}` === writerModel)
                ? [{ value: writerModel, label: writerModel }] : []),
              ...models.map((model) => ({ value: `${model.provider}/${model.id}`, label: `${model.name} · ${model.provider}` })),
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Extraction model", "事实提取模型")} description={text("Optional lightweight model for Phase-1 fact extraction before writing. Same as writer when left empty.", "可选：仅用于第一阶段事实提取的轻量模型，留空时复用写入模型。") }>
            <SimpleSelect aria-label={text("Extraction model", "事实提取模型")} disabled={controlsDisabled} value={extractModel} onValueChange={(value) => update("memory.writer.extract_model", value)} options={[
              { value: "", label: text("Same as writer", "复用写入模型") },
              ...(extractModel && !models.some((model) => `${model.provider}/${model.id}` === extractModel)
                ? [{ value: extractModel, label: extractModel }] : []),
              ...models.map((model) => ({ value: `${model.provider}/${model.id}`, label: `${model.name} · ${model.provider}` })),
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Automatic writing", "自动写入")} description={text("Turn completed conversations into Topic records in the background.", "在后台把已完成对话整理为主题记录。") }>
            <Switch aria-label={text("Automatic writing", "自动写入")} disabled={controlsDisabled} checked={Boolean(draft["memory.writer.enabled"])} onCheckedChange={(value) => update("memory.writer.enabled", value)} />
          </SettingsRow>
          <SettingsRow label={text("Write trigger", "写入时机")} description={text("Auto captures on compaction, turn threshold, or token threshold. Compaction waits strictly until context compaction.", "自动：在压缩、达到轮次或 Token 阈值时及时写入；仅压缩：等到上下文压缩时才写。") }>
            <SimpleSelect aria-label={text("Write trigger", "写入时机")} className="w-auto min-w-48 max-w-64" disabled={controlsDisabled} value={writerTrigger} onValueChange={(value) => update("memory.writer.trigger", value)} options={[
              { value: "auto", label: text("Automatic · Prompt capture", "自动 · 及时捕获") },
              { value: "compaction", label: text("On compaction only", "仅上下文压缩时") },
              { value: "tokens", label: text("By token volume", "按对话 Token 量") },
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Write frequency", "写入频率")} description={text("How many tokens of conversation build up before a background write.", "累计多少 Token 的对话后进行一次后台写入。") }>
            <SimpleSelect aria-label={text("Write frequency", "写入频率")} disabled={controlsDisabled} value={String(draft["memory.writer.trigger_tokens"] ?? 16000)} onValueChange={(value) => update("memory.writer.trigger_tokens", Number(value))} options={[
              { value: "8000", label: text("More often · 8K", "更频繁 · 8K") },
              { value: "16000", label: text("Balanced · 16K", "均衡 · 16K") },
              { value: "32000", label: text("Less often · 32K", "较少 · 32K") },
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Turns before live write", "自动写入轮次阈值")} description={text("With the Automatic trigger, a conversation is also written once this many unwritten messages gather, yours and the replies counted together.", "写入时机为“自动”时，未写入的消息达到这个数量也会写入，你的消息和回复合计。") }>
            <SimpleSelect aria-label={text("Turns before live write", "自动写入轮次阈值")} disabled={controlsDisabled || writerTrigger !== "auto"} value={triggerTurns} onValueChange={(value) => update("memory.writer.trigger_turns", Number(value))} options={[
              ...(!["0", "6", "12", "24", "48"].includes(triggerTurns) ? [{ value: triggerTurns, label: text(`${triggerTurns} messages`, `${triggerTurns} 条消息`) }] : []),
              { value: "6", label: text("6 messages", "6 条消息") },
              { value: "12", label: text("12 messages · Default", "12 条消息 · 默认") },
              { value: "24", label: text("24 messages", "24 条消息") },
              { value: "48", label: text("48 messages", "48 条消息") },
              { value: "0", label: text("Off", "关闭") },
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Idle delay before writing", "闲置多久后写入")} description={text("Minutes an untouched conversation waits before unwritten turns are flushed to memory.", "对话无人操作多少分钟后，把未写入的内容写入记忆。") }>
            <SimpleSelect aria-label={text("Idle delay before writing", "闲置多久后写入")} disabled={controlsDisabled} value={idleMinutes} onValueChange={(value) => update("memory.writer.idle_minutes", Number(value))} options={[
              ...(!["5", "10", "20", "60", "120"].includes(idleMinutes) ? [{ value: idleMinutes, label: `${idleMinutes} ${text("min", "分钟")}` }] : []),
              { value: "5", label: text("5 minutes", "5 分钟") },
              { value: "10", label: text("10 minutes", "10 分钟") },
              { value: "20", label: text("20 minutes · Default", "20 分钟 · 默认") },
              { value: "60", label: text("1 hour", "1 小时") },
              { value: "120", label: text("2 hours", "2 小时") },
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Write imported conversations", "写入导入的对话")} description={text("Also extract memories from histories imported from Claude Code, Codex, Cursor, and other tools. Off keeps them searchable without writing to Memory.", "是否将从 Claude Code、Codex、Cursor 等工具导入的对话也写入记忆。关闭时仍可通过对话搜索查阅。") }>
            <Switch aria-label={text("Write imported conversations", "写入导入的对话")} disabled={controlsDisabled} checked={Boolean(draft["memory.writer.imported_sessions"])} onCheckedChange={(value) => update("memory.writer.imported_sessions", value)} />
          </SettingsRow>
          <SettingsRow label={text("Daily organizing cap", "每日整理上限")} description={text("Maximum tokens each memory workspace may spend organizing per day (default 300K). Writing is not capped.", "每份记忆每天整理最多消耗的 Token 数（默认 30 万）；写入不受此限。") }>
            <SimpleSelect aria-label={text("Daily organizing cap", "每日整理上限")} disabled={controlsDisabled} value={dailyOrganizeTokens} onValueChange={(value) => update("memory.organize.daily_tokens", Number(value))} options={[
              ...(!["0", "100000", "300000", "1000000", "3000000"].includes(dailyOrganizeTokens) ? [{ value: dailyOrganizeTokens, label: text(`${dailyOrganizeTokens} tokens`, `${dailyOrganizeTokens} Token`) }] : []),
              { value: "100000", label: text("100K tokens", "10 万 tokens") },
              { value: "300000", label: text("300K tokens · Default", "30 万 tokens · 默认") },
              { value: "1000000", label: text("1M tokens", "100 万 tokens") },
              { value: "3000000", label: text("3M tokens", "300 万 tokens") },
              { value: "0", label: text("Unlimited", "不设上限") },
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Verify after writing", "写入后校验")} description={text("After each write, ask a question about what was written, look it up, and repair Memory when the answer is not found. Costs a few extra model calls per write.", "每次写入后，就刚写入的内容提一个问题并检索；找不到答案时修复记忆。每次写入会多几次模型调用。") }>
            <Switch aria-label={text("Verify after writing", "写入后校验")} disabled={controlsDisabled} checked={Boolean(draft["memory.writer.verify"])} onCheckedChange={(value) => update("memory.writer.verify", value)} />
          </SettingsRow>
        </SettingsSection>

        <SettingsSection title={text("Retrieval", "检索")}>
          <SettingsRow label={text("Recall method", "检索方法")} description={text("Use ranked automatic recall, or let the Agent inspect Memory only when needed.", "使用自动排序检索，或仅由 Agent 在需要时查看记忆。") }>
            <SimpleSelect aria-label={text("Recall method", "检索方法")} className="w-auto min-w-48 max-w-64" disabled={controlsDisabled} value={retrieval} onValueChange={(value) => update("memory.retrieval.method", value)} options={[
              { value: "auto", label: text("Auto · Hybrid when available", "自动 · 可用时混合") },
              { value: "agent", label: text("Agent · On demand", "Agent · 按需查看") },
              { value: "bm25", label: text("Keyword · BM25", "关键词 · BM25") },
              { value: "embedding", disabled: !embeddingAvailable, label: text("Semantic · Embeddings", "语义 · 向量") + (embeddingMissing ? text(" (unavailable)", "（不可用）") : "") },
              { value: "hybrid", disabled: !embeddingAvailable, label: text("Hybrid", "混合") + (embeddingMissing ? text(" (unavailable)", "（不可用）") : "") },
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Embedding model", "向量模型（Embedding）")} description={text("Local ONNX encoder for semantic and hybrid recall. Bilingual/CJK presets avoid English-only drift on Chinese notes.", "语义和混合检索使用的本机 ONNX 向量模型。中英双语/多语预设可避免英文模型在中文记忆上失准。") }>
            <div className="flex flex-wrap items-center justify-end gap-2">
              {memoryStatus ? (
                <Badge variant={embeddingMissing ? "destructive" : "success"} dot>
                  {embeddingAvailable ? text("Available", "可用") : text("Not installed", "未安装")}
                </Badge>
              ) : null}
              {embeddingAvailable && embeddingIsEnglishOnly && (
                <Badge variant="warning">
                  {text("English-only default", "默认仅支持英文")}
                </Badge>
              )}
              <SimpleSelect
                aria-label={text("Embedding model preset", "向量模型预设")}
                disabled={controlsDisabled}
                value={embeddingModel}
                onValueChange={(value) => update("memory.retrieval.embedding_model", value)}
                options={[
                  { value: "", label: text("Default · all-MiniLM (EN)", "默认 · all-MiniLM（英文）") },
                  { value: "multilingual-e5-small", label: text("multilingual-e5-small · Bilingual / CJK", "multilingual-e5-small · 多语/中文推荐") },
                  { value: "bge-small-zh", label: text("bge-small-zh · Chinese + English", "bge-small-zh · 中英双语") },
                  { value: "paraphrase-multilingual-minilm", label: text("paraphrase-multilingual · Compact", "paraphrase-multilingual · 轻量多语") },
                  ...(embeddingModel && !EMBEDDING_PRESET_VALUES.has(embeddingModel)
                    ? [{ value: embeddingModel, label: embeddingModel }] : []),
                ]}
              />
              {memoryStatus && embeddingMissing && <Button variant="elevated" type="button" onClick={installEmbedding} disabled={saving || installing}>{installing ? text("Installing…", "安装中…") : memoryStatus.embedding_size ? text(`Install · ${memoryStatus.embedding_size}`, `安装 · ${memoryStatus.embedding_size_zh || memoryStatus.embedding_size}`) : text("Install", "安装")}</Button>}
            </div>
          </SettingsRow>
          <SettingsRow label={text("Hybrid weighting", "混合权重")} description={text("How hybrid recall balances keyword and semantic matches. Automatic leans on keywords for dates, quoted phrases and names.", "混合检索中关键词与语义匹配的比重。自动：查询含日期、引号短语或人名时偏向关键词。") }>
            <SimpleSelect aria-label={text("Hybrid weighting", "混合权重")} disabled={controlsDisabled || (retrieval !== "hybrid" && retrieval !== "auto")} value={String(draft["memory.retrieval.hybrid.weighting"] ?? "auto")} onValueChange={(value) => update("memory.retrieval.hybrid.weighting", value)} options={[
              { value: "auto", label: text("Automatic", "自动") },
              { value: "keyword", label: text("Keyword first · 70 / 30", "关键词优先 · 70 / 30") },
              { value: "balanced", label: text("Balanced · 50 / 50", "均衡 · 50 / 50") },
              { value: "semantic", label: text("Semantic first · 30 / 70", "语义优先 · 30 / 70") },
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Favour well-matched Topics", "同主题加权")} description={text("In hybrid recall, raise a Topic file that several matches come from.", "混合检索时，多条匹配来自同一个主题文件时提高它的排名。") }>
            <Switch aria-label={text("Favour well-matched Topics", "同主题加权")} disabled={controlsDisabled || (retrieval !== "hybrid" && retrieval !== "auto")} checked={Boolean(draft["memory.retrieval.hybrid.file_boost"])} onCheckedChange={(value) => update("memory.retrieval.hybrid.file_boost", value)} />
          </SettingsRow>
          <SettingsRow label={text("Recall depth", "检索数量")} description={text("Maximum matching records added automatically to a turn.", "每个回合自动加入的最大匹配记录数。") }>
            <SimpleSelect aria-label={text("Recall depth", "检索数量")} disabled={controlsDisabled || retrieval === "agent"} value={String(draft["memory.retrieval.top_k"] ?? 5)} onValueChange={(value) => update("memory.retrieval.top_k", Number(value))} options={[3, 5, 8, 10].map((value) => ({ value: String(value), label: `${value} ${text("records", "条记录")}` }))} />
          </SettingsRow>
        </SettingsSection>

        <SettingsSection title={text("Project memory", "项目记忆")}>
          <SettingsRow label={text("Project memory", "项目记忆")} description={text("A conversation in a project also reads that project's own Memory, kept in ~/.openprogram/projects/<project>/memory.", "项目中的对话同时读取该项目自己的记忆，存放在 ~/.openprogram/projects/<项目>/memory。") }>
            <Switch aria-label={text("Project memory", "项目记忆")} disabled={controlsDisabled} checked={projectMemory} onCheckedChange={(value) => update("memory.layers.project", value)} />
          </SettingsRow>
          <SettingsRow label={text("Write to project memory", "写入项目记忆")} description={text("Write what a project's conversations record into that project's Memory instead of the personal one.", "把项目对话要记下的内容写入该项目的记忆，而不是个人记忆。") }>
            <Switch aria-label={text("Write to project memory", "写入项目记忆")} disabled={controlsDisabled || !projectMemory} checked={Boolean(draft["memory.layers.project_writes"])} onCheckedChange={(value) => update("memory.layers.project_writes", value)} />
          </SettingsRow>
        </SettingsSection>

        <SettingsSection title={text("Context and history", "上下文与历史")}>
          <SettingsRow label={text("Core Memory in every chat", "每次对话注入核心记忆")} description={text("Inject the compact Core view into each system prompt.", "把精简的核心视图加入每次系统提示词。") }>
            <Switch aria-label={text("Core Memory in every chat", "每次对话注入核心记忆")} disabled={controlsDisabled} checked={Boolean(draft["memory.core.inject"])} onCheckedChange={(value) => update("memory.core.inject", value)} />
          </SettingsRow>
          <SettingsRow label={text("Core Memory token budget", "核心记忆 Token 预算")} description={text("Maximum stripped tokens rendered from topics/core.md into MEMORY.md (footnotes are excluded from this budget).", "从 topics/core.md 渲染进 MEMORY.md 的正文 Token 上限（来源脚注不计入预算）。") }>
            <SimpleSelect aria-label={text("Core Memory token budget", "核心记忆 Token 预算")} disabled={controlsDisabled || !draft["memory.core.inject"]} value={coreMaxTokens} onValueChange={(value) => update("memory.core.max_tokens", Number(value))} options={[
              ...(!["1000", "2000", "3000", "4000", "6000"].includes(coreMaxTokens) ? [{ value: coreMaxTokens, label: text(`${coreMaxTokens} tokens`, `${coreMaxTokens} Token`) }] : []),
              { value: "1000", label: text("1,000 tokens · Compact", "1,000 tokens · 紧凑") },
              { value: "2000", label: text("2,000 tokens · Default", "2,000 tokens · 默认") },
              { value: "3000", label: text("3,000 tokens", "3,000 tokens") },
              { value: "4000", label: text("4,000 tokens · Extended", "4,000 tokens · 扩展") },
              { value: "6000", label: text("6,000 tokens · Large", "6,000 tokens · 大容量") },
            ]} />
          </SettingsRow>
          <SettingsRow label={text("Recent view size", "近期记忆条数")} description={text("Number of latest records retained after the next Memory write.", "下次记忆写入后保留的最新记录数量。") }>
            <SimpleSelect aria-label={text("Recent view size", "近期记忆条数")} disabled={controlsDisabled} value={String(draft["memory.recent.limit"] ?? 50)} onValueChange={(value) => update("memory.recent.limit", Number(value))} options={[25, 50, 100].map((value) => ({ value: String(value), label: `${value} ${text("records", "条记录")}` }))} />
          </SettingsRow>
          <SettingsRow label={text("Workspace", "工作区")} description={text("Current Memory data location. Runtime-managed files remain read-only.", "当前记忆数据位置；运行时管理的文件保持只读。") }>
            {memoryStatus ? <span className={styles.pathValue}>{memoryStatus.workspace_path || "~/.openprogram/projects/default/memory"}</span> : null}
          </SettingsRow>
        </SettingsSection>
        <SchemaSettings group="Knowledge" title={text("Knowledge", "知识库")} description={text(
          "The collections themselves are on the Knowledge page, under Abilities.",
          "知识库本身在“能力”下的“知识库”页面中管理。",
        )} />
    </SettingsPage>
  );
}

function LifecycleStep({ icon, label, value, warn = false }: { icon: ReactNode; label: string; value: string; warn?: boolean }) {
  return (
    <div className={styles.lifecycleStep}>
      <span className={styles.lifecycleLabel}>{label}</span>
      <HoverTip label={value}>
        <strong className={warn ? styles.lifecycleWarn : undefined}>
          {icon}
          <span className="min-w-0 truncate">{value}</span>
        </strong>
      </HoverTip>
    </div>
  );
}
