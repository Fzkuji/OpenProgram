import type { Metadata, Viewport } from "next";
import "./globals.css";
import "@xterm/xterm/css/xterm.css";
import "katex/dist/katex.min.css";
import { Providers } from "./providers";
import { THEME_BOOTSTRAP_SCRIPT } from "@/lib/prefs/appearance/theme-bootstrap";
import { RANDOM_UUID_SCRIPT } from "@/lib/framework/random-uuid";
import { googleSansCodeLatin, googleSansLatin, interLatin, monoLatin } from "./fonts";

// Fonts are bundled, never fetched from Google: Inter's Latin face comes
// through next/font/local (app/fonts.ts, preloaded) and the remaining
// faces through @fontsource (globals.css). Font selection is a runtime
// CSS-variable override (--font-sans).

export const metadata: Metadata = {
  title: "OpenProgram",
  description: "Agentic programming runtime", // one language: written when the page is built
  // Register both SVG and ICO. The ICO covers browser fallbacks and
  // framework error pages that request /favicon.ico directly.
  icons: {
    icon: [
      { url: "/icon.svg", type: "image/svg+xml" },
      { url: "/favicon.ico", sizes: "any" },
    ],
    shortcut: "/favicon.ico",
    apple: [{ url: "/icons/apple-touch-icon.png", sizes: "180x180" }],
  },
  // Added to an iPhone's Home Screen, OpenProgram opens full screen under
  // its own name.
  appleWebApp: { capable: true, title: "OpenProgram", statusBarStyle: "default" },
};

