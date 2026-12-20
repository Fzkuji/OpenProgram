"use client";

/**
 * Launchpad icons — the approved illustrated set ("A"): each launcher entry
 * has its own drawing and colour on a macOS-style continuous-corner tile.
 * Applications without a drawing of their own get the generic window
 * drawing in their tone.
 */

import { useId, type ReactNode } from "react";

export const TONES = {
  blue: ["#5aa2ff", "#2f6bf0"], green: ["#4fd27f", "#1f9d55"], red: ["#ff7a6b", "#e0402f"],
  graphite: ["#8e909c", "#4b4d58"], orange: ["#ffab4a", "#f0711e"], indigo: ["#a5a8ff", "#5b54ea"],
  teal: ["#4fd6d0", "#139c9a"], violet: ["#c08bff", "#8b3fe6"], pink: ["#ff8fc0", "#e2407f"],
} as const;
export type Tone = keyof typeof TONES;
export type IconArt = "files" | "chat" | "browser" | "terminal" | "calculator" | "reader" | "analysis" | "pdf" | "research" | "office" | "recording" | "live-control" | "window" | "generic";

/** A superellipse |x|^5 + |y|^5 = 1: the continuous corner of macOS icons. */
const TILE = (() => {
  const points: string[] = [];
  for (let i = 0; i <= 120; i++) {
    const t = (i / 120) * 2 * Math.PI, c = Math.cos(t), s = Math.sin(t);
    const x = 50 + 48 * Math.sign(c) * Math.abs(c) ** 0.4, y = 50 + 48 * Math.sign(s) * Math.abs(s) ** 0.4;
    points.push(`${x.toFixed(2)} ${y.toFixed(2)}`);
  }
  return `M${points.join("L")}Z`;
})();

const TILE_COLORS: Record<Exclude<IconArt, "generic">, readonly [string, string]> = {
  files: ["#5aa7ff", "#2563eb"], chat: ["#5fe08a", "#16a34a"], browser: ["#4a4fb8", "#1c1e57"],
  terminal: ["#4b4f5c", "#1f2128"], calculator: ["#ffd29a", "#ff9f43"], reader: ["#ffb15e", "#ef6c1a"],
  analysis: ["#4fe0d2", "#0e9f96"], pdf: ["#ff8f86", "#d92d20"], research: ["#4c5bd4", "#1e2460"],
  office: ["#5aa2ff", "#2f6bf0"], recording: ["#5b6275", "#22252e"], "live-control": ["#38d9c0", "#0f766e"], window: ["#8f97ff", "#4a4fd6"],
};

/** A four-point sparkle centred on the origin. */
const SPARKLE = "M0 -6 L1.6 -1.6 L6 0 L1.6 1.6 L0 6 L-1.6 1.6 L-6 0 L-1.6 -1.6Z";

const line = { strokeLinecap: "round" as const };

/* The Browser globe and its ring come from the Kora icon theme's web-browser
   icon (https://github.com/bikass/kora, GPL-3.0), drawn on this set's tile. */
