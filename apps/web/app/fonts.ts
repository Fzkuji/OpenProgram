import localFont from "next/font/local";

// Primary Latin faces load through next/font/local: the build adds
// <link rel="preload"> so fonts travel with HTML and `display: block`
// avoids a system-font flash on cold start. Other scripts fall through to
// system CJK / OS faces cleanly; Inter & JetBrains Mono remain bundled
// for users who choose them in Settings.
export const googleSansLatin = localFont({
  src: "../../../node_modules/@fontsource-variable/google-sans-flex/files/google-sans-flex-latin-opsz-normal.woff2",
  weight: "100 900",
  style: "normal",
  display: "block",
  variable: "--font-google-sans-latin",
  adjustFontFallback: false,
});

export const geistMonoLatin = localFont({
  src: "../../../node_modules/@fontsource-variable/geist-mono/files/geist-mono-latin-wght-normal.woff2",
  weight: "100 900",
  style: "normal",
  display: "block",
  variable: "--font-geist-mono-latin",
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
  variable: "--font-mono-latin",
  adjustFontFallback: false,
});
