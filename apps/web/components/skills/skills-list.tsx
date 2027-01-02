"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { skillHref, skillQuery, useSkills, type Skill } from "@/lib/abilities/skills-store";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { Switch } from "@/components/ui/switch";
import { SearchInput } from "@/components/ui/search-input";
import { HoverTip } from "@/components/ui/tooltip";
import { ManageEmptyState, ManageRow, managePageStyles as shared } from "@/components/ui/manage-page";
import { cn } from "@/lib/utils";
import { ChevronRight, ChevronsDownUp, ChevronsUpDown, TextSearch } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { pushPath } from "@/lib/nav/shallow-nav";
import {
  type AnimatedNavIconHandle,
  FileTextIcon,
  FolderCodeIcon,
  FolderOpenIcon,
  GraduationCapIcon,
  SearchIcon,
} from "@/components/animated-icons";

// --- tree node model -----------------------------------------------------

type TreeNode = {
  segment: string;          // single path segment for this node
  path: string;             // full path from root
  skill: Skill | null;      // non-null iff this node *is* a SKILL.md
  children: Map<string, TreeNode>;
};

function buildTree(skills: Skill[]): TreeNode {
  const root: TreeNode = { segment: "", path: "", skill: null, children: new Map() };
  for (const s of skills) {
    const segments = (s.path_segments && s.path_segments.length > 0)
      ? s.path_segments
      : s.name.split("/");
    let cur = root;
    let pathSoFar = "";
    segments.forEach((seg, i) => {
      pathSoFar = pathSoFar ? pathSoFar + "/" + seg : seg;
      let child = cur.children.get(seg);
      if (!child) {
        child = { segment: seg, path: pathSoFar, skill: null, children: new Map() };
        cur.children.set(seg, child);
      }
      // One that is not trusted hides no other of its name.
      if (i === segments.length - 1 && !(child.skill && s.trusted === false)) {
        child.skill = s;
      }
      cur = child;
    });
  }
  return root;
}

function sortedChildren(node: TreeNode): TreeNode[] {
  const arr = Array.from(node.children.values());
  // Folders (no skill or with children) before leaf skills, then alpha.
  arr.sort((a, b) => {
    const aFolder = a.children.size > 0 ? 0 : 1;
    const bFolder = b.children.size > 0 ? 0 : 1;
    if (aFolder !== bFolder) return aFolder - bFolder;
    return a.segment.localeCompare(b.segment);
  });
  return arr;
}

// --- rendering -----------------------------------------------------------

function SkillLeaf({ skill, depth }: { skill: Skill; depth: number }) {
  const { toggleSkill, projectId } = useSkills();
  const { text } = useTranslation();
  const open = () => pushPath(skillHref(skill.name, skill.source === "project" || skill.trusted === false
    ? { projectId, source: skill.source }
    : {}));
  return (
    <div style={{ paddingLeft: depth * 16 }}>
      <ManageRow
        icon={<FileTextIcon size={16} />}
        name={skill.source === "project" ? skill.name : skill.leaf || skill.name}
        description={skill.description}
        onClick={open}
        actions={skill.trusted === false ? (
          <>
            <Badge variant="warning" dot>{text("Not trusted", "未信任")}</Badge>
            <Button type="button" variant="elevated" size="sm" onClick={open}>
              {text("Read and trust", "阅读并信任")}
            </Button>
          </>
        ) : (
          <Switch
            checked={skill.enabled}
            onCheckedChange={(v) => toggleSkill(skill.name, v)}
            aria-label={skill.enabled
              ? text(`Disable ${skill.name}`, `禁用 ${skill.name}`)
              : text(`Enable ${skill.name}`, `启用 ${skill.name}`)}
          />
        )}
      />
    </div>
  );
}

