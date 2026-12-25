"use client";

/**
 * The line a reply carries when the model chosen for it failed before it
 * wrote anything and another one answered: "GPT-6 answered: Claude Opus 5 was
 * overloaded". A reply that failed on every model names each of them. Auto always goes on this way; for a model picked by name it is
 * the setting Fallback models.
 */
import { useQuery } from "@tanstack/react-query";

import { useTranslation } from "@/lib/i18n";
import { answeredBy, switchLine } from "@/lib/models/auto-model";
import { PICKER_QUERY_KEY } from "@/lib/models/provider-state";
import { api } from "@/lib/net/api";
import type { ChatMsg } from "@/lib/session-store/types";

type Text = ReturnType<typeof useTranslation>["text"];
type Models = Parameters<typeof answeredBy>[1];

export function modelSwitchLine(
  tried: NonNullable<ChatMsg["modelSwitch"]>, answered: string | null, models: Models, text: Text,
): string {
  return switchLine(tried, answered, (ref) => answeredBy(ref, models)?.name ?? ref, text);
}

export function ModelSwitchNotice({ tried, modelRef, failed }: {
  tried?: ChatMsg["modelSwitch"]; modelRef?: string; failed?: boolean;
}) {
  return tried?.length ? <Line tried={tried} answered={failed ? null : modelRef ?? null} /> : null;
}

function Line({ tried, answered }: { tried: NonNullable<ChatMsg["modelSwitch"]>; answered: string | null }) {
  const { text } = useTranslation();
  const { data } = useQuery({ queryKey: PICKER_QUERY_KEY, queryFn: api.listPickerModels });
  return (
    <p className="m-0 pb-1 text-fs-xs text-text-muted" role="status" data-model-switch="">
      {modelSwitchLine(tried, answered, data?.models, text)}
    </p>
  );
}