const KORA_LAND = "m24.015 1.267c-2.874 0-5.61.547-8.139 1.507-.184.169-.423.298-.612.282-.026-.003-.051-.018-.079-.028-1.246.52-2.428 1.157-3.549 1.88.145.236.189.498-.111.626-.05.02-.684.085-.906.08-3.188 2.311-5.745 5.418-7.379 9.046.026-.004.049-.015.076-.017.248-.004.605.067.844.118.22.045.397.192.587.206.54.041.67-.378 1.111-.613.455.064.757-.077 1.168-.031.28.031.483.329.701.346.184.018.346-.172.523-.145.173.028.471.403.499.613.036.262-.193.498-.118.786.275.279.775.336 1.169.497.256-.21.034-.601 0-.905-.005-.135.018-.254 0-.378-.023-.21-.114-.402-.115-.581-.005-.83.671-1.218 1.228-1.545.242-.143.432-.393.641-.498.296-.148.517-.182.762-.319.442-.248.822-.447 1.168-.728.16-.376.015-.881.03-1.252.16-.098.297.042.467.029.267-.055.289-.432.441-.582.088-.086.329-.147.438-.233.266-.208.353-.523.586-.613.083-.034.275-.023.407-.059.173-.046.419-.25.701-.346.183-.064.604-.077.674-.146.087-.088-.001-.335.03-.466.142-.658 1.135-.798 1.722-1.019.412-.155.834-.441 1.287-.353-.089.312-.51.202-.439.581.099.527.806-.15.993-.228.356-.15.968-.242 1.435-.411.411-.15 1.146-.378.759-.846-.322-.018-.478.378-.759.497-.194.032-.156-.162-.322-.177-.157-.018-.246.145-.408.117-.16-.027-.386-.279-.411-.467-.064-.486.412-.687.614-1.05-.134-.44-.744-.089-1.113-.261.036-.262.307-.443.614-.493.252-.042.816-.02.966.112.087.075.006.257.147.38.149.134.332.12.525.089.069-.332-.433-.249-.378-.469.395-.257 1.037-.046 1.52-.117.278-.041.57-.237.817-.375.234-.133.539-.364.788-.146.066.238-.217.316-.35.435-.447.396-.908.851-1.255 1.312.213.207.601.102.961.146.142.018.319.059.468.087.174.032.36.022.496.058.246.059.311.321.554.321.4 0 .405-.432.178-.701.072-.275.184-.418.088-.611-.181-.359-.841-.017-.875-.466-.021-.29.244-.277.349-.495-.048-.561.462-.602.408-1.105-.023-.211-.202-.214-.35-.411-.075-.096-.112-.283-.198-.366-.682-.059-1.371-.098-2.07-.098l-.004-.001zm-11.76 4.586h.003c.137.018.301.165.465.178.156.005.285-.086.381-.059.244.063.347.432.117.612-.191.023-.266-.084-.41-.058-.396.067-.549.843-.845.817-.28-.022-.431-.703-.147-.905.018-.177-.13-.205-.12-.38.085-.107.324-.223.557-.204zm-1.315.092c.081.003.142.021.174.057-.039.311-.283.29-.523.435-.416.25-.656.631-.788 1.165-.039.155-.448.568-.646.526-.463-.097.129-.949.234-1.078.118-.144.274-.27.412-.435.133-.161.22-.378.349-.467.141-.097.544-.213.788-.204zm3.458 1.047c.149.003.282.027.343.087-.095.385-.926.284-1.23.144.017-.145.247-.185.438-.204.135-.004.301-.032.449-.027zm-1.891.711c.098-.003.199.018.302.046-.268.224-.559.351-1.021.497-.222.069-.606.156-.643-.091-.046-.303.324-.233.527-.26.255-.035.536-.183.835-.193zm29.021 1.727c-.035.083-.059.164-.056.244.018.141.173.276.207.466.018.101-.047.319 0 .411.141.272.509.077.773.091-.3-.411-.598-.823-.924-1.212zm1.493 2.004c-.042.201-.178.463-.289.631-.255.386-.601.404-.966.61-.304.172-.436.46-.614.759-.194.324-.314.519-.234.988-.261.517-.656.833-1.197 1.079-.16.072-.379.099-.525.204-.117.084-.184.309-.35.495-.205.227-.42.323-.527.497-.084.135-.112.402-.205.582-.125.245-.39.364-.554.612-.075.115-.125.348-.207.498-.185.335-.501.577-.468.872.035.285.359.335.381.584.005.14-.093.226-.087.379.004.224.156.381.173.553.044.433-.147.606-.229.901-.039.142-.022.301-.059.411-.073.217-.375.412-.381.668-.003.182.187.329.203.584.004.176-.088.364-.056.526.062.317.63.686.877.932.331.33.764.585.906.933.12.295.119.679.35.901.17.164.453.267.672.437.203.159.425.297.643.466.355.278.893.831 1.46.789.296-.021.599-.263.935-.322.345-.062.793-.094 1.141-.058.267.027.542.186.819.173.293-.018.629-.234.962-.379.267-.116.596-.245.957-.34.165-1.109.253-2.244.253-3.401 0-4.654-1.395-8.968-3.783-12.564zm-37.692 7.638c-.485.027-.803.049-1.079.174-.632.287-.51 1.139-1.142 1.34-.218.069-.518.073-.759.117-.207.038-.46.151-.674.146-.059 0-.143-.045-.218-.068-.056.4-.102.804-.139 1.21.601.114.912.909 1.443 1.172.145.073.335.077.523.118.15.034.266.097.411.146.309.105.688.092.935.202.373.165.646.863.966 1.05.018.189-.037.442.03.582.151.205.365.159.614.293.298.16.389.575.672.701.098.044.342.038.496.085.388.117.514.564.846.467.218-.064.201-.288.236-.496.144-.154.301-.401.525-.406.363-.018.396.374.528.726.075.199.269.372.32.582.091.362.046 1.446-.032 1.662-.091.266-.452.379-.674.673-.105.138-.154.34-.234.437-.143.174-.356.219-.463.38-.06.09-.119.284-.178.406-.175.371-.41.634-.262 1.079.061.183.348.306.349.522.001.253-.541.48-.583.759-.032.207.168.576.234.845.048.204.433.331.554.467.205.229.369.555.556.843.371.568.661 1.26 1.022 1.809.19.288.458.547.585.846.064.15.056.331.115.466.209.47 1.131.961 1.607 1.194.223.108.47.147.674.26.31.172.923.635 1.08.906.139.243.226.836.293 1.223.091.511.001.904.03 1.458.018.3.114.601.118.902.001.105-.056.183-.06.29 0 .017.006.038.006.055 2.87 1.296 6.051 2.034 9.416 2.034.609 0 1.21-.032 1.805-.079.027-.045.05-.091.084-.133.137-.18.259-.337.349-.495.087-.533-.213-.904-.087-1.37.139-.523.865-.843 1.373-1.079.175-.081.354-.212.496-.262.352-.122.791-.055 1.113-.173.547-.2.605-.785.875-1.283.128-.235.295-.471.32-.639.022-.151-.055-.293-.032-.471.027-.176.185-.328.234-.522.064-.252.092-.622.092-.903 0-.231-.108-.433-.117-.641-.038-.756.274-.841.554-1.252.141-.205.193-.438.292-.584.47-.701 1.287-1.039 1.228-2.098-.018-.35-.24-1.142-.498-1.254-.148-.064-.487-.005-.701-.087-.691-.257-1.096-1.111-1.812-1.166-.152-.018-.293.063-.465.06-.283-.018-.71-.198-1.024-.233-.199-.021-.466.058-.585 0-.183-.089-.201-.424-.35-.524-.117-.082-.346-.108-.525-.178-.288-.109-.516-.239-.848-.262-.102-.004-.23.049-.349.032-.184-.032-.329-.248-.499-.351-.212-.129-.408-.191-.496-.375.192-.627-.338-.802-.467-1.165-.062-.17-.034-.375-.088-.526-.077-.217-.291-.343-.527-.524-.423-.325-.798-.629-1.402-.704-.266-.034-.53.08-.851.06-.34-.021-.767-.319-1.021-.609-.247-.283-.368-.537-.583-.672-.204-.131-.475-.128-.614-.26-.062-.058-.051-.156-.118-.293-.103-.212-.275-.33-.147-.584-.233-.119-.239.222-.494.178-.227-.322-.419-.474-.935-.38-.236.044-.368.341-.643.349-.225.018-.403-.251-.701-.293-.225-.032-.481.06-.641.031-.249-.05-.326-.257-.554-.406-.167-.11-.492-.296-.585-.293-.294.018-.503.622-.908.408-.197-.249.32-.38.087-.613-.177-.176-.326.081-.467.178-.162.111-.315.222-.494.289-.402.149-.653.071-.966.233-.291.149-.303.401-.468.699-.134.244-.441.6-.643.615-.245.018-.479-.342-.701-.438-.669-.289-.993.257-1.549.265-.515.018-1.252-.831-1.226-1.315.005-.295.17-.742.205-1.107.032-.291.23-.465.233-.731.005-.354-.47-.626-.701-.668-.546-.1-1.303.219-1.929-.031-.119-.198.14-.334.207-.527.038-.108.015-.255.055-.375.069-.185.265-.329.352-.526.064-.15.082-.366.146-.553.078-.212.217-.348.234-.497.02-.196-.053-.423-.207-.552zm7.812 6.169c.198.018.223.427.02.46-.218.034-.33-.342-.117-.44.036-.018.07-.018.098-.016v-.004z";
const KORA_RING = "m36.29 2.892c1.3-.59 2.878-1.009 4.365-.996 1.691.051 3.4.72 4.247 2.205 2.123 3.728-.544 8.055-2.395 11.215-6.451 11.012-16.465 20.291-27.603 25.814-4.314 2.139-10.13 4.201-12.425.175-1.24-2.176-.846-4.556.063-6.79l1.983 2.883c-.009.049-.053.429-.128 1.035-.42 3.384 6.874 2.13 12.713-1.434 11.144-6.804 22.124-16.232 25.615-28.416.848-2.956-.627-4.163-2.359-4.143-.443.014-.882.05-1.32.108l-2.756-1.656z";