function TreeBranch({
  node,
  depth,
  expanded,
  toggleExpanded,
  toggleBranch,
}: {
  node: TreeNode;
  depth: number;
  expanded: Set<string>;
  toggleExpanded: (path: string) => void;
  toggleBranch: (paths: string[], enabled: boolean) => void;
}) {
  const isOpen = expanded.has(node.path);
  const children = sortedChildren(node);
  const subSkills: Skill[] = [];
  const walk = (n: TreeNode) => {
    if (n.skill && n.skill.trusted !== false) subSkills.push(n.skill);
    n.children.forEach(walk);
  };
  walk(node);
  const enabledCount = subSkills.filter((s) => s.enabled).length;
  const allOn = enabledCount === subSkills.length && subSkills.length > 0;
  const isPartial = enabledCount > 0 && !allOn;
  const folderIconRef = useRef<AnimatedNavIconHandle>(null);
  const { text } = useTranslation();

  return (
    <div>
      <div
        onMouseEnter={() => folderIconRef.current?.startAnimation?.()}
        onMouseLeave={() => folderIconRef.current?.stopAnimation?.()}
        style={{ marginLeft: depth * 16 }}
        className={shared.groupRow}
      >
        <button
          type="button"
          className={shared.groupToggle}
          aria-expanded={isOpen}
          onClick={() => toggleExpanded(node.path)}
        >
        <ChevronRight
          size={14}
          aria-hidden
          className={cn("shrink-0 text-text-muted op-disclosure-chev", isOpen && "rotate-90")}
        />
        {/* Two states, both real pqoqubbw icons: collapsed = `folder-code`,
            expanded = `folder-open`. Each animates on row hover via the
            shared ref (only one is mounted at a time). */}
        {isOpen ? (
          <FolderOpenIcon
            ref={folderIconRef}
            size={16}
            className="text-text-secondary shrink-0"
            aria-hidden
          />
        ) : (
          <FolderCodeIcon
            ref={folderIconRef}
            size={16}
            className="text-text-secondary shrink-0"
            aria-hidden
          />
        )}
        <span className={shared.groupName}>{node.segment}</span>
        <span
          className={cn(shared.rowCount, isPartial && "font-medium text-primary")}
          data-partial={isPartial ? "" : undefined}
        >
          {enabledCount}/{subSkills.length}
        </span>
        </button>
        <div className="ml-auto">
          <Switch
            checked={allOn}
            onCheckedChange={(v) => toggleBranch(subSkills.map((s) => s.name), v)}
            aria-label={allOn
              ? text(`Disable ${node.segment}`, `禁用 ${node.segment}`)
              : text(`Enable ${node.segment}`, `启用 ${node.segment}`)}
          />
        </div>
      </div>
      <MotionDrawer open={isOpen}>
        <div className="mt-1 space-y-1">
          {children.map((c) =>
            c.skill && c.children.size === 0 ? (
              <SkillLeaf key={c.path} skill={c.skill} depth={depth + 1} />
            ) : (
              <TreeBranch
                key={c.path}
                node={c}
                depth={depth + 1}
                expanded={expanded}
                toggleExpanded={toggleExpanded}
                toggleBranch={toggleBranch}
              />
            )
          )}
        </div>
      </MotionDrawer>
    </div>
  );
}

