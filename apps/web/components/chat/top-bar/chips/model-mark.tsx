/**
 * The model chip's icon: the logo of the provider the model is called
 * through (OpenAI, Anthropic, OpenRouter...), the same logos the
 * Settings provider list shows, drawn by BrandMark; a harness (Codex)
 * shows its maker's. Providers without a
 * logo (custom, local, generic OpenAI-compatible endpoints) show the chip
 * glyph, which says "a model" without naming a maker it may not be; Auto
 * shows stars.
 *
 * It sits in the composer (the model chip and the model menu's provider
 * rows), so both the logo and the glyph fill their 16 px box and grow to
 * 18 px on hover (fit="fill").
 */
"use client";

import { BrandMark } from "@/components/brand-mark";
import { SolarIcon } from "@/components/solar-icons";
import { providerLogo } from "@/components/settings/providers/icons/provider-icon";
import { agentLogo, harnessMark } from "@/lib/models/harnesses";
import { isAuto } from "@/lib/models/auto-model";
import { cn } from "@/lib/utils";

/** Shown when the provider has no logo. */
export const MODEL_FALLBACK_ICON = "cpu";

interface MarkProps {
  size?: number;
  className?: string;
  attributes?: Record<`data-${string}`, string | undefined>;
}

export function ModelMark({ provider, size = 16, className, attributes }: MarkProps & { provider?: string }) {
  const logo = providerLogo(harnessMark(provider));
  if (!logo) {
    return <SolarIcon {...attributes} name={isAuto(provider) ? "stars" : MODEL_FALLBACK_ICON} size={size} fit="fill" className={cn("shrink-0", className)} aria-hidden="true" />;
  }
  return <BrandMark logo={logo} size={size} fit="fill" className={className} attributes={{ ...attributes, "data-provider-logo": provider }} />;
}

/** An outside agent's own logo (Codex, Claude Code), for where the agent
 *  rather than its model's maker is meant: the Harness chip and its menu. */
export function AgentMark({ harness, size = 16, fit = "fill", className, attributes }: MarkProps & {
  harness?: string | null; fit?: "fill" | "contain";
}) {
  const logo = providerLogo(agentLogo(harness));
  if (!logo) return <ModelMark provider={harness ?? undefined} size={size} className={className} attributes={attributes} />;
  return <BrandMark logo={logo} size={size} fit={fit} className={className} attributes={{ ...attributes, "data-agent-logo": harness ?? undefined }} />;
}
