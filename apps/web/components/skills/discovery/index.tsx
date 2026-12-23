"use client";

/**
 * Skills Discovery panel — pick + install skills from configured
 * catalog sources (ClawHub registry, custom repos, etc.). Originally
 * a single 588-line file; split into:
 *   - types.ts          CatalogState / Source / SortKey
 *   - helpers.ts        slugFromUrl / hasStats / fmtCount /
 *                       relTime / hostname
 *   - catalog-list.tsx  grid + search + sort of one source's entries
 *   - index.tsx         this file — the source list + install plumbing
 */
import { useEffect, useMemo, useState } from "react";

import { useSkills, type Skill } from "@/lib/abilities/skills-store";
import { isAbort, readUntilAnswered } from "@/lib/abilities/kept-read";
import { useTranslation } from "@/lib/i18n";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { Spinner } from "@/components/ui/spinner";
import { HoverTip } from "@/components/ui/tooltip";

import { CatalogList } from "./catalog-list";
import { hostname, slugFromUrl } from "./helpers";
import type { CatalogState, Source } from "./types";
import { cn } from "@/lib/utils";
import { ChevronRight, RefreshCw } from "lucide-react";
import { confirmAction } from "@/components/ui/confirm-dialog";
import styles from "../skills-page.module.css";

