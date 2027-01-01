"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Field, FieldError } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { HoverTip } from "@/components/ui/tooltip";
import { SettingsHeading } from "@/components/settings/settings-ui";
import { useTranslation } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import {
  buildModelInputModalities,
  DEFAULT_CUSTOM_CONTEXT_WINDOW,
  DEFAULT_LOCAL_CONTEXT_WINDOW,
  DEFAULT_LOCAL_MAX_TOKENS,
  parsePositiveInt,
  type ModelUpsertPayload,
  type ModelUpsertResponse,
} from "@/lib/settings/provider-config";

import { refreshAgentChip, type Provider } from "../types";

/** Add a manual model row with token limits and Vision / Thinking capability
 *  toggles for local and custom providers (`POST /api/providers/{id}/models`). */
export function AddModelSection({
  provider,
  onAdded,
}: {
  provider: Provider;
  onAdded: () => void;
}) {
  const { text } = useTranslation();
  const defaultContext = provider.local ? DEFAULT_LOCAL_CONTEXT_WINDOW : DEFAULT_CUSTOM_CONTEXT_WINDOW;
  const [manualId, setManualId] = useState("");
  const [contextWindow, setContextWindow] = useState(() => String(defaultContext));
  const [maxTokens, setMaxTokens] = useState(() => String(DEFAULT_LOCAL_MAX_TOKENS));
  const [vision, setVision] = useState(false);
  const [reasoning, setReasoning] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function addManualModel() {
    const mid = manualId.trim();
    if (!mid) return;
    const parsedContext = parsePositiveInt(contextWindow);
    const parsedMaxTokens = parsePositiveInt(maxTokens);
    if (parsedContext === null || parsedMaxTokens === null) {
      setError(text(
        "Context window and max output tokens must be positive integers.",
        "上下文窗口和最大输出 Token 数必须是正整数。",
      ));
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const payload: ModelUpsertPayload = {
        id: mid,
        context_window: parsedContext,
        max_tokens: parsedMaxTokens,
        vision,
        input: buildModelInputModalities(undefined, vision),
        reasoning,
      };
      const response = await fetch(`/api/providers/${encodeURIComponent(provider.id)}/models`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const result = await response.json().catch((): ModelUpsertResponse => ({})) as ModelUpsertResponse;
      if (!response.ok || result.error) {
        setError(errorDetailText(result.error, text("Could not save the model.", "无法保存模型。")));
        return;
      }
      setManualId("");
      setVision(false);
      setReasoning(false);
      refreshAgentChip();
      onAdded();
    } catch {
      setError(text(
        "Could not save the model. Check the connection and try again.",
        "无法保存模型，请检查连接后重试。",
      ));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section
      className="flex flex-col gap-3"
      aria-label={text("Add model by id", "手动添加模型")}
      data-add-model-section
    >
      <SettingsHeading title={text("Add model by id", "手动添加模型")} />
      <form
        className="flex flex-col gap-3"
        onSubmit={(e) => {
          e.preventDefault();
          if (manualId.trim() && !busy) void addManualModel();
        }}
      >
        <Field orientation="horizontal" className="flex-wrap" data-invalid={error ? true : undefined}>
          <Input
            className="min-w-[180px] flex-1"
            placeholder={provider.local
              ? text("Model ID (e.g. qwen3.5:9b)", "模型 ID（如 qwen3.5:9b）")
              : text("Model ID (e.g. my-model)", "模型 ID（如 my-model）")}
            aria-label={text("Model id", "模型 id")}
            value={manualId}
            onChange={(e) => setManualId(e.target.value)}
          />
          <HoverTip label={text("Context window", "上下文窗口")}>
            <Input
              type="number"
              min="1"
              className="w-[116px]"
              aria-label={text("Context window", "上下文窗口")}
              value={contextWindow}
              onChange={(e) => setContextWindow(e.target.value)}
            />
          </HoverTip>
          <HoverTip label={text("Max output tokens", "最大输出 Token 数")}>
            <Input
              type="number"
              min="1"
              className="w-[104px]"
              aria-label={text("Max output tokens", "最大输出 Token 数")}
              value={maxTokens}
              onChange={(e) => setMaxTokens(e.target.value)}
            />
          </HoverTip>
          <Button type="submit" disabled={!manualId.trim() || busy}>
            {busy ? text("Adding…", "添加中…") : text("Add", "添加")}
          </Button>
        </Field>
        <div className="flex flex-wrap items-center gap-4">
          <label className="flex items-center gap-2 text-fs-sm text-text-primary">
            <Checkbox
              checked={vision}
              disabled={busy}
              aria-label={text("Vision (image input)", "视觉（图像输入）")}
              onCheckedChange={(checked) => setVision(checked === true)}
            />
            <span>{text("Vision (image input)", "视觉（图像输入）")}</span>
          </label>
          <label className="flex items-center gap-2 text-fs-sm text-text-primary">
            <Checkbox
              checked={reasoning}
              disabled={busy}
              aria-label={text("Thinking / Reasoning", "思考（推理链）")}
              onCheckedChange={(checked) => setReasoning(checked === true)}
            />
            <span>{text("Thinking / Reasoning", "思考（推理链）")}</span>
          </label>
        </div>
        {error ? <FieldError role="alert">{error}</FieldError> : null}
      </form>
    </section>
  );
}
