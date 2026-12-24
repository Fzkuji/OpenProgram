"use client";

/** The pull requests: which ones, words in the title, and the rows a page at a time. */
import { SolarIcon } from "@/components/solar-icons";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { itemCls } from "@/components/ui/menu/menu-styles";
import { SearchInput } from "@/components/ui/search-input";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { checksLabel, type PrChecks } from "@/lib/git/pr-checks";
import { hostWords, type GitHost } from "@/lib/git/hosts";
import type { PullRequestFilter, PullRequestPage } from "@/lib/git/pull-requests";
import { useTranslation } from "@/lib/i18n";

/** `isPipeline`: a list of GitLab knows the whole pipeline, not its jobs. */
function ChecksBadge({ checks, isPipeline }: { checks: PrChecks | null; isPipeline: boolean }) {
  const { text } = useTranslation();
  if (!checks) return null;
  const variant = checks.failed_count ? "destructive" : checks.pending ? "warning" : "success";
  if (isPipeline) {
    return (
      <Badge variant={variant} dot>
        {checks.failed_count ? text("pipeline failed", "流水线失败") : checks.pending ? text("pipeline running", "流水线运行中") : text("pipeline passed", "流水线通过")}
      </Badge>
    );
  }
  const label = checks.failed_count
    ? text(`${checks.failed_count} failing`, `${checks.failed_count} 个未通过`)
    : checks.pending ? text(`${checks.pending} running`, `${checks.pending} 个运行中`) : text("Checks passed", "检查通过");
  return <Badge variant={variant} dot data-tip={checksLabel(checks, text)}>{label}</Badge>;
}

export function PullRequestList({ page, host, which, words, branch, reading, onWhich, onWords, onOpen, onMore, onNew }: {
  /** Null until the first page is read. */
  page: PullRequestPage | null;
  host?: GitHost | null;
  which: PullRequestFilter;
  words: string;
  /** The folder's branch: its pull request is marked. */
  branch: string | null;
  reading: boolean;
  onWhich: (which: PullRequestFilter) => void;
  onWords: (words: string) => void;
  onOpen: (number: number) => void;
  onMore: () => void;
  onNew: () => void;
}) {
  const { text, locale } = useTranslation();
  const { isGitLab, one, many, mark, zh, zhLong, gap } = hostWords(host);
  const none = words.trim()
    ? text(`No ${one} shown here has these words in its title.`, `这里没有标题包含这些词的${gap}${zh}。`)
    : which === "mine" ? text(`You have no open ${many} here.`, `你在这里没有打开的${gap}${zh}。`)
      : which === "review" ? text(`No ${one} waits for your review.`, `没有等待你审阅的${gap}${zh}。`)
        : which === "closed" ? text(`No closed ${many}.`, `没有已关闭的${gap}${zh}。`)
          : text(`No open ${many}.`, `没有打开的${gap}${zh}。`);
  // "#12", "!12" and "12" name one pull or merge request, whatever the filter shows.
  const named = /^[#!]?([1-9]\d{0,8})$/.exec(words.trim())?.[1];
  return (
    <div className="grid gap-[8px]">
      <div className="flex flex-wrap items-center gap-[8px]">
        <Tabs value={which} onValueChange={(value) => onWhich(value as PullRequestFilter)}>
          <TabsList aria-label={text(`Which ${many}`, `显示哪些${gap}${zh}`)}>
            <TabsTrigger value="all">{text("All", "全部")}</TabsTrigger>
            <TabsTrigger value="mine">{text("Mine", "我的")}</TabsTrigger>
            <TabsTrigger value="review">{text("Review requested", "请求我审阅")}</TabsTrigger>
            <TabsTrigger value="closed">{text("Closed", "已关闭")}</TabsTrigger>
          </TabsList>
        </Tabs>
        <SearchInput
          className="min-w-[140px] flex-1"
          value={words}
          onChange={onWords}
          placeholder={text(`Title or ${mark}number`, `标题或 ${mark}编号`)}
          aria-label={text(`Search ${many}`, `搜索${gap}${zh}`)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && named && !event.nativeEvent.isComposing) { event.preventDefault(); onOpen(Number(named)); }
          }}
        />
        <Button type="button" variant="elevated" onClick={onNew}>{text(`New ${one}`, `新建${zhLong}`)}</Button>
      </div>
      {named ? (
        <button type="button" className={`${itemCls(false)} w-full text-left`} onClick={() => onOpen(Number(named))}>
          <SolarIcon name="arrow-right" size={16} fit="fill" className="opacity-70" />
          <span className="min-w-0 flex-1 truncate">{text(`Open ${mark}${named}`, `打开 ${mark}${named}`)}</span>
        </button>
      ) : null}
      <div>
        {page?.pulls.map((row) => (
          <button
            key={row.number}
            type="button"
            className={`${itemCls(false)} h-auto! w-full flex-wrap py-[6px]! text-left`}
            onClick={() => onOpen(row.number)}
          >
            <SolarIcon name="git-pull-request" size={16} fit="fill" className="opacity-70" />
            <span className="min-w-0 flex-1 basis-[220px]">
              <span className="block truncate">{row.title}</span>
              <span className="block truncate text-fs-xs text-text-muted">
                {`${mark}${row.number} · ${row.branch} · ${row.author || text("deleted account", "已删除的账号")}`}
                {row.updated_at ? ` · ${formatRelativeTime(Date.parse(row.updated_at) / 1000, locale)}` : ""}
              </span>
            </span>
            {row.branch === branch && row.in_origin !== false ? <Badge variant="muted">{text("this branch", "当前分支")}</Badge> : null}
            {row.state === "MERGED" ? <Badge variant="success">{text("merged", "已合并")}</Badge> : null}
            {row.is_draft ? <Badge variant="muted">{text("draft", "草稿")}</Badge> : null}
            {row.review_decision === "APPROVED" ? <Badge variant="success">{text("approved", "已批准")}</Badge> : null}
            {row.review_decision === "CHANGES_REQUESTED" ? <Badge variant="warning">{text("changes requested", "要求修改")}</Badge> : null}
            {row.repair?.on ? <Badge variant="accent">{text("automatic repair", "自动修复")}</Badge> : null}
            {row.repair && !row.repair.on ? <Badge variant="warning">{text("repair ended", "修复已结束")}</Badge> : null}
            <ChecksBadge checks={row.checks} isPipeline={isGitLab} />
          </button>
        ))}
      </div>
      {page && !page.pulls.length ? <p className="py-[24px] text-center text-text-muted">{none}</p> : null}
      {page?.after ? (
        <div className="flex items-center justify-center gap-[10px] py-[4px]">
          <span className="text-fs-xs text-text-muted">
            {page.total === null ? page.pulls.length : text(`${page.pulls.length} of ${page.total}`, `${page.pulls.length} / ${page.total}`)}
          </span>
          <Button type="button" size="sm" variant="elevated" disabled={reading} onClick={onMore}>
            {reading ? text("Loading…", "正在加载…") : text("Show more", "显示更多")}
          </Button>
        </div>
      ) : null}
    </div>
  );
}