/** `id` prefixes the gradients an art defines for itself (useId keeps them unique per icon). */
function art(kind: IconArt, main: string, id: string): ReactNode {
  switch (kind) {
    case "files": return <>
      <path d="M20 34a6 6 0 0 1 6-6h15l6 6h27a6 6 0 0 1 6 6v30a6 6 0 0 1-6 6H26a6 6 0 0 1-6-6z" fill="#5b9cff" />
      <rect x="28" y="30" width="44" height="22" rx="3" fill="#fff" opacity=".92" />
      <rect x="32" y="27" width="40" height="22" rx="3" fill="#fff" opacity=".7" />
      <path d="M20 44a6 6 0 0 1 6-6h48a6 6 0 0 1 6 6v26a6 6 0 0 1-6 6H26a6 6 0 0 1-6-6z" fill="#dbeaff" />
      <rect x="38" y="52" width="24" height="4" rx="2" fill="#2563eb" opacity=".55" />
    </>;
    case "chat": return <>
      <path d="M38 26h28a14 14 0 0 1 14 14v6a14 14 0 0 1-14 14h-2l1 8-9-8H38a14 14 0 0 1-14-14v-6a14 14 0 0 1 14-14z" fill="#bbf7d0" opacity=".55" transform="translate(6 -4)" />
      <path d="M34 34h26a14 14 0 0 1 14 14v6a14 14 0 0 1-14 14H44l-11 9 2-9h-1a14 14 0 0 1-14-14v-6a14 14 0 0 1 14-14z" fill="#fff" />
      {[36, 47, 58].map(cx => <circle key={cx} cx={cx} cy="51" r="3.6" fill="#16a34a" />)}
    </>;
    case "browser": return <g transform="translate(14 14) scale(1.5)" fillRule="evenodd">
      <defs>
        <linearGradient id={`${id}ka`} x2="1" gradientTransform="matrix(0 -45.5281 45.5281 0 80.2727 46.764)" gradientUnits="userSpaceOnUse"><stop offset="0" stopColor="#006783" /><stop offset="1" stopColor="#20ccff" /></linearGradient>
        <linearGradient id={`${id}kb`} x2="1" gradientTransform="matrix(0 -46.3518 46.3518 0 82.7265 47.0162)" gradientUnits="userSpaceOnUse"><stop offset="0" stopColor="#003251" /><stop offset="1" stopColor="#3dc0f9" /></linearGradient>
      </defs>
      <circle cx="24" cy="24" r="22.764" fill={`url(#${id}ka)`} />
      <path d={KORA_LAND} fill={`url(#${id}kb)`} fillRule="nonzero" />
      <path d={KORA_RING} fill="#fff" fillRule="nonzero" />
    </g>;
    case "terminal": return <>
      <rect x="18" y="24" width="64" height="52" rx="8" fill="#0d0e12" />
      <rect x="18" y="24" width="64" height="11" rx="8" fill="#fff" opacity=".1" />
      <circle cx="26" cy="29.5" r="2.2" fill="#ff6159" /><circle cx="33" cy="29.5" r="2.2" fill="#ffbd2e" /><circle cx="40" cy="29.5" r="2.2" fill="#28c941" />
      <path d="M28 46l9 7-9 7" fill="none" stroke="#4ade80" strokeWidth="4.5" strokeLinejoin="round" {...line} />
      <rect x="42" y="58" width="16" height="4.5" rx="2.2" fill="#4ade80" />
    </>;
    case "calculator": return <>
      <rect x="25" y="18" width="50" height="64" rx="9" fill="#2a2b33" />
      <rect x="31" y="24" width="38" height="13" rx="3" fill="#fff7ed" opacity=".9" />
      <text x="65" y="34.5" textAnchor="end" fontFamily="SF Mono, Menlo, monospace" fontSize="10" fontWeight="700" fill="#7c2d12">42</text>
      {[0, 1, 2].flatMap(row => [0, 1, 2].map(col => (
        <circle key={`${row}${col}`} cx={36 + col * 10} cy={47 + row * 11} r="3.8" fill={col === 2 ? "#f97316" : "#fff"} opacity={col === 2 ? 1 : 0.85} />
      )))}
      <rect x="32" y="73" width="36" height="4" rx="2" fill="#fff" opacity=".35" />
    </>;
    case "reader": return <>
      <path d="M50 32c-8-6-20-8-30-6v42c10-2 22 0 30 6z" fill="#fff" />
      <path d="M50 32c8-6 20-8 30-6v42c-10-2-22 0-30 6z" fill="#fff1e3" />
      <path d="M50 32v42" stroke="#9a3412" strokeOpacity=".35" strokeWidth="1.5" />
      {[0, 1, 2, 3].map(i => <g key={i} stroke="#c2410c" strokeOpacity=".45" strokeWidth="2.4" {...line}>
        <path d={`M26 ${38 + i * 7}h16`} /><path d={`M58 ${38 + i * 7}h${i === 3 ? 10 : 16}`} />
      </g>)}
      <path d="M66 24v18l4-3 4 3V24z" fill="#dc2626" />
    </>;
    case "analysis": return <>
      <path d="M28 18h28l16 16v44a5 5 0 0 1-5 5H28a5 5 0 0 1-5-5V23a5 5 0 0 1 5-5z" fill="#fff" />
      <path d="M56 18v12a4 4 0 0 0 4 4h12z" fill="#ccfbf1" />
      <rect x="30" y="42" width="8" height="18" rx="2" fill="#0d9488" opacity=".45" />
      <rect x="41" y="36" width="8" height="24" rx="2" fill="#0d9488" opacity=".7" />
      <circle cx="62" cy="62" r="12" fill="#ccfbf1" fillOpacity=".55" stroke="#4f46e5" strokeWidth="5" />
      <path d="M71 71l9 9" stroke="#4f46e5" strokeWidth="6" {...line} />
    </>;
    case "pdf": return <>
      <path d="M30 16h30l16 16v50a5 5 0 0 1-5 5H30a5 5 0 0 1-5-5V21a5 5 0 0 1 5-5z" fill="#fff" />
      <path d="M60 16v12a4 4 0 0 0 4 4h12z" fill="#fecaca" />
      {[[37, 30], [51, 34], [58, 22]].map(([y, w]) => <rect key={y} x="33" y={y} width={w} height="3.4" rx="1.7" fill="#6b7280" opacity={y === 58 ? 0.4 : 0.55} />)}
      <rect x="32" y="42.5" width="30" height="6.5" rx="2" fill="#fde047" opacity=".95" />
      <rect x="33" y="44" width="28" height="3.4" rx="1.7" fill="#6b7280" opacity=".55" />
      <rect x="19" y="64" width="34" height="15" rx="4" fill="#dc2626" />
      <text x="36" y="75" textAnchor="middle" fontFamily="-apple-system, SF Pro Display, Helvetica, sans-serif" fontSize="10" fontWeight="800" fill="#fff" letterSpacing=".5">PDF</text>
    </>;
    case "research": return <>
      {[[22, 28, 1.6], [31, 15, 1.1], [86, 50, 1.4], [17, 62, 1.2], [58, 13, 1], [87, 68, 1.1], [40, 24, 0.9], [80, 82, 1]].map(([cx, cy, r]) => (
        <circle key={`${cx}${cy}`} cx={cx} cy={cy} r={r} fill="#fff" opacity=".8" />
      ))}
      <g transform="rotate(-38 50 50)">
        <rect x="26" y="44" width="46" height="13" rx="4" fill="#fff" />
        <rect x="66" y="42" width="11" height="17" rx="3" fill="#fde68a" />
        <rect x="20" y="46" width="8" height="9" rx="2" fill="#c7d2fe" />
        <rect x="40" y="44" width="4" height="13" fill="#c7d2fe" opacity=".8" />
      </g>
      <path d="M50 60l-13 24M50 60l13 24M50 60v24" stroke="#fff" strokeWidth="4" opacity=".9" {...line} />
      <path transform="translate(78 24) scale(1.15)" d={SPARKLE} fill="#fde68a" />
    </>;
    case "office": return <>
      <g transform="rotate(-12 50 62)">
        <rect x="17" y="27" width="34" height="44" rx="4" fill="#dcfce7" />
        <g fill="#16a34a" opacity=".8">
          {[33, 41, 49, 57].map(y => <rect key={y} x="21" y={y} width="26" height="2" />)}
          <rect x="31" y="31" width="2" height="34" />
        </g>
      </g>
      <g transform="rotate(12 50 62)">
        <rect x="49" y="27" width="34" height="44" rx="4" fill="#ffedd5" />
        <rect x="54" y="33" width="24" height="16" rx="2" fill="#f97316" opacity=".85" />
        <rect x="54" y="54" width="18" height="3" rx="1.5" fill="#9a3412" opacity=".5" />
        <rect x="54" y="60" width="12" height="3" rx="1.5" fill="#9a3412" opacity=".35" />
      </g>
      <rect x="31" y="21" width="38" height="52" rx="4" fill="#fff" />
      <rect x="37" y="30" width="26" height="3.4" rx="1.7" fill="#2f6bf0" />
      {[[38, 22], [46, 26], [54, 26], [62, 16]].map(([y, w]) => <rect key={y} x="37" y={y} width={w} height="3.4" rx="1.7" fill="#2f6bf0" opacity=".5" />)}
    </>;
    case "recording": return <>
      <rect x="15" y="25" width="70" height="47" rx="7" fill="#fff" />
      <path d="M22 25h56a7 7 0 0 1 7 7v3H15v-3a7 7 0 0 1 7-7z" fill="#e5e7eb" />
      <circle cx="22" cy="30" r="1.8" fill="#9ca3af" /><circle cx="28" cy="30" r="1.8" fill="#9ca3af" /><circle cx="34" cy="30" r="1.8" fill="#9ca3af" />
      <rect x="23" y="40" width="26" height="3.4" rx="1.7" fill="#6b7280" opacity=".45" />
      <rect x="23" y="46" width="18" height="3.4" rx="1.7" fill="#6b7280" opacity=".3" />
      <rect x="46" y="51" width="26" height="8" rx="3" fill="#fee2e2" />
      <path d="M43 72h14l2 7H41z" fill="#fff" opacity=".75" />
      <rect x="34" y="78" width="32" height="4" rx="2" fill="#fff" opacity=".75" />
      <circle cx="58" cy="55" r="8" fill="none" stroke="#ef4444" strokeOpacity=".35" strokeWidth="2.2" />
      <path transform="translate(58 55)" d="M0 0v15.5l4.3-4 3 6.6 3-1.4-3-6.4 6-.5z" fill="#1f2128" stroke="#fff" strokeWidth="1.3" strokeLinejoin="round" />
      <circle cx="79" cy="27" r="12.5" fill="#000" opacity=".18" />
      <circle cx="79" cy="27" r="11" fill="#fff" />
      <circle cx="79" cy="27" r="7.5" fill="#ef4444" />
    </>;
    case "live-control": return <>
      <rect x="15" y="23" width="70" height="48" rx="8" fill="#0f172a" />
      <path d="M23 23h54a8 8 0 0 1 8 8v3H15v-3a8 8 0 0 1 8-8z" fill="#fff" opacity=".14" />
      <circle cx="22" cy="28.5" r="1.8" fill="#ff6159" /><circle cx="28" cy="28.5" r="1.8" fill="#ffbd2e" /><circle cx="34" cy="28.5" r="1.8" fill="#28c941" />
      <rect x="23" y="39" width="28" height="16" rx="4" fill="#2dd4bf" fillOpacity=".18" stroke="#2dd4bf" strokeWidth="2" />
      {[0, 1, 2, 3, 4].map(i => {
        const h = [8, 16, 22, 14, 9][i];
        return <rect key={i} x={58 + i * 4.5} y={48 - h / 2} width="2.6" height={h} rx="1.3" fill="#5eead4" />;
      })}
      <path transform="translate(44 50)" d="M0 0v15l4.2-3.9 2.9 6.4 2.9-1.3-2.9-6.2 5.8-.5z" fill="#fff" stroke="#0f172a" strokeWidth="1.2" strokeLinejoin="round" />
      <rect x="26" y="75" width="48" height="7" rx="3.5" fill="#fff" opacity=".92" />
      <circle cx="32" cy="78.5" r="2.1" fill="#14b8a6" />
      <rect x="37" y="77" width="31" height="3" rx="1.5" fill="#0f766e" opacity=".6" />
    </>;
    case "window": return <>
      <rect x="15" y="22" width="70" height="56" rx="8" fill="#fff" opacity=".35" />
      <path d="M23 22h54a8 8 0 0 1 8 8v4H15v-4a8 8 0 0 1 8-8z" fill="#fff" opacity=".5" />
      <rect x="27" y="40" width="46" height="31" rx="5" fill="#fff" />
      <path d="M32 40h36a5 5 0 0 1 5 5v2H27v-2a5 5 0 0 1 5-5z" fill="#e0e3ff" />
      <circle cx="32" cy="43.5" r="1.6" fill="#ff6159" /><circle cx="37" cy="43.5" r="1.6" fill="#ffbd2e" /><circle cx="42" cy="43.5" r="1.6" fill="#28c941" />
      <rect x="33" y="53" width="22" height="3.4" rx="1.7" fill="#4a4fd6" opacity=".55" />
      <rect x="33" y="60" width="14" height="3.4" rx="1.7" fill="#4a4fd6" opacity=".35" />
    </>;
    case "generic": return <>
      <rect x="24" y="24" width="52" height="52" rx="12" fill="#fff" opacity=".9" />
      <rect x="24" y="24" width="52" height="12" rx="6" fill={main} opacity=".3" />
      <circle cx="38" cy="54" r="7" fill={main} />
      <rect x="50" y="48" width="18" height="4" rx="2" fill={main} opacity=".6" />
      <rect x="50" y="56" width="12" height="4" rx="2" fill={main} opacity=".35" />
    </>;
  }
}

export function LaunchpadIcon({ art: kind, tone = "indigo", size }: { art: IconArt; tone?: Tone; size: number }) {
  const id = useId();
  const [top, bottom] = kind === "generic" ? TONES[tone] : TILE_COLORS[kind];
  return (
    <svg viewBox="0 0 100 100" width={size} height={size} style={{ width: size, height: size }} className="block shrink-0" aria-hidden="true">
      <defs>
        <linearGradient id={`${id}t`} x1="0" y1="0" x2="0" y2="1"><stop offset="0" stopColor={top} /><stop offset="1" stopColor={bottom} /></linearGradient>
        <linearGradient id={`${id}h`} x1="0" y1="0" x2="0" y2="1"><stop offset="0" stopColor="#fff" stopOpacity=".35" /><stop offset=".5" stopColor="#fff" stopOpacity="0" /></linearGradient>
      </defs>
      <path d={TILE} fill={`url(#${id}t)`} />
      {art(kind, bottom, id)}
      <path d={TILE} fill={`url(#${id}h)`} opacity=".55" />
    </svg>
  );
}
