// OpenProgram Docs — runtime: SPA navigation, theme, i18n, search, toc, drawer.
//
// Navigation model: every page is a fully rendered static document, but clicks
// on internal links are intercepted — the target page is fetched (often already
// prefetched on hover), and only the parts that differ (article, toc, sidebar
// tree, tabbar active state) are swapped in. history.pushState keeps the URL
// honest, so deep links, reloads and back/forward all still work without JS.
(function () {
  "use strict";
  const ROOT = document.documentElement;
  const BASE = ROOT.dataset.base || "/docs/"; // absolute mount prefix

  // Theme initialization and listeners live in the synchronous head script theme.js.

  // ── i18n (UI chrome; body language is per-document) ───────────────────
  const I18N = {
    zh: {
      search: "搜索文档", search_ph: "搜索标题或正文…", on_this_page: "本页内容",
      prev: "上一篇", next: "下一篇", updated: "最后更新", nav_filter: "过滤目录…",
      copy: "复制", copied: "已复制 ✓", copy_fail: "复制失败", search_empty: "无匹配结果",
      table_scroll: "文档表格", reading: "阅读进度", code: "代码", skip: "跳到正文",
    },
    en: {
      search: "Search docs", search_ph: "Search titles or text…", on_this_page: "On this page",
      prev: "Previous", next: "Next", updated: "Last updated", nav_filter: "Filter docs…",
      copy: "Copy", copied: "Copied ✓", copy_fail: "Copy failed", search_empty: "No results",
      table_scroll: "Documentation table", reading: "Reading progress", code: "Code", skip: "Skip to content",
    },
  };
  let curLang = "en";
  try { curLang = localStorage.getItem("op-docs-lang") || "en"; } catch (e) {}
  const pageLang0 = ROOT.getAttribute("data-page-lang");
  if (pageLang0 === "en" || pageLang0 === "zh") curLang = pageLang0;
  function t(key) { return (I18N[curLang] || I18N.en)[key]; }

  function applyLang(lang) {
    const d = I18N[lang] || I18N.en;
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const v = d[el.getAttribute("data-i18n")];
      if (v != null) el.textContent = v;
    });
    document.querySelectorAll("[data-i18n-ph]").forEach((el) => {
      const v = d[el.getAttribute("data-i18n-ph")];
      if (v != null) el.setAttribute("placeholder", v);
    });
    ROOT.setAttribute("lang", lang === "zh" ? "zh" : "en");
    const label = document.querySelector("#lang-toggle .lang-label");
    if (label) label.textContent = lang === "zh" ? "中文" : "EN";
    document.querySelectorAll(".lang-opt").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-lang") === lang);
      b.disabled = b.getAttribute("data-lang") !== ROOT.getAttribute("data-page-lang") &&
        !ROOT.getAttribute("data-alt-lang-url");
      b.title = b.disabled ? (lang === "zh" ? "暂无此语言版本" : "Translation unavailable") : "";
    });
    // Bilingual-labelled elements (sidebar links, group headers, tabs,
    // breadcrumbs, callout heads) switch text; links switch href too.
    document.querySelectorAll("[data-title-zh]").forEach((el) => {
      if (el.dataset.titleEn == null) el.dataset.titleEn = el.textContent; // capture once
      el.textContent = lang === "zh" ? el.getAttribute("data-title-zh") : el.dataset.titleEn;
    });
    document.querySelectorAll("[data-zh],[data-href-zh]").forEach((el) => {
      // The markup's own href is the English page; keep it before the first switch.
      if (el.dataset.hrefEn == null) el.dataset.hrefEn = el.getAttribute("href") || "";
      const hrefEn = el.dataset.hrefEn;
      // data-zh: the Chinese page is the English one with .zh before .html.
      const hrefZh = el.getAttribute("data-href-zh") || hrefEn.replace(/\.html(?=$|[?#])/, ".zh.html");
      if (lang === "zh" && hrefZh) el.setAttribute("href", hrefZh);
      else if (lang !== "zh" && hrefEn) el.setAttribute("href", hrefEn);
    });
    document.querySelectorAll("article .copy-btn:not(.copied)").forEach((b) => { b.textContent = d.copy; });
    window.dispatchEvent(new CustomEvent("documentLangChange", { detail: { lang } }));
  }

  const langBtn = document.getElementById("lang-toggle");
  const langWrap = langBtn && langBtn.closest(".lang-wrap");
  function closeLangMenu() {
    if (langWrap) langWrap.classList.remove("open");
    if (langBtn) langBtn.setAttribute("aria-expanded", "false");
  }
  if (langBtn && langWrap) {
    langBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const open = langWrap.classList.toggle("open");
      langBtn.setAttribute("aria-expanded", String(open));
    });
    langWrap.querySelectorAll(".lang-opt").forEach((opt) => {
      opt.addEventListener("click", () => {
        closeLangMenu();
        const lang = opt.getAttribute("data-lang");
        if (opt.disabled) return;
        if (lang === curLang) return;
        curLang = lang;
        try { localStorage.setItem("op-docs-lang", curLang); } catch (e) {}
        applyLang(curLang);
        const altUrl = ROOT.getAttribute("data-alt-lang-url");
        const pl = ROOT.getAttribute("data-page-lang");
        if (altUrl && pl && pl !== curLang) navigate(altUrl); // stay in-app
      });
    });
    document.addEventListener("click", (e) => {
      if (!langWrap.contains(e.target)) closeLangMenu();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeLangMenu();
    });
  }

  // ── sidebar drawer / collapse ──────────────────────────────────────────
  const scrim = document.querySelector(".scrim");
  const hamburger = document.querySelector(".hamburger");
  function sidebarEl() { return document.querySelector("nav.sidebar"); }
  function closeDrawer() {
    const nav = sidebarEl();
    nav && nav.classList.remove("open");
    scrim && scrim.classList.remove("show");
  }
  try {
    if (localStorage.getItem("op-docs-nav-collapsed") === "1")
      ROOT.setAttribute("data-nav-collapsed", "1");
  } catch (e) {}
  if (hamburger) hamburger.addEventListener("click", () => {
    const nav = sidebarEl();
    if (window.innerWidth > 860) {
      const next = ROOT.getAttribute("data-nav-collapsed") === "1" ? "0" : "1";
      ROOT.setAttribute("data-nav-collapsed", next);
      try { localStorage.setItem("op-docs-nav-collapsed", next); } catch (e) {}
    } else if (nav) {
      nav.classList.toggle("open"); scrim && scrim.classList.toggle("show");
    }
  });
  if (scrim) scrim.addEventListener("click", closeDrawer);

  // ── content fullscreen ─────────────────────────────────────────────────
  // The button lives outside <article>, so it survives SPA swaps and needs no
  // rebinding. Toggling data-fs on <html> is all the CSS overlay needs.
  function setFullscreen(on) {
    const main = document.querySelector("main.content");
    const art = main && main.querySelector("article");
    // The switch changes both the scroller (window ⇄ main.content) and the column
    // width, so a pixel offset means nothing on the other side. Remember which
    // block sat at the top of the column and put it back there.
    const scrolled = (on ? window.scrollY : main ? main.scrollTop : 0) > 24;
    const colTop = on ? 100 : 0; // where the column starts *right now*
    const kids = scrolled && art ? Array.from(art.children) : [];
    const anchor = kids.find((k) => k.getBoundingClientRect().bottom > colTop + 4);
    if (on) ROOT.setAttribute("data-fs", "1");
    else ROOT.removeAttribute("data-fs");
    if (anchor) {
      const scroller = on ? main : document.scrollingElement;
      const top = scroller.scrollTop + anchor.getBoundingClientRect().top - (on ? 16 : 112);
      // "instant": the page's own scroll-behavior is smooth, and animating a jump
      // that follows a layout switch just gets cancelled halfway.
      scroller.scrollTo({ top: top, behavior: "instant" });
    }
  }
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest(".fs-toggle");
    if (b) setFullscreen(ROOT.getAttribute("data-fs") !== "1");
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") setFullscreen(false);
  });
  // A click inside an embedded viz moves focus into the iframe, so its ESC never
  // reaches us — the raw page forwards it (see build.py).
  window.addEventListener("message", (e) => {
    if (e.data === "op-docs-esc") setFullscreen(false);
  });

  // ── per-page wiring (re-run after every SPA swap) ──────────────────────
  let disposeReader = () => {};

  let disposeRails = () => {};
  let updateRails = () => {};

  function initNavigationRails() {
    disposeRails();
    const groups = Array.from(document.querySelectorAll(".nav-sec, aside.toc .toc-list"));
    let frame = 0;
    const cleanups = [];
    const paints = [];
    const schedule = () => { if (!frame) frame = requestAnimationFrame(() => { frame = 0; paints.forEach((paint) => paint()); }); };
    const resize = new ResizeObserver(schedule);
    groups.forEach((group) => {
      let hovered = null;
      const isToc = group.classList.contains("toc-list");
      const links = Array.from(group.querySelectorAll(isToc ? ":scope > li > a, :scope > li > details > summary > a" : "a"));
      const paint = () => {
        const visible = links.filter((link) => link.getClientRects().length && getComputedStyle(link).display !== "none"
          && !(isToc && link.closest(".toc-list").closest("details:not([open])")));
        const owns = (link, target) => isToc ? link.closest("li").contains(target) : link === target;
        const active = visible.find((link) => link.classList.contains("active") || (isToc && link.closest("li").querySelector("a.active")));
        const focused = visible.find((link) => owns(link, document.activeElement) && document.activeElement.matches(":focus-visible"));
        const preview = focused || visible.find((link) => owns(link, hovered));
        if (isToc) links.forEach((link) => link.classList.toggle("in-path", link === active));
        const bounds = group.getBoundingClientRect();
        const top = visible.length ? visible[0].getBoundingClientRect().top - bounds.top : 0;
        const center = (link) => { const rect = link.getBoundingClientRect(); return rect.top - bounds.top + rect.height / 2; };
        const activeEnd = active ? center(active) : top;
        group.style.setProperty("--rail-top", top + "px");
        group.style.setProperty("--rail-height", Math.max(0, activeEnd - top) + "px");
        group.style.setProperty("--rail-visible", active && !(isToc && active.parentElement.tagName === "SUMMARY") ? "1" : "0");
        if (isToc) group.style.setProperty("--guide-height", visible.length ? Math.max(0, center(visible[visible.length - 1]) - top) + "px" : "0px");
        const previewEnd = preview ? center(preview) : top;
        const previewTop = active && previewEnd > activeEnd ? activeEnd : top;
        group.style.setProperty("--preview-top", previewTop + "px");
        group.style.setProperty("--preview-height", Math.max(0, previewEnd - previewTop) + "px");
        group.style.setProperty("--preview-visible", preview && preview !== active && !(isToc && preview.parentElement.tagName === "SUMMARY") ? "0.7" : "0");
      };
      const over = (event) => { hovered = event.target.closest("a"); schedule(); };
      const leave = () => { hovered = null; schedule(); };
      group.addEventListener("pointerover", over);
      group.addEventListener("pointerleave", leave);
      group.addEventListener("focusin", schedule);
      group.addEventListener("focusout", schedule);
      if (isToc) group.addEventListener("toggle", schedule, true);
      resize.observe(group);
      links.forEach((link) => resize.observe(link));
      paints.push(paint);
      cleanups.push(() => {
        group.removeEventListener("pointerover", over);
        group.removeEventListener("pointerleave", leave);
        group.removeEventListener("focusin", schedule);
        group.removeEventListener("focusout", schedule);
        if (isToc) group.removeEventListener("toggle", schedule, true);
      });
    });
    updateRails = schedule;
    paints.forEach((paint) => paint());
    disposeRails = () => {
      cancelAnimationFrame(frame); resize.disconnect(); cleanups.forEach((cleanup) => cleanup());
    };
  }

  function initSidebar() {
    const active = document.querySelector("nav.sidebar a.navlink.active");
    const filter = document.querySelector(".nav-filter");
    const designNavigation = Boolean(document.querySelector("nav.sidebar .nav-disclosure"));
    if (filter?.value && (designNavigation || filter.dataset.designNavigation === "true")) {
      filter.value = "";
      filter.dispatchEvent(new Event("input"));
    }
    if (filter) filter.dataset.designNavigation = String(designNavigation);
    document.querySelectorAll("nav.sidebar a.navlink, nav.tabbar a").forEach((link) => {
      if (link.classList.contains("active")) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
    if (active) {
      let group = active.closest("details.nav-disclosure");
      while (group) {
        group.open = true;
        group = group.parentElement.closest("details.nav-disclosure");
      }
      const nav = sidebarEl();
      nav.scrollTop += active.getBoundingClientRect().top - nav.getBoundingClientRect().top - nav.clientHeight / 2;
    }

    const navFilter = document.querySelector(".nav-filter");
    if (navFilter && !navFilter.dataset.bound) {
      navFilter.dataset.bound = "1";
      navFilter.addEventListener("input", () => {
        const q = navFilter.value.trim().toLowerCase();
        document.querySelectorAll("nav.sidebar a.navlink").forEach((a) => {
          const labels = [a.textContent];
          let group = a.closest("details.nav-disclosure");
          while (group) {
            labels.push(group.querySelector(":scope > summary .nav-sec-title")?.textContent || "");
            group = group.parentElement.closest("details.nav-disclosure");
          }
          a.style.display = !q || labels.some((label) => label.toLowerCase().includes(q)) ? "" : "none";
        });
        // a section is visible iff it still has a visible link
        document.querySelectorAll("nav.sidebar .nav-sec, nav.sidebar .nav-branch").forEach((sec) => {
          const hasMatch = !q || sec.querySelector('a.navlink:not([style*="display: none"])');
          sec.style.display = hasMatch ? "" : "none";
          if (sec.matches("details.nav-disclosure")) {
            if (q) {
              if (!sec.hasAttribute("data-filter-open")) sec.dataset.filterOpen = String(sec.open);
              sec.open = Boolean(hasMatch);
            } else if (sec.hasAttribute("data-filter-open")) {
              sec.open = sec.dataset.filterOpen === "true";
              delete sec.dataset.filterOpen;
            }
          }
        });
        updateRails();
      });
    }
  }

  function initArticle() {
    const scrollableParent = (el) => {
      if (!el) return false;
      if (el.matches(".doc-scroll, .table-wrap")) return true;
      return ["auto", "scroll"].includes(getComputedStyle(el).overflowX);
    };
    const makeKeyboardReachable = (el, label, region) => {
      if (!el.hasAttribute("tabindex")) el.setAttribute("tabindex", "0");
      if (region) {
        if (!el.hasAttribute("role")) el.setAttribute("role", "region");
        if (!el.hasAttribute("aria-label")) el.setAttribute("aria-label", label);
      }
    };

    // Markdown tables are emitted without a wrapper. Keep authored scroll
    // containers intact, and wrap each remaining table exactly once so a
    // narrow article can scroll the table without scrolling the whole page.
    // HTML document tables reflow on narrow columns instead of scrolling.
    document.querySelectorAll("article:not(.doc) table").forEach((table) => {
      const columns = Array.from(table.rows[0]?.cells || []).reduce((sum, cell) => sum + cell.colSpan, 0);
      if (columns > 2) table.style.minWidth = Math.max(parseFloat(getComputedStyle(table).minWidth) || 0, columns * 128) + "px";
      let scroller = table.parentElement;
      if (!scrollableParent(scroller)) {
        scroller = document.createElement("div");
        scroller.className = "doc-scroll";
        table.replaceWith(scroller);
        scroller.appendChild(table);
      }
      makeKeyboardReachable(scroller, t("table_scroll"), true);
    });

    // Code blocks and embedded visualizations already own their horizontal
    // overflow; make that overflow reachable with the keyboard as well.
    document.querySelectorAll("article pre, article .viz-frame").forEach((el) => {
      makeKeyboardReachable(el, "", false);
    });

    // Keep controls outside the code's horizontal scroll area.
    document.querySelectorAll("article pre").forEach((pre) => {
      if (pre.closest(".code-frame") || pre.querySelector(".copy-btn")) return;
      const code = pre.querySelector("code") || pre;
      const frame = document.createElement("div");
      frame.className = pre.closest("article.doc") ? "code-frame code-plain" : "code-frame";
      const header = document.createElement("div");
      header.className = "code-header";
      const label = document.createElement("span");
      const language = Array.from(code.classList).find((name) => name.startsWith("language-"));
      label.textContent = language ? language.slice(9) : t("code");
      if (!language) label.dataset.i18n = "code";
      const btn = document.createElement("button");
      btn.className = "copy-btn";
      btn.type = "button";
      btn.textContent = t("copy");
      btn.setAttribute("aria-live", "polite");
      btn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(code.textContent);
          btn.textContent = t("copied");
          btn.classList.add("copied");
          setTimeout(() => { btn.textContent = t("copy"); btn.classList.remove("copied"); }, 1500);
        } catch (_) { btn.textContent = t("copy_fail"); }
      });
      pre.replaceWith(frame);
      header.append(label, btn);
      frame.append(header, pre);
    });
    initReader();
  }

  // One reading state for desktop TOC and compact section navigation.
  // Interaction references: rareui.com Hook Sidebar / Scroll Progress.
  // Independently implemented for this static renderer; no component source.
  function initReader() {
    disposeReader();
    const article = document.querySelector("main.content article");
    const main = document.querySelector("main.content");
    const tocLinks = Array.from(document.querySelectorAll("aside.toc a[href^='#']"));
    const sections = tocLinks.map((link) => {
      let target;
      try { target = document.getElementById(decodeURIComponent(link.hash.slice(1))); } catch (_) {}
      return { link, target };
    }).filter((item) => item.target);
    if (!article || !sections.length || article.querySelector(".viz-frame")) return;
    const reader = document.createElement("details");
    reader.className = "reader-progress";
    const summary = document.createElement("summary");
    summary.setAttribute("aria-label", t("reading"));
    const ring = document.createElement("span");
    ring.className = "reader-ring";
    ring.setAttribute("aria-hidden", "true");
    const label = document.createElement("span");
    label.className = "reader-label";
    const percent = document.createElement("span");
    percent.className = "reader-percent";
    summary.append(ring, label, percent);
    const menu = document.createElement("nav");
    menu.className = "reader-sections";
    menu.setAttribute("aria-label", t("on_this_page"));
    const menuLinks = sections.map(({ link }) => {
      const a = link.cloneNode(true);
      a.removeAttribute("class");
      a.addEventListener("click", () => { reader.open = false; });
      menu.appendChild(a);
      return a;
    });
    reader.append(summary, menu);
    document.body.appendChild(reader);
    let frame = 0;
    let active = -1;
    const update = () => {
      frame = 0;
      const fullscreen = ROOT.getAttribute("data-fs") === "1";
      const scroller = fullscreen ? main : document.scrollingElement;
      const offset = fullscreen ? 24 : 120;
      const bottom = fullscreen ? main.clientHeight : window.innerHeight;
      const rect = article.getBoundingClientRect();
      const distance = Math.max(0, article.scrollHeight - (bottom - offset));
      const progress = distance ? Math.min(1, Math.max(0, (offset - rect.top) / distance)) : 1;
      const value = Math.round(progress * 100);
      ring.style.setProperty("--read-progress", value + "%");
      percent.textContent = value + "%";
      let next = 0;
      sections.forEach(({ target }, index) => {
        if (target.getBoundingClientRect().top <= offset + 1) next = index;
      });
      if (scroller.scrollHeight > scroller.clientHeight && scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 2) next = sections.length - 1;
      if (active === next) return;
      active = next;
      sections.forEach(({ link }, index) => {
        const selected = index === active;
        [link, menuLinks[index]].forEach((a) => {
          a.classList.toggle("active", selected);
          if (selected) a.setAttribute("aria-current", "location");
          else a.removeAttribute("aria-current");
        });
      });
      label.textContent = sections[active].link.textContent;
      updateRails();
      let link = sections[active].link;
      while (!link.getClientRects().length || link.closest(".toc-list").closest("details:not([open])")) {
        const parent = link.closest(".toc-list").parentElement.closest("details.toc-disclosure");
        if (!parent) break;
        link = parent.querySelector(":scope > summary > a");
      }
      const toc = link.closest("aside.toc");
      if (toc && toc.clientHeight && !toc.matches(":hover") && !toc.contains(document.activeElement)) {
        const bounds = toc.getBoundingClientRect();
        const item = link.getBoundingClientRect();
        if (item.top < bounds.top || item.bottom > bounds.bottom) toc.scrollTop += item.top - bounds.top - toc.clientHeight / 2;
      }
    };
    const schedule = () => { if (!frame) frame = requestAnimationFrame(update); };
    const dismiss = (e) => {
      if (e.type === "keydown" && e.key !== "Escape") return;
      if (e.type === "click" && reader.contains(e.target)) return;
      if (reader.open && e.type === "keydown" && reader.contains(document.activeElement)) summary.focus();
      reader.open = false;
    };
    window.addEventListener("scroll", schedule, { passive: true });
    main.addEventListener("scroll", schedule, { passive: true });
    window.addEventListener("resize", schedule);
    document.addEventListener("click", dismiss, true);
    document.addEventListener("keydown", dismiss);
    const resize = new ResizeObserver(schedule);
    resize.observe(article);
    const mode = new MutationObserver(schedule);
    mode.observe(ROOT, { attributes: true, attributeFilter: ["data-fs"] });
    update();
    disposeReader = () => {
      cancelAnimationFrame(frame);
      resize.disconnect(); mode.disconnect();
      window.removeEventListener("scroll", schedule);
      main.removeEventListener("scroll", schedule);
      window.removeEventListener("resize", schedule);
      document.removeEventListener("click", dismiss, true);
      document.removeEventListener("keydown", dismiss);
      reader.remove();
    };
  }

  // Dates come from the Git history, which differs between checkouts of the same
  // text, so the build keeps them in one file instead of in every page.
  function showUpdated() {
    const line = document.querySelector("article .page-updated");
    if (!line) return;
    fetchData("page-dates.json").then((dates) => {
      const date = dates[line.dataset.page];
      if (!date) return;
      line.querySelector("time").textContent = date;
      line.hidden = false;
    }).catch(() => {}); // a page without its date is still complete
  }

  function initPage() {
    initSidebar();
    initArticle();
    applyLang(curLang);
    initNavigationRails();
    showUpdated();
  }

  // ── SPA navigation ─────────────────────────────────────────────────────
  const pageCache = new Map(); // url -> {doc, t}
  const CACHE_MAX = 80;
  const CACHE_TTL = 5 * 60 * 1000; // long-lived tabs pick up redeploys

  function cachePut(url, doc) {
    if (pageCache.size >= CACHE_MAX) {
      const first = pageCache.keys().next().value;
      pageCache.delete(first);
    }
    pageCache.set(url, { doc: doc, t: Date.now() });
  }

  function cacheGet(url) {
    const e = pageCache.get(url);
    if (!e) return null;
    if (Date.now() - e.t > CACHE_TTL) { pageCache.delete(url); return null; }
    return e.doc;
  }

  function normalize(href) {
    const u = new URL(href, location.href);
    return u.pathname + u.search + u.hash;
  }

  function isInternalPage(href) {
    let u;
    try { u = new URL(href, location.href); } catch (e) { return false; }
    if (u.origin !== location.origin) return false;
    if (!u.pathname.startsWith(BASE)) return false;
    const p = u.pathname;
    if (p.endsWith(".raw.html")) return false; // standalone full pages
    if (p.endsWith("/latest.html")) return false; // download redirector, never SPA-swapped
    return p.endsWith(".html") || p.endsWith("/");
  }

  function fetchPage(pathname) {
    const cached = cacheGet(pathname);
    if (cached) return Promise.resolve(cached);
    // The App redirects a page it does not carry to the public site. That needs
    // a real load; a followed redirect would swap the page into this one.
    return fetch(pathname, { redirect: "manual" }).then((r) => {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.text();
    }).then((html) => {
      const doc = new DOMParser().parseFromString(html, "text/html");
      cachePut(pathname, doc);
      return doc;
    });
  }

  // Data files every page uses. Kept as long as a fetched page is, so an open
  // tab follows a rebuild that changed only page text.
  const dataCache = new Map(); // file name -> {data, t}

  function fetchData(name) {
    const kept = dataCache.get(name);
    if (kept && Date.now() - kept.t <= CACHE_TTL) return kept.data;
    const data = fetch(BASE + name).then((r) => {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    });
    dataCache.set(name, { data: data, t: Date.now() });
    data.catch(() => dataCache.delete(name)); // ask again next time
    return data;
  }

  function swapFrom(doc, pathname) {
    // <html> metadata
    const newRoot = doc.documentElement;
    const newLang = newRoot.getAttribute("data-page-lang");
    if (newLang === "en" || newLang === "zh") curLang = newLang;
    ["data-page-lang", "data-alt-lang-url"].forEach((attr) => {
      const v = newRoot.getAttribute(attr);
      if (v == null) ROOT.removeAttribute(attr); else ROOT.setAttribute(attr, v);
    });
    document.title = doc.title;

    // tabbar (active state)
    const curTabbar = document.querySelector("nav.tabbar");
    const newTabbar = doc.querySelector("nav.tabbar");
    if (curTabbar && newTabbar) curTabbar.innerHTML = newTabbar.innerHTML;

    // sidebar tree — swap only when it actually differs (tab change or
    // home/no-side page), so same-tab clicks keep scroll position; always
    // refresh the active link.
    const curLayout = document.querySelector(".layout");
    const newLayout = doc.querySelector(".layout");
    const curNav = document.querySelector("nav.sidebar .nav-tree");
    const newNav = doc.querySelector("nav.sidebar .nav-tree");
    if (curLayout && newLayout) curLayout.className = newLayout.className;
    const curSidebar = sidebarEl();
    const newSidebar = doc.querySelector("nav.sidebar");
    if (curSidebar && !newSidebar) {
      curSidebar.remove();
    } else if (!curSidebar && newSidebar && curLayout) {
      const clone = newSidebar.cloneNode(true);
      // cloned nodes carry data-bound flags but not the listeners — reset so
      // initSidebar rebinds them
      clone.querySelectorAll("[data-bound]").forEach((el) => el.removeAttribute("data-bound"));
      curLayout.insertAdjacentElement("afterbegin", clone);
    } else if (curNav && newNav) {
      const activeHref = (h) => {
        const a = document.querySelector('nav.sidebar a.navlink[href="' + h + '"]');
        return a != null;
      };
      const targetPath = pathname.split("#")[0];
      if (activeHref(targetPath)) {
        // same section list: just move the .active marker
        document.querySelectorAll("nav.sidebar a.navlink.active").forEach((a) => a.classList.remove("active"));
        const a = document.querySelector('nav.sidebar a.navlink[href="' + targetPath + '"]');
        if (a) {
          a.classList.add("active");
          a.scrollIntoView({ block: "nearest" });
        }
      } else {
        curNav.innerHTML = newNav.innerHTML;
      }
    }

    // main article + toc
    const curArticle = document.querySelector("main.content article");
    const newArticle = doc.querySelector("main.content article");
    if (curArticle && newArticle) {
      curArticle.className = newArticle.className;
      curArticle.innerHTML = newArticle.innerHTML;
    }
    const curToc = document.querySelector("aside.toc");
    const newToc = doc.querySelector("aside.toc");
    if (curToc) curToc.innerHTML = newToc ? newToc.innerHTML : "";
  }

  function afterSwap(pathname) {
    initPage();
    closeDrawer();
    const hash = pathname.includes("#") ? pathname.split("#")[1] : "";
    if (hash) {
      const el = document.getElementById(decodeURIComponent(hash));
      if (el) { el.scrollIntoView(); return; }
    }
    window.scrollTo({ top: 0, behavior: "instant" });
    const main = document.querySelector("main.content");
    if (main) main.scrollTop = 0;
  }

  let navSeq = 0;
  let renderedPage = location.pathname + location.search;
  function navigate(href, push) {
    if (push === undefined) push = true;
    const pathname = normalize(href);
    const clean = pathname.split("#")[0];
    const seq = ++navSeq;
    fetchPage(clean).then((doc) => {
      if (seq !== navSeq) return; // a newer navigation superseded this one
      // Redirect-only and standalone documents need a real document load.
      // DOMParser does not execute their navigation scripts.
      if (!doc.querySelector("main.content article")) {
        if (pathname === location.pathname + location.search + location.hash) location.reload();
        else location.href = pathname;
        return;
      }
      // The styles, scripts or sidebar were rebuilt underneath this tab → full
      // load to pick them up instead of mixing two builds.
      const nb = doc.documentElement.getAttribute("data-build");
      const cb = ROOT.getAttribute("data-build");
      if (nb && cb && nb !== cb) { location.href = pathname; return; }
      const doSwap = () => {
        if (seq !== navSeq) return;
        swapFrom(doc, pathname); renderedPage = clean; afterSwap(pathname);
      };
      if (push) history.pushState({ spa: true }, "", pathname);
      if (document.startViewTransition) document.startViewTransition(doSwap);
      else doSwap();
    }).catch(() => {
      if (seq === navSeq) location.href = pathname; // graceful full-load fallback
    });
  }
  window.opDocsNavigate = navigate;

  document.addEventListener("click", (e) => {
    if (e.defaultPrevented || e.button !== 0) return;
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.target.closest ? e.target.closest("a[href]") : null;
    if (!a || a.target === "_blank" || a.hasAttribute("download")) return;
    const href = a.getAttribute("href");
    if (!href || href.startsWith("#")) return; // in-page anchors scroll natively
    if (!isInternalPage(a.href)) return;
    e.preventDefault();
    const path = normalize(a.href);
    if (path.split("#")[0] === location.pathname + location.search && path.includes("#")) {
      // same page, different anchor
      const el = document.getElementById(decodeURIComponent(path.split("#")[1]));
      if (el) { history.pushState({ spa: true }, "", path); el.scrollIntoView(); }
      return;
    }
    navigate(a.href);
  });

  window.addEventListener("popstate", () => {
    // Native fragment navigation must retain the current disclosure state.
    if (location.pathname + location.search === renderedPage) {
      ++navSeq; // Cancel any pending navigation back to a different document.
      return;
    }
    navigate(location.pathname + location.search + location.hash, false);
  });

  // hover / touch prefetch: by the time the click lands, the page is cached
  let prefetchTimer = null;
  function maybePrefetch(e) {
    const a = e.target.closest ? e.target.closest("a[href]") : null;
    if (!a || !isInternalPage(a.href)) return;
    const clean = normalize(a.href).split("#")[0];
    if (cacheGet(clean) || clean === location.pathname) return;
    clearTimeout(prefetchTimer);
    prefetchTimer = setTimeout(() => { fetchPage(clean).catch(() => {}); }, 65);
  }
  document.addEventListener("mouseover", maybePrefetch);
  document.addEventListener("touchstart", maybePrefetch, { passive: true });

  // ── search ─────────────────────────────────────────────────────────────
  const overlay = document.querySelector(".search-overlay");
  const input = overlay && overlay.querySelector("input");
  const resultsBox = overlay && overlay.querySelector(".search-results");
  let index = null, selIdx = -1, curResults = [];

  function openSearch() {
    if (!overlay) return;
    overlay.classList.add("open");
    input.value = ""; resultsBox.innerHTML = ""; selIdx = -1; curResults = [];
    input.focus();
    fetchData("search-index.json").then((d) => { index = d; }).catch(() => {});
  }
  function closeSearch() { overlay && overlay.classList.remove("open"); }
  function goResult(href) { closeSearch(); navigate(href); }

  document.querySelectorAll(".search-trigger").forEach((b) => b.addEventListener("click", openSearch));
  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openSearch(); }
    if (e.key === "Escape") closeSearch();
  });
  if (overlay) overlay.addEventListener("click", (e) => { if (e.target === overlay) closeSearch(); });

  function escapeRe(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
  function highlight(text, q) {
    const re = new RegExp("(" + escapeRe(q) + ")", "ig");
    return text.replace(re, "<mark>$1</mark>");
  }

  function runSearch(q) {
    if (!index || !q.trim()) { resultsBox.innerHTML = ""; curResults = []; return; }
    const ql = q.toLowerCase();
    const scored = [];
    for (const doc of index) {
      if (doc.lang && doc.lang !== curLang && doc.has_translation) continue;
      const tl = doc.title.toLowerCase();
      const bl = doc.text.toLowerCase();
      let score = 0, pos = -1;
      if (tl.includes(ql)) score += 10;
      pos = bl.indexOf(ql);
      if (pos >= 0) score += 3;
      if (score > 0) scored.push({ doc, score, pos });
    }
    scored.sort((a, b) => b.score - a.score);
    curResults = scored.slice(0, 30);
    selIdx = curResults.length ? 0 : -1;
    if (!curResults.length) { resultsBox.innerHTML = '<div class="search-empty">' + t("search_empty") + "</div>"; return; }
    resultsBox.innerHTML = curResults.map((r, i) => {
      let snip = "";
      if (r.pos >= 0) {
        const start = Math.max(0, r.pos - 40);
        snip = (start > 0 ? "…" : "") + r.doc.text.slice(start, r.pos + 80) + "…";
        snip = highlight(snip.replace(/</g, "&lt;"), q);
      }
      return '<a href="' + BASE + r.doc.url + '" class="' + (i === 0 ? "sel" : "") + '" data-i="' + i + '">'
        + '<div class="r-title">' + highlight(r.doc.title.replace(/</g, "&lt;"), q) + "</div>"
        + '<div class="r-path">' + (r.doc.group ? r.doc.group.replace(/</g, "&lt;") : r.doc.url) + "</div>"
        + (snip ? '<div class="r-snippet">' + snip + "</div>" : "")
        + "</a>";
    }).join("");
  }

  if (input) {
    let timer;
    input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => runSearch(input.value), 90); });
    input.addEventListener("keydown", (e) => {
      const links = Array.from(resultsBox.querySelectorAll("a"));
      if (e.key === "ArrowDown") { e.preventDefault(); selIdx = Math.min(selIdx + 1, links.length - 1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); selIdx = Math.max(selIdx - 1, 0); }
      else if (e.key === "Enter") { if (links[selIdx]) goResult(links[selIdx].getAttribute("href")); return; }
      else return;
      links.forEach((l, i) => l.classList.toggle("sel", i === selIdx));
      if (links[selIdx]) links[selIdx].scrollIntoView({ block: "nearest" });
    });
  }
  if (resultsBox) resultsBox.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest("a[href]");
    if (a) { e.preventDefault(); goResult(a.getAttribute("href")); }
  });

  // ── boot ───────────────────────────────────────────────────────────────
  history.replaceState({ spa: true }, "", location.pathname + location.search + location.hash);
  initPage();
})();
