import type { AvatarStyle } from "./types";

/** Lightweight UI registry. Keep it separate from the DiceBear runtime
 * imports so selection logic and tests do not load every renderer. */
export const AVATAR_STYLES = [
  { id: "shapes", label: "Shapes", labelZh: "几何图形", hint: "Abstract geometric (default)", hintZh: "抽象几何（默认）" },
  { id: "avataaars", label: "Avataaars", labelZh: "手绘人物", hint: "Sketch-style portrait characters", hintZh: "手绘风格人物头像" },
  { id: "adventurer", label: "Adventurer", labelZh: "冒险家", hint: "Illustrated adventurer faces", hintZh: "插画冒险家角色" },
  { id: "micah", label: "Micah", labelZh: "扁平插画", hint: "Flat illustrated portraits", hintZh: "扁平插画人像" },
  { id: "openPeeps", label: "Open Peeps", labelZh: "线稿人物", hint: "Hand-drawn people", hintZh: "手绘线稿人物" },
  { id: "personas", label: "Personas", labelZh: "矢量人物", hint: "Clean vector personas", hintZh: "简洁矢量人像" },
  { id: "bigSmile", label: "Big Smile", labelZh: "笑脸卡通", hint: "Cheerful cartoon faces", hintZh: "明快卡通笑脸" },
  { id: "funEmoji", label: "Fun Emoji", labelZh: "趣味表情", hint: "Simple emoji-like faces", hintZh: "简约趣味表情" },
  { id: "bottts", label: "Bottts", labelZh: "机器人", hint: "Robot avatars", hintZh: "机器人头像" },
  { id: "thumbs", label: "Thumbs", labelZh: "拇指角色", hint: "Rounded thumb characters", hintZh: "圆润拇指形象" },
  { id: "pixelArt", label: "Pixel Art", labelZh: "像素风", hint: "8-bit retro characters", hintZh: "8 位复古像素角色" },
  { id: "identicon", label: "Identicon", labelZh: "对称纹章", hint: "GitHub-style geometric hash", hintZh: "对称几何哈希图案" },
  { id: "rings", label: "Rings", labelZh: "同心圆环", hint: "Concentric colour rings", hintZh: "同心彩色圆环" },
  { id: "initials", label: "Initials", labelZh: "首字母", hint: "Letter on coloured chip", hintZh: "纯色字母头像" },
] as const satisfies readonly {
  id: AvatarStyle;
  label: string;
  labelZh: string;
  hint: string;
  hintZh: string;
}[];
