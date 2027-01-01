"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Field, FieldContent, FieldDescription, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useTranslation } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import {
  buildModelInputModalities,
  DEFAULT_CUSTOM_CONTEXT_WINDOW,
  DEFAULT_LOCAL_CONTEXT_WINDOW,
  DEFAULT_LOCAL_MAX_TOKENS,
  modelHasVision,
  parsePositiveInt,
  type ModelUpsertPayload,
  type ModelUpsertResponse,
} from "@/lib/settings/provider-config";

import type { Model, Provider } from "../types";

/** Edit a local or custom model's capabilities (`vision` / `input`, `reasoning`)
 *  and token limits (`context_window`, `max_tokens`) via
 *  `POST /api/providers/{provider_id}/models`. */
export function ModelCapabilitiesDialog({
  provider,
  model,
  onClose,
  onSaved,
}: {
  provider: Provider;
  model: Model;
  onClose: () => void;
  onSaved: () => void;
}) {
  const { text } = useTranslation();
  const defaultContext = provider.local ? DEFAULT_LOCAL_CONTEXT_WINDOW : DEFAULT_CUSTOM_CONTEXT_WINDOW;
  const [vision, setVision] = useState(() => modelHasVision(model));
  const [reasoning, setReasoning] = useState(() => Boolean(model.reasoning));
  const [contextWindow, setContextWindow] = useState(() => String(model.context_window || defaultContext));
  const [maxTokens, setMaxTokens] = useState(() => String(model.max_tokens || DEFAULT_LOCAL_MAX_TOKENS));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save() {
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
        id: model.id,
        ...(model.name ? { name: model.name } : {}),
        context_window: parsedContext,
        max_tokens: parsedMaxTokens,
        vision,
        input: buildModelInputModalities(model.input ?? model.input_modalities, vision),
        reasoning,
      };
      const response = await fetch(`/api/providers/${encodeURIComponent(provider.id)}/models`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const result = await response.json().catch((): ModelUpsertResponse => ({})) as ModelUpsertResponse;
      if (!response.ok || result.error) {
        setError(errorDetailText(result.error, text("Could not update model settings.", "无法更新模型设置。")));
        return;
      }
      onSaved();
      onClose();
    } catch {
      setError(text(
        "Could not update model settings. Check the connection and try again.",
        "无法更新模型设置，请检查连接后重试。",
      ));
    } finally {
      setBusy(false);
    }
  }

  const visionId = `edit-model-vision-${model.id}`;
  const reasoningId = `edit-model-reasoning-${model.id}`;
  const contextId = `edit-model-context-${model.id}`;
  const maxTokensId = `edit-model-max-tokens-${model.id}`;

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
      <DialogContent className="sm:max-w-[440px]" data-model-capabilities-dialog={model.id}>
        <DialogHeader>
          <DialogTitle>{text("Edit model", "编辑模型")}</DialogTitle>
          <DialogDescription className="font-mono text-fs-sm text-text-muted">{model.id}</DialogDescription>
        </DialogHeader>
        <form
          id="edit-model-capabilities-form"
          className="flex flex-col gap-4"
          onSubmit={(e) => {
            e.preventDefault();
            if (!busy) void save();
          }}
        >
          <Field orientation="horizontal" className="items-center justify-between gap-3">
            <FieldContent>
              <FieldLabel htmlFor={visionId}>{text("Vision (image input)", "视觉（图像输入）")}</FieldLabel>
              <FieldDescription className="text-fs-xs">
                {text("Allow sending image attachments to this model.", "允许向此模型发送图像附件。")}
              </FieldDescription>
            </FieldContent>
            <Switch
              id={visionId}
              checked={vision}
              disabled={busy}
              aria-label={text("Vision (image input)", "视觉（图像输入）")}
              onCheckedChange={setVision}
            />
          </Field>

          <Field orientation="horizontal" className="items-center justify-between gap-3">
            <FieldContent>
              <FieldLabel htmlFor={reasoningId}>{text("Thinking / Reasoning", "思考（推理链）")}</FieldLabel>
              <FieldDescription className="text-fs-xs">
                {text("Show reasoning chains and enable thinking controls.", "显示推理思考链并启用思考控制。")}
              </FieldDescription>
            </FieldContent>
            <Switch
              id={reasoningId}
              checked={reasoning}
              disabled={busy}
              aria-label={text("Thinking / Reasoning", "思考（推理链）")}
              onCheckedChange={setReasoning}
            />
          </Field>

          <div className="grid grid-cols-2 gap-3">
            <Field>
              <FieldLabel htmlFor={contextId}>{text("Context window", "上下文窗口")}</FieldLabel>
              <Input
                id={contextId}
                type="number"
                min="1"
                disabled={busy}
                aria-label={text("Context window", "上下文窗口")}
                value={contextWindow}
                onChange={(e) => setContextWindow(e.target.value)}
              />
            </Field>
            <Field>
              <FieldLabel htmlFor={maxTokensId}>{text("Max output tokens", "最大输出 Token 数")}</FieldLabel>
              <Input
                id={maxTokensId}
                type="number"
                min="1"
                disabled={busy}
                aria-label={text("Max output tokens", "最大输出 Token 数")}
                value={maxTokens}
                onChange={(e) => setMaxTokens(e.target.value)}
              />
            </Field>
          </div>

          {error ? <FieldError role="alert">{error}</FieldError> : null}
        </form>
        <DialogFooter>
          <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>
            {text("Cancel", "取消")}
          </Button>
          <Button type="submit" form="edit-model-capabilities-form" disabled={busy}>
            {busy ? text("Saving…", "保存中…") : text("Save", "保存")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
