"use client";

/**
 * AvatarPicker — the customisation UI shown on the settings page.
 *
 * Types first (Generated / Letter / Upload, and Character where the
 * caller offers it). Generated then exposes a compact style control plus
 * a same-style variant grid. Letter edits the profile's initial + colour
 * here. Upload keeps the existing file → data-URL path. Character picks a
 * Bot shape and colour.
 */

import { useEffect, useRef, useState, type CSSProperties } from "react";

import { ImagePlus, RefreshCw } from "lucide-react";

import { useTranslation } from "@/lib/i18n";
import { Button } from "@/components/ui/button";
import {
  Field,
  FieldDescription,
  FieldError,
  FieldGroup,
  FieldLabel,
  FieldTitle,
} from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Toggle } from "@/components/ui/toggle";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";

import { Avatar } from "./avatar";
import { BOT_COLORS, BOT_COLOR_IDS, BOT_SHAPES, isBotColor, isBotShape, type BotColor, type BotShape } from "./bot/catalog";
import { botLookFor } from "./bot/identity";
import { AVATAR_STYLES } from "./style-options";
import type { AvatarConfig, AvatarKind, AvatarStyle } from "./types";
import { UPLOAD_ACCEPT, UPLOAD_MAX_BYTES, fileToDataUrl, formatBytes } from "./upload";
import {
  randomAvatarVariants,
  type AvatarVariant,
} from "./variants";

/** The picker types. Maps 1:1 onto ``AvatarConfig.kind``
 *  (``dicebear`` is labelled Generated and ``bot`` Character in the UI). */
export type AvatarSource = AvatarKind;

/** What the profile picker offers. Agents pass their own list. */
const DEFAULT_SOURCES: readonly AvatarSource[] = ["dicebear", "letter", "upload"];

const BOT_COLOR_LABELS: Record<BotColor, readonly [string, string]> = {
  blue: ["Blue", "蓝色"],
  orange: ["Orange", "橙色"],
  green: ["Green", "绿色"],
  violet: ["Violet", "紫罗兰色"],
  pink: ["Pink", "粉色"],
  teal: ["Teal", "青色"],
  yellow: ["Yellow", "黄色"],
  red: ["Red", "红色"],
};

const BOT_SHAPE_LABELS: Record<BotShape, readonly [string, string]> = {
  chat: ["Chat", "对话"],
  controller: ["Controller", "手柄"],
  mug: ["Mug", "马克杯"],
  lightbulb: ["Lightbulb", "灯泡"],
  sprout: ["Sprout", "嫩芽"],
  "watering-can": ["Watering can", "洒水壶"],
  barbell: ["Barbell", "杠铃"],
  book: ["Book", "书本"],
  brain: ["Brain", "大脑"],
  bull: ["Bull", "公牛"],
  bunny: ["Bunny", "兔子"],
  camera: ["Camera", "相机"],
  cat: ["Cat", "猫咪"],
  cloud: ["Cloud", "云朵"],
  ghost: ["Ghost", "幽灵"],
  magnifier: ["Magnifier", "放大镜"],
  "paint-brush": ["Paint brush", "画笔"],
  palette: ["Palette", "调色板"],
  rocket: ["Rocket", "火箭"],
  shield: ["Shield", "盾牌"],
  star: ["Star", "星星"],
  "witch-hat": ["Witch hat", "巫师帽"],
};

/** Concentric 1.5px active-accent ring on shape/variant tiles. Uses box-shadow
 *  (not --tw-ring-shadow) so focus.css never clears selection on click/focus. */
const TILE_ACTIVE_RING = "data-[state=on]:shadow-[0_0_0_1.5px_var(--primary)]";

/** Concentric 2px surface gap + 1.5px active-accent ring on colour swatches so
 *  the accent ring never collides with a swatch's fill or border. */
const SWATCH_ACTIVE_RING =
  "border border-border p-0 data-[state=on]:border-transparent data-[state=on]:shadow-[0_0_0_2px_var(--bg-primary),0_0_0_3.5px_var(--primary)]";

/** Convert a 6-digit hex palette value into a localized human-readable colour
 *  name so screen readers never announce raw hex codes. */