export function DiscoverySources({ query }: { query?: string } = {}) {
  const { text } = useTranslation();
  const {
    skills,
    discoverySources, discoverySuggested,
    fetchDiscoverySources, fetchDiscoverySuggested,
    addDiscoverySource, removeDiscoverySource,
    browseDiscovery, installFromDiscovery,
    deleteSkill,
  } = useSkills();

  const [newUrl, setNewUrl] = useState("");
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [catalogs, setCatalogs] = useState<Record<string, CatalogState>>({});
  const [installingKey, setInstallingKey] = useState<string | null>(null);
  const [bulkUrl, setBulkUrl] = useState<string | null>(null);
  const [checkingUrl, setCheckingUrl] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  // Both lists are read until they answer, quietly and after a growing
  // pause; a refused read (HTTP 4xx) is not asked again.
  useEffect(() => {
    const controller = new AbortController();
    const quiet = (what: string) => (cause: unknown) => { if (!isAbort(cause)) console.warn(`[skills] ${what} read refused`, cause); };
    readUntilAnswered("skills:discovery-sources", fetchDiscoverySources, controller.signal).catch(quiet("discovery sources"));
    readUntilAnswered("skills:discovery-suggested", fetchDiscoverySuggested, controller.signal).catch(quiet("suggested sources"));
    return () => controller.abort();
  }, [fetchDiscoverySources, fetchDiscoverySuggested]);

  // Merge suggested + custom into one list, suggested first.
  // Custom entries that share a slug with a suggested entry are dropped —
  // they install into the same namespace folder so they'd be redundant
  // cards (and were a recurring source of confusion).
  const sources: Source[] = useMemo(() => {
    const suggested = discoverySuggested.map<Source>((s) => ({
      url: s.url,
      label: s.label,
      slug: s.slug || slugFromUrl(s.url),
      description: s.description,
      added: s.added,
      origin: "suggested",
    }));
    const suggestedUrls = new Set(suggested.map((s) => s.url));
    const suggestedSlugs = new Set(suggested.map((s) => s.slug));
    const custom = discoverySources
      .filter((u) => !suggestedUrls.has(u))
      .map<Source>((u) => ({
        url: u,
        label: hostname(u) || u,
        slug: slugFromUrl(u),
        description: "",
        added: true,
        origin: "custom",
      }))
      .filter((c) => !suggestedSlugs.has(c.slug));
    return [...suggested, ...custom];
  }, [discoverySuggested, discoverySources]);

  // Names already installed (full path including namespace) — used to mark
  // "Installed" on catalog rows.
  const installedNames = useMemo(() => {
    const set = new Set<string>();
    for (const s of skills as Skill[]) set.add(s.name);
    return set;
  }, [skills]);

  // How many skills from each source are already installed in its namespace,
  // counted by matching the slug prefix against the global skills list.
  const installedCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const src of sources) {
      const prefix = src.slug + "/";
      counts[src.url] = (skills as Skill[]).filter((sk) => sk.name.startsWith(prefix)).length;
    }
    return counts;
  }, [sources, skills]);

  function toggleExpand(url: string) {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(url)) {
        next.delete(url);
      } else {
        next.add(url);
        if (!catalogs[url]) loadCatalog(url);
      }
      return next;
    });
  }

  async function loadCatalog(url: string) {
    setCatalogs((c) => ({
      ...c,
      [url]: { loading: true, entries: null, error: null, outdated: new Set() },
    }));
    try {
      const entries = await browseDiscovery(url);
      // Best-effort outdated diff — runs server-side, ignore failure.
      let outdated = new Set<string>();
      try {
        const r = await fetch(`/api/skills/discovery/diff?url=${encodeURIComponent(url)}`);
        if (r.ok) {
          const d = await r.json() as { outdated?: string[] };
          outdated = new Set(d.outdated || []);
        }
      } catch { /* ignore */ }
      setCatalogs((c) => ({
        ...c,
        [url]: { loading: false, entries, error: null, outdated },
      }));
    } catch (e) {
      setCatalogs((c) => ({
        ...c,
        [url]: { loading: false, entries: null, error: String(e), outdated: new Set() },
      }));
    }
  }

  async function handleAddCustom() {
    const url = newUrl.trim();
    if (!url) return;
    await addDiscoverySource(url);
    setNewUrl("");
    setExpanded((p) => new Set(p).add(url));
    loadCatalog(url);
  }

  async function handleInstallOne(source: Source, name: string) {
    const key = `${source.url}::${name}`;
    setInstallingKey(key);
    setStatus(null);
    try {
      const full = await installFromDiscovery(source.url, name, source.slug);
      setStatus(text(`Installed ${full}`, `已安装 ${full}`));
    } catch (e) {
      setStatus(text(`Failed: ${String(e)}`, `失败：${String(e)}`));
    } finally {
      setInstallingKey(null);
    }
  }

  async function handleRefreshDiff(source: Source) {
    setCheckingUrl(source.url);
    setStatus(null);
    try {
      const r = await fetch(
        `/api/skills/discovery/diff?url=${encodeURIComponent(source.url)}`,
      );
      if (r.ok) {
        const d = await r.json() as { outdated?: string[] };
        const newOutdated = new Set(d.outdated || []);
        setCatalogs((c) => {
          const prev = c[source.url] ?? {
            loading: false,
            entries: null,
            error: null,
            outdated: new Set<string>(),
          };
          return { ...c, [source.url]: { ...prev, outdated: newOutdated } };
        });
        setStatus(
          newOutdated.size > 0
            ? text(
                `${source.label}: ${newOutdated.size} update${newOutdated.size === 1 ? "" : "s"} available`,
                `${source.label}：有 ${newOutdated.size} 个更新`,
              )
            : text(`${source.label}: already up to date`, `${source.label}：已是最新`),
        );
      } else {
        setStatus(text(`Check failed: HTTP ${r.status}`, `检查失败：HTTP ${r.status}`));
      }
    } catch (e) {
      setStatus(text(`Check failed: ${String(e)}`, `检查失败：${String(e)}`));
    } finally {
      setCheckingUrl(null);
    }
  }

  async function handleUpdateOutdated(source: Source) {
    const cat = catalogs[source.url];
    if (!cat?.outdated || cat.outdated.size === 0) return;
    setBulkUrl(source.url);
    setStatus(null);
    let ok = 0;
    let fail = 0;
    try {
      for (const fullName of Array.from(cat.outdated)) {
        const short = fullName.includes("/")
          ? fullName.slice(fullName.indexOf("/") + 1)
          : fullName;
        try {
          await installFromDiscovery(source.url, short, source.slug);
          ok += 1;
        } catch {
          fail += 1;
        }
      }
      setStatus(
        text(
          `Updated ${ok}/${cat.outdated.size} outdated skill${ok === 1 ? "" : "s"}` +
            (fail ? ` (${fail} failed)` : ""),
          `已更新 ${ok}/${cat.outdated.size} 个过期技能` +
            (fail ? `（${fail} 个失败）` : ""),
        ),
      );
      // Refresh diff so the badge counts catch up.
      try {
        const r = await fetch(
          `/api/skills/discovery/diff?url=${encodeURIComponent(source.url)}`,
        );
        if (r.ok) {
          const d = await r.json() as { outdated?: string[] };
          setCatalogs((c) => ({
            ...c,
            [source.url]: { ...c[source.url], outdated: new Set(d.outdated || []) },
          }));
        }
      } catch {
        /* ignore */
      }
    } finally {
      setBulkUrl(null);
    }
  }

  // -- Bulk install ----------------------------------------------------
  // Confirm + sequentially install every catalog entry not already in
  // the user's skills list. We put the count in the confirmation
  // explicitly because some catalogs are huge (Reza's Mega Pack ships
  // ~300 skills) and an accidental click would otherwise queue a
  // 30-minute background download with no undo affordance.
  async function handleBulkInstall(source: Source, toInstall: string[]) {
    if (toInstall.length === 0) return;
    const ok = await confirmAction({
      title: text(
        `Install all ${toInstall.length} skill${toInstall.length === 1 ? "" : "s"} from ${source.label} into the “${source.slug}/” namespace?`,
        `将 ${source.label} 中的全部 ${toInstall.length} 个技能安装到“${source.slug}/”命名空间？`,
      ),
      description: text(
        "Each entry is downloaded sequentially — large catalogs can take a while. You can cancel by closing the tab; partial installs are kept.",
        "每个条目会依次下载，大型目录可能需要较长时间。关闭标签页即可中止，已完成的部分会保留。",
      ),
      confirmLabel: text("Install", "安装"),
    });
    if (!ok) return;
    setBulkUrl(source.url);
    setStatus(text(
      `Installing 0/${toInstall.length} from ${source.label}…`,
      `正在从 ${source.label} 安装 0/${toInstall.length}…`,
    ));
    let done = 0;
    let fail = 0;
    try {
      for (const name of toInstall) {
        try {
          await installFromDiscovery(source.url, name, source.slug);
        } catch {
          fail += 1;
        }
        done += 1;
        setStatus(text(
          `Installing ${done}/${toInstall.length} from ${source.label}${fail ? ` (${fail} failed)` : ""}…`,
          `正在从 ${source.label} 安装 ${done}/${toInstall.length}${fail ? `（${fail} 个失败）` : ""}…`,
        ));
      }
      setStatus(text(
        `Installed ${done - fail}/${toInstall.length} from ${source.label}${fail ? ` (${fail} failed)` : ""}`,
        `已从 ${source.label} 安装 ${done - fail}/${toInstall.length}${fail ? `（${fail} 个失败）` : ""}`,
      ));
    } finally {
      setBulkUrl(null);
    }
  }

  // -- Bulk uninstall --------------------------------------------------
  // Walk the live ``skills`` list (not the catalog) so we delete
  // every skill currently under the source's namespace, even ones
  // the catalog has since dropped. Same confirm + sequential loop +
  // status pattern as the install path; ``deleteSkill`` already
  // refreshes ``skills`` via the store so the green "N/N installed"
  // badge ticks down in real time.
  async function handleBulkUninstall(source: Source) {
    const prefix = source.slug + "/";
    const toRemove = (skills as Skill[])
      .filter((sk) => sk.name.startsWith(prefix))
      .map((sk) => sk.name);
    if (toRemove.length === 0) return;
    const ok = await confirmAction({
      title: text(
        `Uninstall all ${toRemove.length} skill${toRemove.length === 1 ? "" : "s"} currently installed under “${source.slug}/”?`,
        `卸载“${source.slug}/”下当前已安装的全部 ${toRemove.length} 个技能？`,
      ),
      description: text(
        "This deletes them from disk. You can reinstall any of them from this catalog later.",
        "这会将它们从磁盘删除，之后仍可随时从该目录重新安装。",
      ),
      confirmLabel: text("Uninstall", "卸载"),
      destructive: true,
    });
    if (!ok) return;
    setBulkUrl(source.url);
    setStatus(text(
      `Uninstalling 0/${toRemove.length} from ${source.label}…`,
      `正在从 ${source.label} 卸载 0/${toRemove.length}…`,
    ));
    let done = 0;
    let fail = 0;
    try {
      for (const fullName of toRemove) {
        try {
          await deleteSkill(fullName);
        } catch {
          fail += 1;
        }
        done += 1;
        setStatus(text(
          `Uninstalling ${done}/${toRemove.length} from ${source.label}${fail ? ` (${fail} failed)` : ""}…`,
          `正在从 ${source.label} 卸载 ${done}/${toRemove.length}${fail ? `（${fail} 个失败）` : ""}…`,
        ));
      }
      setStatus(text(
        `Uninstalled ${done - fail}/${toRemove.length} from ${source.label}${fail ? ` (${fail} failed)` : ""}`,
        `已从 ${source.label} 卸载 ${done - fail}/${toRemove.length}${fail ? `（${fail} 个失败）` : ""}`,
      ));
    } finally {
      setBulkUrl(null);
    }
  }

  async function handleRemoveCustom(source: Source) {
    const ok = await confirmAction({
      title: text(`Remove source “${source.label}”?`, `移除来源“${source.label}”？`),
      description: text(
        "Installed skills stay on disk; only this catalog URL is removed from Discover.",
        "已安装的技能会保留在磁盘上，仅从“发现”中移除该目录 URL。",
      ),
      confirmLabel: text("Remove", "移除"),
      destructive: true,
    });
    if (!ok) return;
    await removeDiscoverySource(source.url);
  }

  return (
    <div className="space-y-4">
      <section>
        <h3 className="mb-1 text-fs-sm font-semibold text-text-bright">{text("Skill catalogs", "技能目录")}</h3>
        <p className="mb-3 text-fs-2xs text-text-secondary">
          {text("Discovery only finds and downloads skills. Installed skills appear in the ", "发现页只负责查找和下载技能。已安装技能会显示在")}
          <strong>{text("Installed", "已安装")}</strong>
          {text(" tab. Enable, disable or delete them there.", "标签页，可以在那里启用、禁用或删除。")}
        </p>
        <ul className="space-y-2">
          {sources.map((s) => {
            const open = expanded.has(s.url);
            const cat = catalogs[s.url];
            const installed = installedCounts[s.url] || 0;
            const catalogTotal = cat?.entries?.length;
            const outdatedCount = cat?.outdated?.size ?? 0;
            // Names in this catalog that aren't already installed
            // under the source's namespace. Drives the "Install all N"
            // button on the source row; empty list means we either
            // haven't loaded the catalog yet (no button) or the user
            // is fully installed (Update button shows instead).
            const uninstalledNames: string[] = cat?.entries
              ? cat.entries
                  .filter((e) => !installedNames.has(
                    s.slug ? `${s.slug}/${e.name}` : e.name,
                  ))
                  .map((e) => e.name)
              : [];
            const uninstalledCount = uninstalledNames.length;
            const isBulkBusy = bulkUrl === s.url;
            return (
              <li key={s.url} className="overflow-hidden rounded-xl border border-border">
                <div className="flex items-start gap-3 p-3 hover:bg-bg-hover hover:text-nav-color-hover">
                  <button
                    type="button"
                    aria-expanded={open}
                    onClick={() => toggleExpand(s.url)}
                    className="flex min-w-0 flex-1 cursor-pointer select-none items-start gap-3 border-0 bg-transparent p-0 text-left text-inherit"
                  >
                    <ChevronRight
                      size={14}
                      aria-hidden
                      className={cn("mt-[3px] shrink-0 text-text-secondary op-disclosure-chev", open && "rotate-90")}
                    />
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-fs-sm font-medium text-text-bright">{s.label}</span>
                        {installed > 0 && (
                          <Badge
                            variant="success"
                            data-tip={text(`Installed under ${s.slug}/`, `安装在 ${s.slug}/ 下`)}
                          >
                            {catalogTotal !== undefined
                              ? text(`${installed}/${catalogTotal} installed`, `已安装 ${installed}/${catalogTotal}`)
                              : text(`${installed} installed`, `已安装 ${installed}`)}
                          </Badge>
                        )}
                        {outdatedCount > 0 && (
                          <Badge
                            variant="warning"
                            data-tip={text("Local SKILL.md content differs from upstream", "本地 SKILL.md 与上游不同")}
                          >
                            {text(`${outdatedCount} outdated`, `${outdatedCount} 个过期`)}
                          </Badge>
                        )}
                        {s.origin === "custom" && (
                          <Badge variant="outline">{text("custom", "自定义")}</Badge>
                        )}
                      </div>
                      {s.description && (
                        <p className="mt-1 line-clamp-2 text-fs-2xs text-text-secondary">{s.description}</p>
                      )}
                      <p className="mt-1 truncate text-fs-2xs text-text-secondary">{s.url}</p>
                    </div>
                  </button>
                  {(installed > 0 || uninstalledCount > 0 || s.origin === "custom") && (
                    <div className="flex shrink-0 flex-wrap items-center gap-2 self-center">
                      {uninstalledCount > 0 && (
                        <Button
                          type="button"
                          variant="default"
                          size="xs"
                          onClick={() => handleBulkInstall(s, uninstalledNames)}
                          disabled={isBulkBusy || checkingUrl === s.url}
                          title={text(
                            `Install the ${uninstalledCount} skill${uninstalledCount === 1 ? "" : "s"} in this catalog not already present locally`,
                            `安装该目录中本地尚未安装的 ${uninstalledCount} 个技能`,
                          )}
                        >
                          {isBulkBusy ? text("Working…", "处理中…") : text(`Install ${uninstalledCount}`, `安装 ${uninstalledCount} 个`)}
                        </Button>
                      )}
                      {installed > 0 && outdatedCount > 0 && (
                        <Button
                          type="button"
                          variant="elevated"
                          size="xs"
                          onClick={() => handleUpdateOutdated(s)}
                          disabled={isBulkBusy || checkingUrl === s.url}
                          title={text(
                            `Re-pull ${outdatedCount} skill${outdatedCount === 1 ? "" : "s"} whose upstream SKILL.md changed`,
                            `重新拉取 ${outdatedCount} 个上游 SKILL.md 已变化的技能`,
                          )}
                        >
                          {isBulkBusy ? text("Updating...", "更新中...") : text(`Update ${outdatedCount}`, `更新 ${outdatedCount}`)}
                        </Button>
                      )}
                      {installed > 0 && (
                        <HoverTip
                          label={
                            checkingUrl === s.url
                              ? text("Checking…", "检查中…")
                              : outdatedCount > 0
                                ? text("Check again", "重新检查")
                                : text("Check for updates", "检查更新")
                          }
                        >
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-xs"
                            onClick={() => handleRefreshDiff(s)}
                            disabled={isBulkBusy || checkingUrl === s.url}
                            aria-label={
                              outdatedCount > 0
                                ? text(`Check ${s.label} again`, `重新检查 ${s.label}`)
                                : text(`Check ${s.label} for updates`, `检查 ${s.label} 更新`)
                            }
                          >
                            {checkingUrl === s.url ? (
                              <Spinner />
                            ) : (
                              <RefreshCw size={12} aria-hidden />
                            )}
                          </Button>
                        </HoverTip>
                      )}
                      {installed > 0 && (
                        <Button
                          type="button"
                          variant="destructive"
                          size="xs"
                          onClick={() => handleBulkUninstall(s)}
                          disabled={isBulkBusy}
                          title={text(
                            `Delete the ${installed} skill${installed === 1 ? "" : "s"} installed from this catalog`,
                            `删除从该目录安装的 ${installed} 个技能`,
                          )}
                        >
                          {isBulkBusy ? text("Working…", "处理中…") : text(`Uninstall ${installed}`, `卸载 ${installed} 个`)}
                        </Button>
                      )}
                      {s.origin === "custom" && (
                        <Button
                          type="button"
                          variant="elevated"
                          size="xs"
                          onClick={() => void handleRemoveCustom(s)}
                        >
                          {text("Remove source", "移除来源")}
                        </Button>
                      )}
                    </div>
                  )}
                </div>
                <MotionDrawer open={open}>
                  <div className={cn(styles.discoveryBody, "border-t border-border bg-bg-secondary/40 p-2")}>
                    {cat?.loading && (
                      <div className="flex items-center gap-2 px-1 py-3 text-fs-xs text-text-secondary" role="status">
                        <Spinner />
                        <span>{text("Loading catalog…", "正在加载目录…")}</span>
                      </div>
                    )}
                    {cat?.error && (
                      <div className="px-1 py-1 text-fs-xs text-accent-red">{cat.error}</div>
                    )}
                    {cat?.entries && (
                      <CatalogList
                        entries={cat.entries}
                        source={s}
                        installedNames={installedNames}
                        outdatedNames={cat.outdated}
                        installingKey={installingKey}
                        onInstall={handleInstallOne}
                        bulkBusy={isBulkBusy}
                        externalFilter={query}
                      />
                    )}
                  </div>
                </MotionDrawer>
              </li>
            );
          })}
        </ul>
      </section>

      <section>
        <h3 className="mb-1 text-fs-sm font-semibold text-text-bright">{text("Add a source", "添加来源")}</h3>
        <p className="mb-2 text-fs-2xs text-text-secondary">
          {text("Paste a GitHub repo URL (e.g. ", "粘贴 GitHub 仓库 URL（例如 ")}
          <code>https://github.com/owner/repo</code>
          {text(") or a JSON index URL.", "）或 JSON 索引 URL。")}
        </p>
        <form
          className="flex max-w-[560px] gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            void handleAddCustom();
          }}
        >
          <Input
            value={newUrl}
            onChange={(e) => setNewUrl(e.target.value)}
            placeholder="https://github.com/owner/repo"
          />
          <Button type="submit" disabled={!newUrl.trim()}>{text("Add", "添加")}</Button>
        </form>
      </section>

      {status && <div className="text-fs-xs text-text-secondary">{status}</div>}
    </div>
  );
}
