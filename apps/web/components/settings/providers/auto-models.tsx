"use client";

/**
 * Which enabled models Auto may use, by class (setting `auto_model.exclude`).
 * The class comes from the price, or from the name of a model without one
 * (openprogram/models/listing/auto_model.py). Only what is left out is
 * stored, so a model enabled later may be used.
 */
import { useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Switch } from "@/components/ui/switch";
import { useTranslation } from "@/lib/i18n";
import { classLabel } from "@/lib/models/auto-model";
import { jsonFetch } from "@/lib/net/fetch-client";
import { AUTO_MODELS_URL } from "@/lib/settings/settings-urls";
import { fmtPrice } from "./status/model";

export interface AutoModelRow {
  provider: string;
  id: string;
  name: string;
  class: string;
  /** Dollars per million tokens, three parts input to one part output. */
  price_per_million: number | null;
  allowed: boolean;
  ready: boolean;
}

const CLASSES = ["fast", "balanced", "frontier"] as const;
const refOf = (row: AutoModelRow) => `${row.provider}/${row.id}`;

function stored(excluded: unknown): string[] {
  return Array.isArray(excluded) ? excluded.filter((item): item is string => typeof item === "string") : [];
}

/** The stored list after one switch: other entries stay, also those of models that are not enabled now. */
export function withModel(excluded: unknown, ref: string, allowed: boolean): string[] {
  const refs = stored(excluded);
  return allowed ? refs.filter((item) => item !== ref) : [...new Set([...refs, ref])];
}

/** `withModel` for all models of a class. */
export function withModels(excluded: unknown, refs: readonly string[], allowed: boolean): string[] {
  return refs.reduce<string[]>((left, ref) => withModel(left, ref, allowed), stored(excluded));
}

/** The stored list with the switches of this moment applied: each is saved
 *  after the one before it, from the list as the person sees it. */
function useExcluded(excluded: unknown, onSave: (refs: string[]) => void | Promise<void>) {
  const [shown, setShown] = useState<string[] | null>(null);
  const latest = useRef<string[] | null>(null);
  const saving = useRef<Promise<void>>(Promise.resolve());
  function change(refs: readonly string[], allowed: boolean) {
    const next = withModels(latest.current ?? excluded, refs, allowed);
    latest.current = next;
    setShown(next);
    saving.current = saving.current.then(async () => {
      // A newer switch is saved with this one.
      if (latest.current !== next) return;
      try {
        await onSave(next);
      } finally {
        // Saved, or refused: what is stored is shown again.
        if (latest.current === next) {
          latest.current = null;
          setShown(null);
        }
      }
    });
  }
  return { left: new Set(shown ?? stored(excluded)), change };
}

export function AutoModels({ excluded, onSave }: { excluded: unknown; onSave: (refs: string[]) => void | Promise<void> }) {
  const { text } = useTranslation();
  const { left, change } = useExcluded(excluded, onSave);
  const { data, error } = useQuery({
    queryKey: ["models-enabled", "auto"],
    queryFn: () => jsonFetch<{ models: AutoModelRow[] }>(AUTO_MODELS_URL),
  });
  if (error) {
    return <p role="alert" className="text-fs-xs text-danger-soft">{text("The models could not be read.", "未能读取模型。")}</p>;
  }
  if (!data) return <DelayedLoading rows={3} />;
  if (!data.models.length) {
    return (
      <p className="text-fs-xs text-text-muted">
        {text("No model is enabled yet. Connect a provider first.", "还没有启用的模型，请先连接一个服务商。")}
      </p>
    );
  }
  const use: Record<(typeof CLASSES)[number], string> = {
    fast: text("simple messages", "简单的消息"),
    balanced: text("ordinary messages", "普通消息"),
    frontier: text("demanding messages", "较复杂的消息"),
  };
  return (
    <div className="flex w-full flex-col gap-3" data-auto-models="">
      {data.models.every((row) => left.has(refOf(row))) ? (
        <p role="status" className="text-fs-xs text-danger-soft">
          {text("Auto may use none of these models, so messages on Auto fail.", "“自动”不能使用任何模型，设为自动的消息会失败。")}
        </p>
      ) : null}
      {CLASSES.map((name) => {
        const rows = data.models.filter((row) => row.class === name);
        const allUsed = rows.every((row) => !left.has(refOf(row)));
        return rows.length ? (
          <section key={name} aria-label={classLabel(name, text)}>
            <div className="mb-1 flex min-h-6 items-center gap-2">
              <h4 className="m-0 min-w-0 flex-1 text-fs-xs font-medium text-text-secondary">
                {classLabel(name, text)}{" "}
                <span className="font-normal text-text-muted">{use[name]}</span>
              </h4>
              {rows.length > 1 ? (
                <Button variant="ghost" size="xs" onClick={() => change(rows.map(refOf), !allUsed)}
                  aria-label={allUsed
                    ? text(`Use no ${classLabel(name, text)} model`, `不使用任何${classLabel(name, text)}模型`)
                    : text(`Use every ${classLabel(name, text)} model`, `使用所有${classLabel(name, text)}模型`)}>
                  {allUsed ? text("Use none", "全部不用") : text("Use all", "全部使用")}
                </Button>
              ) : null}
            </div>
            <ul className="m-0 flex list-none flex-col p-0">
              {rows.map((row) => (
                <li key={refOf(row)} className="flex min-h-(--ui-button-h-lg) items-center gap-2 text-fs-sm">
                  <span className="min-w-0 flex-1">
                    <span className="block truncate">{row.name}</span>
                    <span className="block truncate text-fs-xs text-text-muted sm:hidden">{row.provider}</span>
                  </span>
                  <span className="hidden shrink-0 text-fs-xs text-text-muted sm:inline">{row.provider}</span>
                  {row.ready ? null : (
                    <span className="shrink-0 text-fs-xs text-text-muted">{text("Cannot answer now", "现在不能回答")}</span>
                  )}
                  {row.price_per_million == null ? null : (
                    <span className="shrink-0 text-fs-xs text-text-muted">
                      {text(`$${fmtPrice(row.price_per_million)} / 1M`, `$${fmtPrice(row.price_per_million)} / 百万`)}
                    </span>
                  )}
                  <Switch
                    size="sm"
                    checked={!left.has(refOf(row))}
                    onCheckedChange={(on) => change([refOf(row)], on)}
                    aria-label={text(`Auto may use ${row.name} (${row.provider})`, `允许自动使用 ${row.name}（${row.provider}）`)}
                  />
                </li>
              ))}
            </ul>
          </section>
        ) : null;
      })}
    </div>
  );
}
