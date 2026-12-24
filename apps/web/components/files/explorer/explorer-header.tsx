"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  CaseSensitive,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  FileText,
  FolderGit2,
  Highlighter,
  ListFilter,
  Regex,
  ScanSearch,
  Search,
  X,
} from "lucide-react";

import { SolarIcon } from "@/components/solar-icons";
import { copyText } from "@/lib/clipboard";
import { useTranslation } from "@/lib/i18n";
import { matchingIndexes } from "./explorer-search";
import { HoverTip } from "@/components/ui/tooltip";
import { Button } from "@/components/ui/button";
import { Toggle } from "@/components/ui/toggle";
import styles from "../files-panel.module.css";

/** Names, as a list of the matches or marked in the tree; or the text in the files. */
export type ExplorerSearchMode = "filter" | "highlight" | "contents";

export { copyText } from "@/lib/clipboard";

export function ExplorerMatchText({
  value,
  query,
  fuzzy,
  current = false,
  className,
}: {
  value: string;
  query: string;
  fuzzy: boolean;
  current?: boolean;
  className?: string;
}) {
  const indexes = matchingIndexes(value, query, fuzzy);
  if (!indexes?.length) return <span className={className}>{value}</span>;
  const pieces: ReactNode[] = [];
  let cursor = 0;
  let start = indexes[0];
  for (let index = 1; index <= indexes.length; index += 1) {
    if (index < indexes.length && indexes[index] === indexes[index - 1] + 1) continue;
    const end = indexes[index - 1] + 1;
    if (start > cursor) pieces.push(value.slice(cursor, start));
    pieces.push(
      <span
        className={`${styles.treeNameMatch} ${current ? styles.treeNameMatchCurrent : ""}`}
        key={`${start}:${end}`}
      >
        {value.slice(start, end)}
      </span>,
    );
    cursor = end;
    start = indexes[index];
  }
  if (cursor < value.length) pieces.push(value.slice(cursor));
  return <span className={className}>{pieces}</span>;
}