// The page reaches under the notch and home indicator; the layout keeps its
// controls inside env(safe-area-inset-*).
export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover", interactiveWidget: "resizes-content",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  // Static export: no request-time cookies. The synchronous <head>
  // script below reads the font cookie and sets --font-sans before
  // first paint, so the chosen font still shows without a flash.
  return (
    <html lang="en" className={`${googleSansLatin.variable} ${googleSansCodeLatin.variable} ${interLatin.variable} ${monoLatin.variable}`} suppressHydrationWarning>
      <head>
        {/*
          Apply persisted theme + language before React hydrates so the
          page paints in the correct mode/locale. Font is already set
          server-side via the inline style above; this script only
          re-syncs it from the cookie (source of truth) as defence in
          depth and to pick up a change made in another tab.
        */}
        <script dangerouslySetInnerHTML={{ __html: RANDOM_UUID_SCRIPT }} />
        <script
          dangerouslySetInnerHTML={{
            __html: `(function () {
              try {
                // "/" only forwards to /chat (app/page.tsx; the worker
                // redirects it before any page loads). Where "/" is served
                // anyway, go there before any bundle loads; the hash (a
                // sign-in #token=…) goes along, and replace() keeps it out
                // of history. The theme still applies below: Next's own
                // redirect can cancel this one.
                if (location.pathname === '/') {
                  location.replace('/chat' + location.search + location.hash);
                }
                ${THEME_BOOTSTRAP_SCRIPT}

                // Font is already inlined by SSR from the cookie. Re-read
                // the cookie (source of truth) and re-apply only if it
                // differs — covers a font changed in another tab since
                // this document was served. Cookie first, localStorage
                // as a legacy fallback.
                var FONTS = {
                  "google-sans": "var(--font-google-sans-latin, 'Google Sans Flex Variable'), 'Google Sans Flex Variable', 'Google Sans Flex', 'Google Sans', 'PingFang SC', 'Hiragino Sans', 'Apple SD Gothic Neo', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Microsoft YaHei', 'Hiragino Sans GB', sans-serif",
                  system: "-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Hiragino Sans', 'Apple SD Gothic Neo', var(--font-inter-latin, 'Inter Variable'), 'Inter Variable', 'Inter', system-ui, 'Segoe UI', 'Microsoft YaHei', 'Hiragino Sans GB', sans-serif",
                  inter:  "var(--font-inter-latin, 'Inter Variable'), 'Inter Variable', 'Inter', 'PingFang SC', 'Hiragino Sans', 'Apple SD Gothic Neo', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Microsoft YaHei', 'Hiragino Sans GB', sans-serif",
                  serif:  "'Source Serif Pro', 'Iowan Old Style', Georgia, 'Times New Roman', 'Songti SC', SimSun, 'Noto Serif CJK SC', serif",
                  mono:   "var(--font-mono-latin, 'JetBrains Mono Variable'), 'JetBrains Mono Variable', 'JetBrains Mono', 'PingFang SC', 'Hiragino Sans', 'Apple SD Gothic Neo', ui-monospace, Menlo, Monaco, Consolas, 'Microsoft YaHei', monospace"
                };
                var cm = document.cookie.match(/(?:^|;\\s*)agentic_font=([^;]+)/);
                var cookieFont = cm && cm[1];
                var storedFont = localStorage.getItem('agentic_font');
                var f = cookieFont || storedFont || 'system';
                if (localStorage.getItem('agentic_font_schema') !== '6') {
                  if (!cookieFont || cookieFont === 'google-sans' || cookieFont === 'inter') {
                    f = 'system';
                    document.cookie = 'agentic_font=system; path=/; max-age=31536000; samesite=lax';
                    if (storedFont === 'google-sans' || storedFont === 'inter') {
                      localStorage.setItem('agentic_font', 'system');
                    }
                  }
                  localStorage.setItem('agentic_font_schema', '6');
                }
                if (FONTS[f]) {
                  document.documentElement.style.setProperty('--font-sans', FONTS[f]);
                  document.documentElement.setAttribute('data-font', f);
                }
                // Migrate/heal: if the cookie is missing (legacy user with
                // only localStorage, or first load after this change), write
                // it now so the NEXT SSR paint is already correct. This runs
                // on every page — useFontPref only mounts on Settings, so it
                // can't be relied on to seed the cookie.
                if (!cookieFont && FONTS[f]) {
                  document.cookie = 'agentic_font=' + f + '; path=/; max-age=31536000; samesite=lax';
                }
                var tnm = document.cookie.match(/(?:^|;\\s*)agentic_tabular_nums=([^;]+)/);
                var cookieTn = tnm && tnm[1];
                var tn = cookieTn || localStorage.getItem('agentic_tabular_nums') || 'off';
                if (!cookieTn && tn !== 'off') {
                  document.cookie = 'agentic_tabular_nums=' + tn + '; path=/; max-age=31536000; samesite=lax';
                }
                if (tn === 'on') {
                  document.documentElement.setAttribute('data-tabular-nums', 'on');
                }
                var cwm = document.cookie.match(/(?:^|;\\s*)agentic_chat_width=([^;]+)/);
                var cookieCw = cwm && cwm[1];
                var cw = cookieCw || localStorage.getItem('agentic_chat_width') || 'narrow';
                if (!cookieCw && cw !== 'narrow') {
                  document.cookie = 'agentic_chat_width=' + cw + '; path=/; max-age=31536000; samesite=lax';
                }
                if (cw === 'full') {
                  document.documentElement.setAttribute('data-chat-width', 'full');
                }

                // 没存过就看浏览器语言（zh* → zh，其余 en）。和
                // lib/i18n/index.ts 的 readStored() 逻辑必须一致。
                var lang = localStorage.getItem('agentic_locale')
                  || (/^zh/i.test(navigator.language || '') ? 'zh' : 'en');
                document.documentElement.setAttribute('lang', lang === 'zh' ? 'zh-CN' : 'en');
                // The Worker answers in the language this cookie names (keepCookie in lib/i18n).
                document.cookie = 'agentic_locale=' + (lang === 'zh' ? 'zh' : 'en') + '; path=/; max-age=31536000; samesite=lax';
                // 导出的 HTML 是英文：中文界面在水合前先隐藏，由
                // lib/i18n 的 useTranslation 在首帧前切好语言后揭开，
                // 否则每次加载都会先闪一下英文再跳成中文。
                if (lang !== 'en') document.documentElement.setAttribute('data-locale-pending', '');

                // 左侧栏收起状态也要赶在首帧之前打上：SSR HTML 是展开
                // 的，等 React 水合再改就会先画一帧展开、再播收起动画。
                // CSS 里 html[data-sidebar-closed] #sidebar 强制收起宽度；
                // 水合完成后由 Sidebar 组件移除该属性接管。
                var sidebarOpen = localStorage.getItem('sidebarOpen');
                if (sidebarOpen === '0' || (window.matchMedia
                    && window.matchMedia('(max-width: 900px)').matches)) {
                  document.documentElement.setAttribute('data-sidebar-closed', '');
                }

                // Tag desktop window classes synchronously before first paint
                // so Electron titlebar / frame CSS applies from frame 0.
                var desktop = window.openprogramDesktop;
                if (desktop) {
                  document.documentElement.classList.add('is-desktop');
                  if (desktop.platform === 'win32') {
                    document.documentElement.classList.add('desktop-windows');
                  }
                }
              } catch (e) {}
            })();`,
          }}
        />
      </head>
      <body>
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
