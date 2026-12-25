"use strict";
// What the shell's two pages share: the theme, the language, and the Chinese
// of the texts that stand in the page itself (`data-zh`).
const query = new URLSearchParams(location.search);
const theme = query.get("theme");
if (theme === "dark" || theme === "light") document.documentElement.dataset.theme = theme;

const chinese = query.get("language") === "zh";
const text = (en, zh) => (chinese ? zh : en);
if (chinese) {
  document.documentElement.lang = "zh-CN";
  for (const node of document.querySelectorAll("[data-zh]")) node.textContent = node.dataset.zh;
}