export function ExplorerHeader({
  leading,
  pathNavigation,
  rootName,
  rootPath,
  showRootPath = true,
  actions,
  searchOpen,
  onSearchOpenChange,
  searchRequest = 0,
  query,
  onQueryChange,
  mode,
  onModeChange,
  fuzzy,
  onFuzzyChange,
  includeIgnored = false,
  onIncludeIgnoredChange,
  textOptions,
  folder = "",
  onFolderClear,
  resultCount,
  resultIndex,
  onMoveResult,
  onOpenResult,
  hideSearch = false,
}: {
  leading?: ReactNode;
  pathNavigation?: ReactNode;
  rootName: string;
  rootPath: string | null;
  showRootPath?: boolean;
  actions?: ReactNode;
  searchOpen: boolean;
  onSearchOpenChange: (open: boolean) => void;
  /** Counts the times the search was asked for outside the header; each one focuses the field. */
  searchRequest?: number;
  query: string;
  onQueryChange: (query: string) => void;
  mode: ExplorerSearchMode;
  onModeChange: (mode: ExplorerSearchMode) => void;
  fuzzy: boolean;
  onFuzzyChange: (fuzzy: boolean) => void;
  /** Whether the search also covers what .gitignore ignores, and installed packages and caches.
   *  The option shows where a change of it is handled. */
  includeIgnored?: boolean;
  onIncludeIgnoredChange?: (include: boolean) => void;
  /** The options of a search for text in the files. The mode shows where they are given. */
  textOptions?: {
    matchCase: boolean; onMatchCaseChange: (matchCase: boolean) => void;
    regex: boolean; onRegexChange: (regex: boolean) => void;
  };
  /** The folder the search is limited to, "" for the whole project. */
  folder?: string;
  onFolderClear?: () => void;
  resultCount: number;
  resultIndex: number;
  onMoveResult: (delta: number) => void;
  /** Enter in the search field. */
  onOpenResult?: () => void;
  hideSearch?: boolean;
}) {
  const { text } = useTranslation();
  const [pathExpanded, setPathExpanded] = useState(false);
  const [copied, setCopied] = useState(false);
  const revealTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const searchRef = useRef<HTMLInputElement>(null);

  const clearRevealTimer = () => {
    if (revealTimer.current) clearTimeout(revealTimer.current);
    revealTimer.current = null;
  };

  useEffect(() => () => clearRevealTimer(), []);
  useEffect(() => {
    if (searchOpen) searchRef.current?.focus();
  }, [searchOpen, folder, mode, searchRequest]);

  const closeSearch = () => {
    onQueryChange("");
    onSearchOpenChange(false);
  };
  const filterLabel = text("Filter", "筛选");
  const highlightLabel = text("Highlight", "高亮");
  const fuzzyLabel = text("Fuzzy", "模糊");
  const ignoredLabel = text("Ignored files", "忽略的文件");
  const contentsLabel = text("Text in files", "文件内容");
  const caseLabel = text("Match case", "区分大小写");
  const regexLabel = text("Regular expression", "正则表达式");
  const contents = mode === "contents" && !!textOptions;
  const placeholder = contents ? text("Search text in files", "搜索文件内容") : text("Search", "搜索");
  const folderName = folder.split("/").pop();
  const ignoredTip = text("Also search files that .gitignore ignores, and node_modules and caches", "同时搜索 .gitignore 忽略的文件，以及 node_modules 和缓存");

  return (
    <div className={styles.treeHeader}>
      {pathNavigation ? <div className={styles.filePathRow}>{leading}{pathNavigation}</div> : null}
      <div
        className={`${styles.treeToolbar} ${showRootPath && pathExpanded ? styles.treeToolbarExpanded : ""}`}
        onMouseLeave={() => {
          clearRevealTimer();
          setPathExpanded(false);
        }}
      >
        {!pathNavigation ? leading : null}
        {showRootPath && !pathNavigation ? (
          <div className={styles.treeRootPath}>
            <SolarIcon name="folder-open" size={16} motionPreset="none" className={`${styles.treeRootIcon} text-[var(--folder-color)]`} aria-hidden="true" />
            <button
              className={styles.treeRootLabel}
              type="button"
              aria-expanded={pathExpanded}
              onMouseEnter={() => {
                clearRevealTimer();
                revealTimer.current = setTimeout(() => setPathExpanded(true), 1500);
              }}
              onMouseLeave={() => {
                if (!pathExpanded) clearRevealTimer();
              }}
              onClick={() => setPathExpanded((value) => !value)}
            >
              {rootName}
            </button>
            <span className={styles.treeRootFullPath}>{rootPath ?? rootName}</span>
            <HoverTip label={copied ? text("Copied", "已复制") : text("Copy path", "复制路径")}><Button
              className={pathExpanded ? undefined : "hidden"}
              type="button"
              variant="ghost"
              size="icon-sm"
              disabled={!rootPath}

              aria-label={text("Copy path", "复制路径")}
              onClick={() => {
                if (!rootPath) return;
                void copyText(rootPath).then(success => {
                  if (!success) return;
                  setCopied(true);
                  setTimeout(() => setCopied(false), 1200);
                });
              }}
            >
              {copied ? <Check /> : <Copy />}
            </Button></HoverTip>
          </div>
        ) : null}
        <div className={`${styles.treeToolbarActions} ${!showRootPath ? "ml-[auto]" : ""}`}>
          {!hideSearch && (
          <HoverTip label={searchOpen ? text("Close search", "关闭搜索") : text("Search", "搜索")}><Button
            type="button"
            variant="ghost"
            size="icon-sm"
            onClick={() => searchOpen ? closeSearch() : onSearchOpenChange(true)}
            aria-expanded={searchOpen}
            aria-label={searchOpen ? text("Close search", "关闭搜索") : text("Search", "搜索")}
          >
            <Search />
          </Button></HoverTip>
          )}
          {actions}
        </div>
      </div>
      {!hideSearch && (
      <div
        className={`${styles.treeSearchPanel} ${searchOpen ? styles.treeSearchPanelOpen : ""}`}
        aria-hidden={!searchOpen}
        data-search-options={textOptions ? 6 : onIncludeIgnoredChange ? 4 : 3}
      >
        <div className={styles.treeSearchBox}>
          <Search className={styles.treeSearchLeading} aria-hidden="true" />
          {folder ? (
            <HoverTip label={text(`Only in ${folder}. Click to search the whole project`, `仅在 ${folder} 中。点击以搜索整个项目`)}>
              <Button type="button" variant="elevated" size="xs" className="max-w-[45%] min-w-0 shrink-0" tabIndex={searchOpen ? 0 : -1}
                aria-label={text(`Only in ${folder}. Search the whole project`, `仅在 ${folder} 中。搜索整个项目`)} onClick={onFolderClear}>
                <span className="truncate">{folderName}</span><X aria-hidden="true" />
              </Button>
            </HoverTip>
          ) : null}
          <input
            ref={searchRef}
            className={styles.treeSearchInput}
            value={query}
            onChange={(event) => onQueryChange(event.target.value)}
            placeholder={placeholder}
            aria-label={placeholder}
            tabIndex={searchOpen ? 0 : -1}
            onKeyDown={(event) => {
              if (event.key === "Escape") closeSearch();
              else if (event.key === "ArrowUp" && resultCount) {
                event.preventDefault();
                onMoveResult(-1);
              } else if (event.key === "ArrowDown" && resultCount) {
                event.preventDefault();
                onMoveResult(1);
              } else if (event.key === "Enter" && !event.nativeEvent.isComposing && resultCount && onOpenResult) {
                event.preventDefault();
                onOpenResult();
              }
            }}
          />
          <div className="flex shrink-0 items-center gap-[1px]">
            {query ? (
              <>
                <span className={styles.treeSearchCount} aria-live="polite">
                  {resultCount ? resultIndex + 1 : 0} / {resultCount}
                </span>
                <HoverTip label={text("Previous match", "上一个匹配项")}><Button variant="ghost" size="icon-xs" type="button" disabled={!resultCount} tabIndex={searchOpen ? 0 : -1} aria-label={text("Previous match", "上一个匹配项")} onClick={() => onMoveResult(-1)}><ChevronUp /></Button></HoverTip>
                <HoverTip label={text("Next match", "下一个匹配项")}><Button variant="ghost" size="icon-xs" type="button" disabled={!resultCount} tabIndex={searchOpen ? 0 : -1} aria-label={text("Next match", "下一个匹配项")} onClick={() => onMoveResult(1)}><ChevronDown /></Button></HoverTip>
              </>
            ) : null}
            <HoverTip label={text("Clear", "清除")}><Button className={query ? undefined : "hidden"} variant="ghost" size="icon-xs" type="button" disabled={!query} tabIndex={searchOpen ? 0 : -1} aria-label={text("Clear", "清除")} onClick={() => onQueryChange("")}><X /></Button></HoverTip>
          </div>
        </div>
        <div className="h-(--ui-button-h-sm) mt-[4px] flex items-center justify-between gap-[8px]">
          <div className="flex items-center gap-[2px]" role="group" aria-label={text("Search display mode", "搜索显示模式")}>
            <HoverTip label={filterLabel}>
              <Toggle size="sm" pressed={mode === "filter"} tabIndex={searchOpen ? 0 : -1} aria-label={filterLabel} onPressedChange={() => onModeChange("filter")}>
                <ListFilter aria-hidden="true" />
                <span data-search-toggle-label="">{filterLabel}</span>
              </Toggle>
            </HoverTip>
            <HoverTip label={highlightLabel}>
              <Toggle size="sm" pressed={mode === "highlight"} tabIndex={searchOpen ? 0 : -1} aria-label={highlightLabel} onPressedChange={() => onModeChange("highlight")}>
                <Highlighter aria-hidden="true" />
                <span data-search-toggle-label="">{highlightLabel}</span>
              </Toggle>
            </HoverTip>
            {textOptions ? (
              <HoverTip label={contentsLabel}>
                <Toggle size="sm" pressed={mode === "contents"} tabIndex={searchOpen ? 0 : -1} aria-label={contentsLabel} onPressedChange={() => onModeChange("contents")}>
                  <FileText aria-hidden="true" />
                  <span data-search-toggle-label="">{contentsLabel}</span>
                </Toggle>
              </HoverTip>
            ) : null}
          </div>
          <div className="flex items-center gap-[2px]" role="group" aria-label={text("Search options", "搜索选项")}>
            {onIncludeIgnoredChange ? (
              <HoverTip label={ignoredTip}>
                <Toggle size="sm" pressed={includeIgnored} tabIndex={searchOpen ? 0 : -1} aria-label={ignoredLabel} onPressedChange={onIncludeIgnoredChange}>
                  <FolderGit2 aria-hidden="true" />
                  <span data-search-toggle-label="">{ignoredLabel}</span>
                </Toggle>
              </HoverTip>
            ) : null}
            {contents ? (
              <>
                <HoverTip label={caseLabel}>
                  <Toggle size="sm" pressed={textOptions.matchCase} tabIndex={searchOpen ? 0 : -1} aria-label={caseLabel} onPressedChange={textOptions.onMatchCaseChange}>
                    <CaseSensitive aria-hidden="true" />
                    <span data-search-toggle-label="">{caseLabel}</span>
                  </Toggle>
                </HoverTip>
                <HoverTip label={regexLabel}>
                  <Toggle size="sm" pressed={textOptions.regex} tabIndex={searchOpen ? 0 : -1} aria-label={regexLabel} onPressedChange={textOptions.onRegexChange}>
                    <Regex aria-hidden="true" />
                    <span data-search-toggle-label="">{regexLabel}</span>
                  </Toggle>
                </HoverTip>
              </>
            ) : (
              <HoverTip label={fuzzyLabel}>
                <Toggle size="sm" pressed={fuzzy} tabIndex={searchOpen ? 0 : -1} aria-label={fuzzyLabel} onPressedChange={onFuzzyChange}>
                  <ScanSearch aria-hidden="true" />
                  <span data-search-toggle-label="">{fuzzyLabel}</span>
                </Toggle>
              </HoverTip>
            )}
          </div>
        </div>
      </div>
      )}
    </div>
  );
}