export function describeSwatchColor(
  raw: string,
  text: (en: string, zh: string) => string,
  fallbackIndex?: number,
): string {
  const trimmed = raw.trim();
  if (trimmed.startsWith("#") && trimmed.length === 7) {
    const parsed = Number.parseInt(trimmed.slice(1), 16);
    if (Number.isFinite(parsed)) {
      const r = ((parsed >> 16) & 255) / 255;
      const g = ((parsed >> 8) & 255) / 255;
      const b = (parsed & 255) / 255;
      const max = Math.max(r, g, b);
      const min = Math.min(r, g, b);
      const delta = max - min;
      const lightness = (max + min) / 2;
      const saturation = delta ? delta / (1 - Math.abs(2 * lightness - 1)) : 0;
      if (saturation < 0.12) {
        if (lightness > 0.85) return text("Light gray", "浅灰色");
        if (lightness < 0.25) return text("Charcoal", "深灰色");
        return text("Gray", "灰色");
      }
      let hue = 0;
      if (delta) {
        if (max === r) hue = ((g - b) / delta + (g < b ? 6 : 0)) * 60;
        else if (max === g) hue = ((b - r) / delta + 2) * 60;
        else hue = ((r - g) / delta + 4) * 60;
      }
      if (hue < 8 || hue >= 340) return text("Rose", "玫瑰红");
      if (hue < 22) return text("Coral", "珊瑚红");
      if (hue < 34) return saturation >= 0.68 ? text("Orange", "橙色") : text("Terracotta", "陶土橙");
      if (hue < 42) return text("Ochre", "琥珀金");
      if (hue < 65) return text("Gold", "金黄色");
      if (hue < 98) return text("Lime", "青柠绿");
      if (hue < 145) return saturation >= 0.33 ? text("Green", "绿色") : text("Sage", "鼠尾草绿");
      if (hue < 174) return text("Emerald", "翠绿色");
      if (hue < 186) return text("Teal", "青色");
      if (hue < 205) return text("Cyan", "天青色");
      if (hue < 245) return saturation >= 0.7 ? text("Blue", "蓝色") : text("Periwinkle", "灰蓝色");
      if (hue < 290) return lightness >= 0.69 ? text("Lavender", "薰衣草紫") : text("Violet", "紫罗兰色");
      return lightness >= 0.62 ? text("Pink", "粉色") : text("Berry", "莓果粉");
    }
  }
  return fallbackIndex != null
    ? text(`Color ${fallbackIndex + 1}`, `颜色 ${fallbackIndex + 1}`)
    : text("Custom color", "自定义颜色");
}

function avatarConfigKey(cfg: AvatarConfig | undefined, seedKey: string): string {
  return `${seedKey}|${cfg?.kind ?? ""}|${cfg?.style ?? ""}|${cfg?.seed ?? ""}|${cfg?.shape ?? ""}|${cfg?.color ?? ""}|${cfg?.file ? "1" : "0"}`;
}

/** Inspect a config to figure out which type to highlight.
 *  ``undefined`` → Generated (the default DiceBear style). */
export function sourceOf(cfg: AvatarConfig | undefined): AvatarSource {
  if (!cfg) return "dicebear";
  if (cfg.kind === "upload") return "upload";
  if (cfg.kind === "letter") return "letter";
  if (cfg.kind === "bot") return "bot";
  return "dicebear";
}

/** Sixteen stable seeds fill the first Generated batch. Strings are
 *  short + memorable so initials-style users get readable chips.
 *
 *  First batch is a fixed constant (not random) so SSR and the
 *  initial client render produce identical markup; randomisation
 *  only happens in a user-triggered click handler. */
const INITIAL_VARIANT_SEEDS = [
  "Atlas", "Bento", "Cobalt", "Drift",  "Ember", "Fjord", "Gleam", "Halo",
  "Indigo", "Juno", "Klein",  "Lumen",  "Mica",  "Nova",  "Onyx",  "Pearl",
];

const INITIAL_VARIANTS: AvatarVariant[] = INITIAL_VARIANT_SEEDS.map(
  (seed) => ({ seed, style: "shapes" }),
);

/** Variant circles stay a fixed 48px track. auto-fill + a concrete
 *  column size left-aligns the grid and never stretches tiles to
 *  fill the card. */
const VARIANT_GRID: CSSProperties = {
  display: "grid",
  gridTemplateColumns: "repeat(auto-fill, 48px)",
  gap: 8,
  justifyContent: "start",
  width: "100%",
};

