import localFont from "next/font/local";

// Primary bundled faces (Google Sans Code + Inter fallback) load with
// <link rel="preload"> via next/font/local and `display: block` so the
// default system stack falls back without reflow on non-macOS systems and
// fenced code blocks paint immediately. Optional faces (Google Sans Flex
// and JetBrains Mono) set `preload: false` and load on demand when picked
// in Settings.
export const googleSansLatin = localFont({
  src: "../../../node_modules/@fontsource-variable/google-sans-flex/files/google-sans-flex-latin-standard-normal.woff2",
  weight: "100 900",
  style: "normal",
  display: "block",
  preload: false,
  variable: "--font-google-sans-latin",
  adjustFontFallback: false,
  declarations: [{ prop: "font-stretch", value: "25% 151%" }],
});

export const googleSansCodeLatin = localFont({
  src: "../../../node_modules/@fontsource-variable/google-sans-code/files/google-sans-code-latin-wght-normal.woff2",
  weight: "300 800",
  style: "normal",
  display: "block",
  variable: "--font-google-sans-code-latin",
  adjustFontFallback: false,
});

export const interLatin = localFont({
  src: "../../../node_modules/@fontsource-variable/inter/files/inter-latin-wght-normal.woff2",
  weight: "100 900",
  style: "normal",
  display: "block",
  variable: "--font-inter-latin",
  adjustFontFallback: false,
});

export const monoLatin = localFont({
  src: "../../../node_modules/@fontsource-variable/jetbrains-mono/files/jetbrains-mono-latin-wght-normal.woff2",
  weight: "100 800",
  style: "normal",
  display: "block",
  preload: false,
  variable: "--font-mono-latin",
  adjustFontFallback: false,
});
