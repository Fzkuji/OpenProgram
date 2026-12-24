"use client";

/**
 * The card above the input box while the next message goes to several
 * models: the models with their thinking effort, the tools they may use and
 * about what it costs (lib/chat/compare/compare-models.ts). It opens from the
 * + menu, the phone's settings, /compare and the shortcut `chat.compareModels`,
 * and closes when the message is sent.
 */
import { Plus, RotateCcw, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { SimpleSelect } from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { formatTokens } from "@/lib/chat/context-occupancy";
import {
  addCompareColumn, closeCompare, compareProblem, estimateComparison, estimateText, filesNote, formatUsd, MIN_COLUMNS,
  nextColumn, onlyOneModel, reloadCompareOptions, removeCompareColumn, setCompareColumn, setCompareTools, toggleCompare, useCompare,
  type CompareModel, type CompareSetup, type CompareTools,
} from "@/lib/chat/compare/compare-models";
import { formatEffortLabel } from "@/lib/effort/effort-color";
import { useTranslation } from "@/lib/i18n";
import { useShortcut } from "@/lib/keybindings/use-keybindings";
import { navigate } from "@/lib/nav/navigate";
import styles from "./compare.module.css";

/** The shortcut of the chat in front. */
export function useCompareShortcut(chat: string | null, focused: boolean): void {
  useShortcut("chat.compareModels", () => {
    if (!chat || !focused) return false;
    toggleCompare(chat);
    return true;
  }, Boolean(chat));
}

/** The draft: it decides what the comparison costs and who can read it. */
interface Draft {
  message: string;
  /** How many pictures and how many other files it has. */
  pictures: number;
  files: number;
}

export function CompareSetupCard({ chat, ...draft }: Draft & { chat: string | null }) {
  const setup = useCompare((s) => (chat ? s.setups[chat] : undefined));
  return chat && setup ? <Card chat={chat} setup={setup} {...draft} /> : null;
}

function modelOptions(models: readonly CompareModel[], text: (en: string, zh: string) => string) {
  const groups = new Map<string, { label: string; options: { value: string; label: string }[] }>();
  for (const row of models) {
    const group = groups.get(row.provider) ?? { label: row.provider_label, options: [] };
    group.options.push({ value: row.model, label: row.ready ? row.name : text(`${row.name} · not connected`, `${row.name} · 未连接`) });
    groups.set(row.provider, group);
  }
  return [...groups.values()];
}

function priceText(row: CompareModel | undefined, text: (en: string, zh: string) => string): string {
  if (!row) return "";
  if (row.included) return text("Covered by your plan", "在套餐内");
  if (row.price_in == null || row.price_out == null) return text("Price unknown", "价格未知");
  if (!row.price_in && !row.price_out) return text("Free", "免费");
  return text(
    `${formatUsd(row.price_in)} in, ${formatUsd(row.price_out)} out per 1M tokens`,
    `每百万 token：输入 ${formatUsd(row.price_in)}，输出 ${formatUsd(row.price_out)}`,
  );
}

/** What to know of a model beside its price before it is asked. */
function modelNotes(row: CompareModel | undefined, contextTokens: number, text: (en: string, zh: string) => string): string[] {
  if (!row) return [];
  return [
    row.vision ? "" : text("reads no pictures", "不支持图片"),
    row.ready ? "" : text("not connected: it cannot answer until you sign in", "未连接：登录后才能回答"),
    row.context_window && contextTokens > row.context_window
      ? text(`reads ${formatTokens(row.context_window)} tokens, less than this conversation has`, `最多读取 ${formatTokens(row.context_window)} token，少于此对话的长度`) : "",
  ].filter(Boolean);
}

function Card({ chat, setup, message, pictures, files }: Draft & { chat: string; setup: CompareSetup }) {
  const { text } = useTranslation();
  const { options, request, error } = setup;
  const models = options?.models ?? [];
  const problem = compareProblem(setup, pictures > 0, text);
  const unreadFiles = filesNote(request.tools, message, files, text);
  const estimate = estimateComparison(options, request.columns, message, pictures);
  const needsModels = options !== null && (!models.length || onlyOneModel(models, request.columns));
  const close = () => {
    closeCompare(chat);
    document.querySelector<HTMLElement>(`[data-composer-session="${CSS.escape(chat)}"] textarea`)?.focus();
  };

  return (
    <section
      className={styles.card}
      aria-label={text("Compare models", "比较模型")}
      data-compare-setup=""
      onKeyDown={(event) => {
        // Esc in the input box stops the turn; here it only closes the card.
        if (event.key !== "Escape" || event.defaultPrevented) return;
        event.preventDefault();
        event.stopPropagation();
        close();
      }}
    >
      <header className="flex min-h-(--ui-button-h-lg) items-center gap-1.5 pl-3.5 pr-2">
        <span className={styles.title}>{text("Compare models", "比较模型")}</span>
        <span className={styles.sub}>
          {text("Your next message goes to each of them. You choose the reply to go on with.", "下一条消息会发给每个模型，由你选择从哪条回复继续。")}
        </span>
        <Button variant="ghost" size="icon-xs" aria-label={text("Do not compare", "不比较")} onClick={close}>
          <X aria-hidden="true" />
        </Button>
      </header>
      {error ? (
        <div className="flex items-center gap-1.5 px-3.5 pb-2.5">
          <p className={`${styles.error} min-w-0 flex-1`} role="alert">{error}</p>
          <Button variant="ghost" size="xs" onClick={() => reloadCompareOptions(chat)}>
            <RotateCcw aria-hidden="true" />{text("Try again", "重试")}
          </Button>
        </div>
      ) : !options ? (
        <p className={`${styles.muted} flex items-center gap-1.5 px-3.5 pb-2.5`}><Spinner />{text("Reading the models…", "正在读取模型…")}</p>
      ) : (
        <>
          <ul className={styles.choices}>
            {request.columns.map((column, index) => {
              const row = models.find((item) => item.model === column.model);
              const label = text(`Model ${index + 1}`, `模型 ${index + 1}`);
              return (
                <li key={index} className="grid min-w-0 content-start gap-1">
                  <div className="flex items-center gap-1.5">
                    <SimpleSelect
                      size="sm"
                      className="w-full min-w-0 flex-1"
                      aria-label={label}
                      value={column.model}
                      placeholder={column.model}
                      options={row ? modelOptions(models, text) : [{ value: column.model, label: column.model, disabled: true }, ...modelOptions(models, text)]}
                      onValueChange={(model) => setCompareColumn(chat, index, model, column.effort)}
                    />
                    {row?.thinking_levels.length ? (
                      <SimpleSelect
                        size="sm"
                        className="w-auto"
                        aria-label={text(`Thinking effort of ${label.toLowerCase()}`, `${label}的思考强度`)}
                        value={column.effort ?? ""}
                        placeholder={text("Effort", "强度")}
                        options={row.thinking_levels.map((level) => ({ value: level, label: formatEffortLabel(level) }))}
                        onValueChange={(effort) => setCompareColumn(chat, index, column.model, effort)}
                      />
                    ) : null}
                    <Button
                      variant="ghost"
                      size="icon-xs"
                      disabled={request.columns.length <= MIN_COLUMNS}
                      aria-label={text(`Remove ${label.toLowerCase()}`, `移除${label}`)}
                      onClick={() => removeCompareColumn(chat, index)}
                    >
                      <X aria-hidden="true" />
                    </Button>
                  </div>
                  <p className={styles.muted}>
                    {[priceText(row, text), ...modelNotes(row, options.context_tokens, text)].filter(Boolean).join(" · ")}
                  </p>
                </li>
              );
            })}
          </ul>
          <footer className={styles.foot}>
            <Button variant="ghost" size="xs" disabled={!nextColumn(models, request.columns)} onClick={() => addCompareColumn(chat)}>
              <Plus aria-hidden="true" />{text("Add a model", "添加模型")}
            </Button>
            <HoverTip label={(
              <TipBody
                title={text("Tools of the compared models", "被比较的模型可用的工具")}
                detail={text(
                  "Every model would run the same command or change the same file, so tools that change something are not offered. They can read files and the web if you allow it.",
                  "每个模型都会运行同样的命令或改动同一个文件，所以不提供会改动内容的工具。你可以允许它们读取文件和网页。",
                )}
              />
            )}>
              <span>
                <SimpleSelect<CompareTools>
                  size="sm"
                  className="w-auto"
                  aria-label={text("Tools", "工具")}
                  value={request.tools}
                  options={[
                    { value: "none", label: text("No tools", "不使用工具") },
                    { value: "read_only", label: text("Read-only tools", "只读工具") },
                  ]}
                  onValueChange={(tools) => setCompareTools(chat, tools)}
                />
              </span>
            </HoverTip>
            {unreadFiles ? <span className={styles.warn} role="status">{unreadFiles}</span> : null}
            {needsModels ? (
              <Button variant="ghost" size="xs" onClick={() => navigate("/settings/providers?add=1")}>
                {text("Open Model Services", "打开模型服务设置")}
              </Button>
            ) : null}
            {problem ? <span className={`${styles.warn} ml-auto text-right`} role="status">{problem}</span> : (
              <HoverTip label={(
                <TipBody
                  title={text("A rough estimate", "粗略估算")}
                  detail={text(
                    `Each model reads the conversation (${formatTokens(options.context_tokens)} tokens) and your message; a reply is counted as ${formatTokens(options.reply_tokens)} tokens. Long replies, thinking and tools cost more.`,
                    `每个模型都会读取对话（${formatTokens(options.context_tokens)} token）和你的消息；一条回复按 ${formatTokens(options.reply_tokens)} token 计算。更长的回复、思考和工具会更贵。`,
                  )}
                />
              )}>
                <span className={`${styles.muted} ml-auto text-right`} tabIndex={0} data-compare-estimate="">{estimateText(estimate, text)}</span>
              </HoverTip>
            )}
          </footer>
        </>
      )}
    </section>
  );
}