export interface AvatarPickerProps {
  /** Current avatar config. ``undefined`` is treated as the default
   *  DiceBear ``shapes`` seeded by ``name``. */
  value: AvatarConfig | undefined;
  /** Called when the user picks a new type, style, seed, or uploaded
   *  file. Always emits a complete ``AvatarConfig`` (never partial). */
  onChange: (next: AvatarConfig) => void;
  /** Display name — used as the default seed when a style is chosen
   *  without a current seed. */
  name: string;
  /** Letter-mode initial + colour live on the profile, not on
   *  ``AvatarConfig``. The picker edits them here. */
  letterBg?: string;
  letterText?: string;
  onLetterBgChange?: (color: string) => void;
  onLetterTextChange?: (initial: string) => void;
  /** Palette for Letter colour chips. */
  colors?: readonly string[];
  /** The types on offer, in order. Defaults to Generated, Letter, Upload. */
  sources?: readonly AvatarSource[];
  /** What a character is derived from when no shape or colour was picked
   *  (an Agent's id). Defaults to ``name``. */
  seed?: string;
  /** Largest upload accepted. Defaults to ``UPLOAD_MAX_BYTES``. */
  uploadMaxBytes?: number;
}

export function AvatarPicker({
  value,
  onChange,
  name,
  letterBg,
  letterText,
  onLetterBgChange,
  onLetterTextChange,
  colors = [],
  sources = DEFAULT_SOURCES,
  seed,
  uploadMaxBytes = UPLOAD_MAX_BYTES,
}: AvatarPickerProps) {
  const { t, text } = useTranslation();
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [variants, setVariants] = useState<AvatarVariant[]>(
    INITIAL_VARIANTS,
  );
  const [spinning, setSpinning] = useState(false);
  const [lastStyle, setLastStyle] = useState<AvatarStyle>(
    value?.style ?? "shapes",
  );
  const [draftTab, setDraftTab] = useState<{ source: AvatarSource; key: string } | null>(null);
  const lastNonUploadRef = useRef<AvatarConfig | null>(
    value && value.kind !== "upload" ? value : null,
  );
  useEffect(() => {
    if (value && value.kind !== "upload") {
      lastNonUploadRef.current = value;
    }
  }, [value]);

  const seedKey = seed ?? "";
  const currentKey = avatarConfigKey(value, seedKey);
  const committedSource = value ? sourceOf(value) : sources[0];
  const source: AvatarSource =
    draftTab && draftTab.key === currentKey ? draftTab.source : committedSource;
  const style: AvatarStyle = value?.style ?? lastStyle;
  const derivedLook = botLookFor(seed ?? name);
  const botShape: BotShape = isBotShape(value?.shape) ? value.shape : derivedLook.shape;
  const botColor: BotColor = isBotColor(value?.color) ? value.color : derivedLook.color;
  const visibleVariants = variants.map((variant) => ({
    seed: variant.seed,
    style,
  }));
  const hasUploadedImage = value?.kind === "upload" && Boolean(value.file);

  function fallbackNonUploadConfig(): AvatarConfig {
    if (lastNonUploadRef.current) return lastNonUploadRef.current;
    const fallbackSource = sources.find((entry) => entry !== "upload") ?? "dicebear";
    if (fallbackSource === "bot") {
      return { kind: "bot", shape: botShape, color: botColor };
    }
    if (fallbackSource === "letter") {
      return { kind: "letter" };
    }
    return { kind: "dicebear", style, seed: value?.seed ?? name };
  }

  function regenerate() {
    setVariants(randomAvatarVariants(style, 16));
    setSpinning(false);
    requestAnimationFrame(() => {
      setSpinning(true);
      window.setTimeout(() => setSpinning(false), 600);
    });
  }

  function pickType(src: AvatarSource) {
    setUploadError(null);
    if (src === "upload") {
      // Never emit `{ kind: "upload", file: undefined }` — keep the existing
      // valid avatar active until an image file is actually chosen.
      if (value?.file) {
        setDraftTab(null);
        onChange({ kind: "upload", file: value.file });
      } else {
        setDraftTab({ source: "upload", key: currentKey });
      }
      return;
    }
    setDraftTab(null);
    if (src === "letter") {
      onChange({ kind: "letter" });
      return;
    }
    if (src === "bot") {
      onChange({ kind: "bot", shape: botShape, color: botColor });
      return;
    }
    onChange({
      kind: "dicebear",
      style,
      seed: value?.seed ?? name,
    });
  }

  function pickStyle(next: AvatarStyle) {
    setDraftTab(null);
    setLastStyle(next);
    onChange({
      kind: "dicebear",
      style: next,
      seed: value?.seed ?? name,
    });
  }

  function pickVariant(variant: AvatarVariant) {
    setDraftTab(null);
    onChange({
      kind: "dicebear",
      style,
      seed: variant.seed,
    });
  }

  function clearUpload() {
    setUploadError(null);
    const fallback = fallbackNonUploadConfig();
    setDraftTab({ source: "upload", key: avatarConfigKey(fallback, seedKey) });
    onChange(fallback);
  }

  async function onFilePicked(file: File) {
    setUploadError(null);
    const r = await fileToDataUrl(file, uploadMaxBytes);
    if (r.ok) {
      setDraftTab(null);
      onChange({ kind: "upload", file: r.dataUrl });
    } else if (r.code === "too_large" && r.fileSize != null && r.maxBytes != null) {
      setUploadError(
        text(
          `File is ${formatBytes(r.fileSize)}, max ${formatBytes(r.maxBytes)}.`,
          `文件大小为 ${formatBytes(r.fileSize)}，上限为 ${formatBytes(r.maxBytes)}。`,
        ),
      );
    } else {
      setUploadError(text("Failed to read file.", "读取文件失败。"));
    }
  }

  return (
    <div className="flex w-[440px] max-w-full min-w-0 flex-col items-start gap-4">
      <ToggleGroup
        type="single"
        variant="segmented"
        value={source}
        onValueChange={(next) => {
          if (next) pickType(next as AvatarSource);
        }}
        aria-label={text("Avatar type", "头像类型")}
      >
        {sources.map((entry) => (
          <ToggleGroupItem key={entry} value={entry}>
            {entry === "bot" ? text("Character", "角色")
              : entry === "dicebear" ? text("Generated", "生成")
              : entry === "letter" ? text("Letter", "字母")
              : text("Upload", "上传")}
          </ToggleGroupItem>
        ))}
      </ToggleGroup>

      {source === "bot" && (
        <div className="flex w-full min-w-0 flex-col items-start gap-4">
          <div className="flex w-full flex-col items-start gap-2">
            <FieldDescription>{text("Shape", "形状")}</FieldDescription>
            <div style={VARIANT_GRID}>
              {BOT_SHAPES.map((shape) => {
                const [shapeEn, shapeZh] = BOT_SHAPE_LABELS[shape];
                return (
                  <Toggle
                    key={shape}
                    variant="elevated"
                    pressed={shape === botShape}
                    onPressedChange={() => {
                      setDraftTab(null);
                      onChange({ kind: "bot", shape, color: botColor });
                    }}
                    aria-label={text(`Use the ${shapeEn} character`, `使用${shapeZh}角色`)}
                    className={`size-12 p-0 ${TILE_ACTIVE_RING}`}
                  >
                    <Avatar size={34} name={shape} decorative sample config={{ kind: "bot", shape, color: botColor }} />
                  </Toggle>
                );
              })}
            </div>
          </div>
          <div className="flex w-full flex-col items-start gap-2">
            <FieldDescription>{text("Colour", "颜色")}</FieldDescription>
            <ToggleGroup
              type="single"
              className="flex-wrap"
              value={botColor}
              onValueChange={(next) => {
                if (isBotColor(next)) {
                  setDraftTab(null);
                  onChange({ kind: "bot", shape: botShape, color: next });
                }
              }}
              aria-label={text("Character colour", "角色颜色")}
            >
              {BOT_COLOR_IDS.map((id) => {
                const [colorEn, colorZh] = BOT_COLOR_LABELS[id];
                return (
                  <ToggleGroupItem
                    key={id}
                    value={id}
                    aria-label={text(colorEn, colorZh)}
                    className={`size-(--ui-button-h-xs) min-w-0 ${SWATCH_ACTIVE_RING}`}
                    style={{ background: BOT_COLORS[id] }}
                  />
                );
              })}
            </ToggleGroup>
          </div>
        </div>
      )}

      {source === "dicebear" && (
        <div className="flex w-full min-w-0 flex-col items-start gap-4">
          <div className="flex w-full flex-col items-start gap-2">
            <FieldDescription>{text("Style", "风格")}</FieldDescription>
            <ToggleGroup
              type="single"
              variant="elevated"
              className="w-full flex-wrap"
              value={style}
              onValueChange={(next) => {
                if (next) pickStyle(next as AvatarStyle);
              }}
              aria-label={text("Avatar style", "头像风格")}
            >
              {AVATAR_STYLES.map((s) => (
                <ToggleGroupItem key={s.id} value={s.id}>
                  {text(s.label, s.labelZh)}
                </ToggleGroupItem>
              ))}
            </ToggleGroup>
          </div>

          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <FieldDescription>
              {text("Pick a variant of this style.", "选择这个风格的一个变体。")}
            </FieldDescription>
            <Button type="button" variant="elevated" onClick={regenerate}>
              <RefreshCw
                data-icon="inline-start"
                style={{ animation: spinning ? "avatarSpin 0.6s linear" : "none" }}
              />
              {text("Regenerate", "换一批")}
            </Button>
          </div>
          <div style={VARIANT_GRID}>
            {visibleVariants.map((variant) => {
              const selected =
                (value?.style ?? "shapes") === variant.style &&
                (value?.seed ?? name) === variant.seed;
              const styleEntry = AVATAR_STYLES.find((entry) => entry.id === variant.style);
              const styleLabelEn = styleEntry?.label ?? variant.style;
              const styleLabelZh = styleEntry?.labelZh ?? styleLabelEn;
              return (
                <Toggle
                  key={`${style}:${variant.seed}`}
                  variant="elevated"
                  pressed={selected}
                  onPressedChange={() => pickVariant(variant)}
                  aria-label={text(
                    `Use ${styleLabelEn} avatar variant (${variant.seed})`,
                    `使用${styleLabelZh}风格头像变体（${variant.seed}）`,
                  )}
                  className={`size-12 rounded-full p-0 ${TILE_ACTIVE_RING}`}
                >
                  <Avatar
                    size={40}
                    name={variant.seed}
                    config={{
                      kind: "dicebear",
                      style,
                      seed: variant.seed,
                    }}
                  />
                </Toggle>
              );
            })}
          </div>
        </div>
      )}

      {source === "letter" && (
        <FieldGroup className="w-full gap-4">
          <Field>
            <FieldLabel htmlFor="avatar-letter-initial">
              {t("general.avatar.initial")}
            </FieldLabel>
            <div className="flex items-center">
              <Input
                id="avatar-letter-initial"
                type="text"
                value={letterText ?? ""}
                maxLength={2}
                onChange={(e) => onLetterTextChange?.(e.target.value)}
                className="w-16 max-w-16 shrink-0 text-center"
              />
            </div>
            <FieldDescription>{t("general.avatar.initial.hint")}</FieldDescription>
          </Field>
          <Field>
            <FieldTitle>{t("general.avatar.color")}</FieldTitle>
            <ToggleGroup
              type="single"
              className="flex-wrap"
              value={letterBg ?? ""}
              onValueChange={(next) => {
                if (next) onLetterBgChange?.(next);
              }}
              aria-label={t("general.avatar.color")}
            >
              {colors.map((c, index) => (
                <ToggleGroupItem
                  key={c}
                  value={c}
                  aria-label={describeSwatchColor(c, text, index)}
                  className={`size-(--ui-button-h-xs) min-w-0 ${SWATCH_ACTIVE_RING}`}
                  style={{ background: c }}
                />
              ))}
            </ToggleGroup>
          </Field>
        </FieldGroup>
      )}

      {source === "upload" && (
        <div className="flex w-full flex-col items-start gap-3">
          <div className="flex items-center gap-3">
            {hasUploadedImage ? (
              <Avatar size={48} name={name} config={value} />
            ) : (
              <span
                data-upload-placeholder=""
                aria-hidden="true"
                className="inline-flex size-12 shrink-0 items-center justify-center rounded-full border border-dashed border-border-light bg-bg-secondary text-text-muted"
              >
                <ImagePlus size={20} />
              </span>
            )}
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="elevated"
                onClick={() => fileInputRef.current?.click()}
              >
                {hasUploadedImage
                  ? text("Replace image…", "更换图片…")
                  : text("Choose file…", "选择文件…")}
              </Button>
              {hasUploadedImage && (
                <Button
                  type="button"
                  variant="elevated"
                  onClick={clearUpload}
                >
                  {text("Clear", "清除")}
                </Button>
              )}
            </div>
          </div>
          <input
            ref={fileInputRef}
            type="file"
            accept={UPLOAD_ACCEPT}
            className="hidden"
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) void onFilePicked(f);
              e.target.value = "";
            }}
          />
          {!hasUploadedImage && (
            <FieldDescription>
              {text(
                "Your current avatar stays active until you choose an image.",
                "在选定图片前，当前头像保持不变。",
              )}
            </FieldDescription>
          )}
          <FieldDescription>
            {text(
              `PNG · JPG · SVG · GIF · WebP · APNG · max ${formatBytes(uploadMaxBytes)}. Animated GIF / WebP play in place.`,
              `支持 PNG · JPG · SVG · GIF · WebP · APNG，最大 ${formatBytes(uploadMaxBytes)}；GIF / WebP 动图可直接播放。`,
            )}
          </FieldDescription>
          {uploadError && <FieldError>{uploadError}</FieldError>}
        </div>
      )}
    </div>
  );
}