export function SkillsList({
  externalFilter,
  searchBody: searchBodyProp,
  onSearchBodyChange,
  onAddSkill,
  onOpenDiscover,
  projectName,
}: {
  externalFilter?: string;
  searchBody?: boolean;
  onSearchBodyChange?: (next: boolean) => void;
  onAddSkill?: () => void;
  onOpenDiscover?: () => void;
  projectName?: string;
} = {}) {
  const { text } = useTranslation();
  const { skills, toggleSkill, projectId } = useSkills();
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set<string>());
  const [filter, setFilter] = useState("");
  const filterValue = externalFilter !== undefined ? externalFilter : filter;

  // Server-driven full-text search when ?body=true so query hits the
  // actual SKILL.md content. Local name/description filter handles the
  // default empty-query / quick-typing case without a roundtrip.
  const [localSearchBody, setLocalSearchBody] = useState(false);
  const searchBody = searchBodyProp !== undefined ? searchBodyProp : localSearchBody;
  const toggleSearchBody = () => {
    const next = !searchBody;
    if (onSearchBodyChange) onSearchBodyChange(next);
    else setLocalSearchBody(next);
  };
  const showLocalBodyToggle = onSearchBodyChange === undefined;
  const toolbarButtonSize = externalFilter === undefined ? "default" : "sm";
  const toolbarIconSize = externalFilter === undefined ? "icon" : "icon-sm";
  const [bodyHits, setBodyHits] = useState<Set<string> | null>(null);
  useEffect(() => {
    if (!searchBody || !filterValue.trim()) { setBodyHits(null); return; }
    let cancelled = false;
    (async () => {
      try {
        const r = await fetch(
          `/api/skills/_search?body=true&q=${encodeURIComponent(filterValue)}&limit=200${skillQuery({ projectId }).replace("?", "&")}`,
        );
        if (!r.ok) return;
        const data = await r.json() as { name: string }[];
        if (!cancelled) setBodyHits(new Set((Array.isArray(data) ? data : []).map((s) => s.name)));
      } catch { /* ignore */ }
    })();
    return () => { cancelled = true; };
  }, [filterValue, searchBody, projectId]);

  const filtered = useMemo(() => {
    if (!filterValue.trim()) return skills;
    const q = filterValue.toLowerCase();
    return skills.filter((s) => {
      if (
        s.name.toLowerCase().includes(q) ||
        (s.description || "").toLowerCase().includes(q)
      ) return true;
      if (searchBody && bodyHits) return bodyHits.has(s.name);
      return false;
    });
  }, [skills, filterValue, searchBody, bodyHits]);

  // The project's own skills are listed apart: only its chats have them.
  const projectSkills = useMemo(
    () => filtered.filter((s) => s.source === "project").sort((a, b) => a.name.localeCompare(b.name)),
    [filtered],
  );

  // Split optional skills off so they live in a collapsible section
  // at the bottom — mirrors hermes' optional-skills/ idea.
  const requiredSkills = useMemo(
    () => filtered.filter((s) => s.source !== "project" && !s.optional),
    [filtered],
  );
  const optionalSkills = useMemo(
    () => filtered.filter((s) => s.source !== "project" && s.optional),
    [filtered],
  );
  const [showOptional, setShowOptional] = useState(false);

  const tree = useMemo(() => buildTree(requiredSkills), [requiredSkills]);
  const optionalTree = useMemo(() => buildTree(optionalSkills), [optionalSkills]);

  // Auto-expand all when filtering so matches are visible.
  const effectiveExpanded = useMemo(() => {
    if (!filterValue.trim()) return expanded;
    const all = new Set<string>();
    const walk = (n: TreeNode) => {
      if (n.path) all.add(n.path);
      n.children.forEach(walk);
    };
    walk(tree);
    return all;
  }, [expanded, filterValue, tree]);

  const toggleExpanded = (path: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });
  };

  const toggleBranch = (names: string[], enabled: boolean) => {
    for (const n of names) toggleSkill(n, enabled);
  };

  const expandAll = () => {
    const all = new Set<string>();
    const walk = (n: TreeNode) => {
      if (n.path) all.add(n.path);
      n.children.forEach(walk);
    };
    walk(tree);
    if (showOptional) walk(optionalTree);
    setExpanded(all);
  };
  const collapseAll = () => setExpanded(new Set());

  const rootChildren = sortedChildren(tree);
  const optionalRootChildren = sortedChildren(optionalTree);
  const hasBranches = rootChildren.some((c) => !(c.skill && c.children.size === 0))
    || (showOptional && optionalRootChildren.some((c) => !(c.skill && c.children.size === 0)));
  const showLocalSearch = externalFilter === undefined;
  const showToolbar = skills.length > 0 && (showLocalSearch || showLocalBodyToggle || hasBranches);

  return (
    <div>
      {showToolbar && (
      <div className="mb-3 flex items-center gap-2">
        {showLocalSearch && (
        <SearchInput
          className="min-w-0 flex-1"
          value={filter}
          onChange={setFilter}
          placeholder={text("Search skills...", "搜索技能...")}
        />
        )}
        {showLocalBodyToggle && (
        <HoverTip
          label={searchBody
            ? text("Searching name + description + body", "正在搜索名称、描述和正文")
            : text("Click to also search SKILL.md body", "点击后同时搜索 SKILL.md 正文")}
        >
          <Button
            type="button"
            variant="elevated"
            size={toolbarButtonSize}
            onClick={toggleSearchBody}
            aria-pressed={searchBody}
          >
            <TextSearch size={toolbarButtonSize === "default" ? 16 : 14} aria-hidden />
            {text("Search SKILL.md", "搜索 SKILL.md")}
          </Button>
        </HoverTip>
        )}
        {hasBranches && (
        <div className="ml-auto flex items-center gap-1">
          <HoverTip label={text("Expand all", "全部展开")}>
            <Button
              type="button"
              variant="ghost"
              size={toolbarIconSize}
              className="text-text-secondary"
              aria-label={text("Expand all", "全部展开")}
              onClick={expandAll}
            >
              <ChevronsUpDown aria-hidden />
            </Button>
          </HoverTip>
          <HoverTip label={text("Collapse all", "全部折叠")}>
            <Button
              type="button"
              variant="ghost"
              size={toolbarIconSize}
              className="text-text-secondary"
              aria-label={text("Collapse all", "全部折叠")}
              onClick={collapseAll}
            >
              <ChevronsDownUp aria-hidden />
            </Button>
          </HoverTip>
        </div>
        )}
      </div>
      )}
      {projectSkills.length > 0 && (
        <section className="mb-5" aria-label={text("Skills of this project", "这个项目的技能")}>
          <h2 className="mb-1 text-fs-xs font-medium text-text-secondary">
            {projectName
              ? text(`Skills of ${projectName}`, `${projectName} 的技能`)
              : text("Skills of this project", "这个项目的技能")}
          </h2>
          <p className="mb-2 text-fs-xs text-text-muted">
            {text(
              "Only this project's chats have these. Each is offered once you have read and trusted it.",
              "只有这个项目的对话可以使用。阅读并信任之后才会提供给对话。",
            )}
          </p>
          <div className="space-y-1">
            {projectSkills.map((s) => <SkillLeaf key={`${s.source}:${s.path}`} skill={s} depth={0} />)}
          </div>
        </section>
      )}
      <div className="space-y-1">
        {rootChildren.map((c) =>
          c.skill && c.children.size === 0 ? (
            <SkillLeaf key={c.path} skill={c.skill} depth={0} />
          ) : (
            <TreeBranch
              key={c.path}
              node={c}
              depth={0}
              expanded={effectiveExpanded}
              toggleExpanded={toggleExpanded}
              toggleBranch={toggleBranch}
            />
          )
        )}
      </div>
      {optionalSkills.length > 0 && (
        <div className="mt-5 border-t border-border pt-3">
          <button
            type="button"
            aria-expanded={showOptional}
            onClick={() => setShowOptional((v) => !v)}
            className="flex w-full items-center gap-2 text-fs-xs text-text-secondary hover:text-nav-color-hover select-none"
          >
            <ChevronRight size={14} aria-hidden className={cn("shrink-0 text-text-muted op-disclosure-chev", showOptional && "rotate-90")} />
            <span>{text("Optional", "可选")} ({optionalSkills.length})</span>
          </button>
          <MotionDrawer open={showOptional}>
            <div className="mt-2 space-y-1">
              {sortedChildren(optionalTree).map((c) =>
                c.skill && c.children.size === 0 ? (
                  <SkillLeaf key={c.path} skill={c.skill} depth={0} />
                ) : (
                  <TreeBranch
                    key={c.path}
                    node={c}
                    depth={0}
                    expanded={effectiveExpanded}
                    toggleExpanded={toggleExpanded}
                    toggleBranch={toggleBranch}
                  />
                )
              )}
            </div>
          </MotionDrawer>
        </div>
      )}
      {skills.length > 0 && filtered.length === 0 && (
        <ManageEmptyState
          compact
          icon={<SearchIcon size={20} />}
          title={text("No matching skills", "没有匹配的技能")}
          description={searchBody
            ? text("Try a different search.", "换个关键词试试。")
            : text("Try a different search, or turn on Search SKILL.md.", "换个关键词，或开启“搜索 SKILL.md”。")}
        />
      )}
      {skills.length === 0 && (
        <ManageEmptyState
          compact
          icon={<GraduationCapIcon size={20} />}
          title={text("No skills yet", "还没有技能")}
          description={text("Skills teach agents reusable procedures. Add one, or install from Discover.", "技能为 Agent 提供可复用的做法。可以添加技能，或在“发现”中安装。")}
          action={(onAddSkill || onOpenDiscover) ? (
            <>
              {onAddSkill && (
                <Button type="button" onClick={onAddSkill}>
                  {text("Add skill", "添加技能")}
                </Button>
              )}
              {onOpenDiscover && (
                <Button type="button" variant="elevated" onClick={onOpenDiscover}>
                  {text("Browse Discover", "浏览发现")}
                </Button>
              )}
            </>
          ) : undefined}
        />
      )}
    </div>
  );
}
