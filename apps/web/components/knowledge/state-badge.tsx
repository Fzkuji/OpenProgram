"use client";

import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { useTranslation } from "@/lib/i18n";
import type { CollectionStatus } from "@/lib/knowledge/collections";

/** The state of a collection beside its name; a ready one needs no words. */
export function CollectionBadge({ status, stopped }: { status: CollectionStatus; stopped?: boolean }) {
  const { text } = useTranslation();
  const states: Record<CollectionStatus, [BadgeVariant, string] | null> = {
    ready: null,
    empty: ["muted", text("Empty", "空")],
    updating: ["accent", text("Updating", "正在更新")],
    interrupted: ["warning", stopped ? text("Stopped", "已停止") : text("Interrupted", "已中断")],
    failed: ["destructive", text("Update failed", "更新失败")],
    attention: ["warning", text("Needs attention", "需要处理")],
  };
  const state = states[status];
  return state ? <Badge variant={state[0]}>{state[1]}</Badge> : null;
}
