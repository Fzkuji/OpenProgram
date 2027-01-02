"""``openprogram skills`` handlers."""
from __future__ import annotations

import os
import sys

from openprogram.host._platform.language import tr


# ---------------------------------------------------------------------------
# Registry-driven verbs: search / install / update / remove
# ---------------------------------------------------------------------------
# These talk to ``openprogram.extensions.skills`` (the new hierarchical loader and
# ClawHub-aware discovery) directly, no web server needed.


def _cmd_skills_search(query: str, source: str | None = None, limit: int = 20) -> int:
    """Search for skills. Default source = ClawHub registry; ``--source`` can
    point at any URL the discovery module recognises (github://, https://github.com/...,
    JSON index URL, clawhub://, https://clawhub.ai/skills/<slug>)."""
    from openprogram.extensions.skills.discovery import browse

    url = source or "clawhub://"
    if url == "clawhub://" and query.strip():
        # ClawHub has a real /api/v1/search endpoint — use the
        # ``clawhub://?q=...`` form via _browse_clawhub by passing a
        # synthetic URL. Simpler: call browse with clawhub:// then
        # filter locally on description, because browse() returns
        # the trending list. To use real registry search we'd need to
        # extend the URL grammar — keep it simple, use substring filter.
        entries = browse(url)
        q = query.lower()
        entries = [
            e for e in entries
            if q in e["name"].lower() or q in (e.get("description") or "").lower()
        ][:limit]
    else:
        entries = browse(url)[:limit]

    if not entries:
        print(tr("(no matches)", "（没有匹配项）"))
        return 0
    for e in entries:
        name = e["name"]
        desc = (e.get("description") or "").strip().replace("\n", " ")
        if len(desc) > 80:
            desc = desc[:77] + "…"
        print(f"  {name:30s} {desc}")
    return 0


def _cmd_skills_install(spec: str, source: str | None = None) -> int:
    """Install a single skill. ``spec`` is the skill slug — interpreted
    relative to ``source`` (default ClawHub).

    Examples::

        openprogram skills install weather
        openprogram skills install pdf --source https://github.com/anthropics/skills/tree/main/skills
        openprogram skills install clawhub:weather   # explicit prefix form
    """
    from openprogram.extensions.skills.discovery import install_one

    src = source
    name = spec
    if ":" in spec and src is None:
        prefix, _, slug = spec.partition(":")
        if prefix == "clawhub":
            src, name = "clawhub://", slug
        elif prefix == "github" and slug:
            src, name = "github://" + slug, slug
    if src is None:
        src = "clawhub://"
    result = install_one(src, name)
    if result is None:
        print(tr(f"Error: {name} not found in {src}", f"错误：{src} 中没有 {name}"), file=sys.stderr)
        return 1
    print(tr(f"Installed: {result}", f"已安装：{result}"))
    _tell_waiting(result)
    return 0


def _tell_waiting(name: str) -> None:
    """Say so when the skill just installed or updated waits for trust."""
    from openprogram.extensions.skills.loader import all_skills

    if found := _found_in(next((s for s in all_skills() if s.name == name and s.source == "remote-cache"), None)):
        print(found)
        print(tr(f"It is offered to no conversation until you trust it: openprogram skills trust {name}",
                 f"在你信任之前，它不会提供给任何对话：openprogram skills trust {name}"))


def _found_in(skill) -> str:
    """What the check of a skill's files found while it waits for trust, "" for nothing."""
    from openprogram.extensions.skills.trust import held
    from openprogram.host._platform.language import said
    from openprogram.state.safeguards.skill_scanner import found_text

    found = held(skill) if skill is not None else ()
    return tr("The check of its files found: ", "检查其文件时发现：") + said(found_text(found)) if found else ""


def _cmd_skills_update(all_flag: bool, name: str | None) -> int:
    """Re-pull outdated remote-cache skills.

    Without ``--all`` a name argument is required. With ``--all`` we
    walk every previously-registered discovery source and re-pull any
    skills whose local SKILL.md hash drifted from upstream.
    """
    from openprogram.extensions.skills.discovery import diff, install_one
    from openprogram.extensions.skills.loader import all_skills
    from openprogram.interfaces.server.routes.catalog.skills import _load_discovery_sources, DEFAULT_DISCOVERY_SUGGESTIONS

    if not all_flag and not name:
        print(tr("Error: pass --all or a skill name", "错误：请提供 --all 或技能名称"), file=sys.stderr)
        return 2

    if name and not all_flag:
        # Single-skill update: find which source it came from by slug
        # prefix (the namespace) then install_one re-pulls.
        installed = next((s for s in all_skills() if s.name == name), None)
        if installed is None:
            print(tr(f"Error: skill not installed: {name}", f"错误：没有安装技能 {name}"), file=sys.stderr)
            return 1
        namespace = installed.path_segments[0] if "/" in installed.name else None
        # Find the source whose slug matches this namespace.
        sources = [s["url"] for s in DEFAULT_DISCOVERY_SUGGESTIONS
                   if s.get("slug") == namespace]
        sources += _load_discovery_sources()
        for src in sources:
            short = name.split("/", 1)[-1] if "/" in name else name
            try:
                r = install_one(src, short)
                if r:
                    print(tr(f"Updated: {r}", f"已更新：{r}"))
                    _tell_waiting(r)
                    return 0
            except Exception:
                continue
        print(tr(f"Error: could not resolve upstream for {name}", f"错误：找不到 {name} 的上游来源"), file=sys.stderr)
        return 1

    # --all: walk every source, find outdated, re-install each.
    sources: list[tuple[str, str | None]] = [
        (s["url"], s.get("slug")) for s in DEFAULT_DISCOVERY_SUGGESTIONS
    ]
    for url in _load_discovery_sources():
        if not any(u == url for u, _ in sources):
            sources.append((url, None))

    total = 0
    for url, slug in sources:
        try:
            d = diff(url, namespace=slug)
        except Exception as e:
            print(tr(f"  [{url}] diff failed: {e}", f"  [{url}] 比较失败：{e}"), file=sys.stderr)
            continue
        outdated = d.get("outdated", [])
        if not outdated:
            continue
        print(tr(f"  [{url}] {len(outdated)} outdated", f"  [{url}] {len(outdated)} 个已过期"))
        for full_name in outdated:
            short = full_name.split("/", 1)[-1] if "/" in full_name else full_name
            try:
                r = install_one(url, short, namespace=slug)
                if r:
                    print(tr(f"    updated: {r}", f"    已更新：{r}"))
                    _tell_waiting(r)
                    total += 1
            except Exception as e:
                print(tr(f"    fail {full_name}: {e}", f"    失败 {full_name}：{e}"), file=sys.stderr)
    print(tr(f"\nUpdated {total} skill(s)", f"\n已更新 {total} 个技能"))
    return 0


def _listed_here(name: str):
    """The skill ``openprogram skills list`` shows under ``name`` in this
    folder; the one that may be opened when two sources have the name."""
    from openprogram.extensions.skills.loader import all_skills

    found = [s for s in all_skills(os.getcwd()) if s.name == name]
    return next((s for s in reversed(found) if s.trusted), found[-1] if found else None)


def _cmd_skills_trust(name: str) -> int:
    """Show a skill that waits for trust, and trust it when the person at the
    terminal says so."""
    from dataclasses import replace

    from openprogram.extensions.skills.loader import all_skills, text_sha256
    from openprogram.extensions.skills.tool import _read_skill_text
    from openprogram.extensions.skills.trust import problem, trust
    from openprogram.host._platform.language import said
    from openprogram.interfaces.cli.commands._trust import person_trusts

    s = next((s for s in reversed(all_skills(os.getcwd())) if s.name == name and not s.trusted), None)
    if s is None:
        known = _listed_here(name)
        if known is None:
            print(tr(f"Error: skill not found: {name}", f"错误：找不到技能 {name}"), file=sys.stderr)
            return 1
        print(tr(f"Already trusted: {name}", f"已经信任：{name}"))
        return 0
    if why := problem(s):
        print(tr(f"Error: {said(why)}", f"错误：{said(why)}"), file=sys.stderr)
        return 1
    text = _read_skill_text(s)
    if found := _found_in(s):
        print(found)
    if refused := person_trusts(name, s.path, text):
        return refused
    trust(replace(s, sha256=text_sha256(text)))
    print(tr(f"Trusted: {name}", f"已信任：{name}"))
    return 0


def _cmd_skills_remove(name: str) -> int:
    """Delete an installed skill — only allowed for project/user/remote-cache
    sources (plugin-provided skills are read-only)."""
    from openprogram.extensions.skills.loader import delete_files
    from openprogram.extensions.skills.trust import forget

    s = _listed_here(name)
    if s is None:
        print(tr(f"Error: skill not found: {name}", f"错误：找不到技能 {name}"), file=sys.stderr)
        return 1
    if s.source not in ("project", "user", "remote-cache"):
        print(tr(f"Error: cannot remove skill from source {s.source!r}", f"错误：不能移除来源为 {s.source!r} 的技能"), file=sys.stderr)
        return 1
    skill_dir = os.path.dirname(s.path)
    if s.source == "user" and s.path_segments[0] == "routines":
        from openprogram.extensions.skills.routines import end_schedule

        end_schedule(s.leaf)
    delete_files(s)
    forget(s)
    print(tr(f"Removed: {name}  ({skill_dir})", f"已移除：{name}（{skill_dir}）"))
    return 0


def _cmd_skills_list(override_dirs, as_json: bool) -> int:
    """Print the skills the runtime discovers.

    Without ``--dir`` that is every source (builtin / remote-cache / plugin /
    another OpenProgram's Library / user / project), the project being the folder this command runs
    in; a skill that is not trusted yet is marked. With ``--dir`` it is exactly
    the directories named, read by the same loader so the rows mean the
    same thing either way."""
    from openprogram.extensions.skills.loader import all_skills, load_skills, merged
    from openprogram.extensions.skills.trust import problem
    from openprogram.host._platform.language import said
    if override_dirs:
        skills = load_skills(override_dirs)
    else:
        found = all_skills(os.getcwd())
        skills = merged(s for s in found if s.trusted) + merged(s for s in found if not s.trusted)

    if as_json:
        import json as _json
        print(_json.dumps([{
            "name": s.name,
            "description": s.description,
            "category": s.category,
            "source": s.source,
            "path": s.path,
            "version": s.version,
            "trusted": s.trusted,
        } for s in skills], indent=2))
        return 0

    if not skills:
        print(tr("(no skills discovered)", "（没有发现技能）"))
        return 0
    # Group by source.
    by_source: dict[str, list] = {}
    for s in skills:
        by_source.setdefault(s.source, []).append(s)
    print(tr(f"Discovered {len(skills)} skill(s) across {len(by_source)} source(s):\n",
             f"发现 {len(skills)} 个技能，来自 {len(by_source)} 个来源：\n"))
    for source in sorted(by_source):
        rows = by_source[source]
        print(tr(f"  [{source}] {len(rows)} skill(s)", f"  [{source}] {len(rows)} 个技能"))
        for s in rows:
            desc = (s.description or "").strip().replace("\n", " ")
            if len(desc) > 70:
                desc = desc[:67] + "…"
            print(f"    {s.name:40s} {'' if s.trusted else tr('(not trusted) ', '（未信任）')}{desc}")
        print()
    if why := next(filter(None, map(problem, (s for s in skills if not s.trusted))), ""):
        print(said(why))
    elif waiting := [s.name for s in skills if not s.trusted]:
        print(tr(f"{len(waiting)} skill(s) are offered to no conversation until you trust them: "
                 "openprogram skills trust <name>",
                 f"{len(waiting)} 个技能在你信任之前不会提供给任何对话：openprogram skills trust <名称>"))
    return 0


def _cmd_skills_doctor(override_dirs) -> int:
    """Scan skill dirs for broken SKILL.md files and shadowed names.

    Reads the same roots the loader reads — its sources, or
    exactly the ``--dir`` list when given — and walks them the same way,
    recursively, so a namespace directory holding nested skills
    (``anthropic-skills/docx/SKILL.md``) is not mistaken for a broken one.

    A name that appears in two sources is the override rule working, so it
    is reported as shadowing rather than counted as a problem. Within one
    source a name cannot repeat: it is the directory path."""
    from pathlib import Path as _Path

    from openprogram.host._platform.filesystem import deep_directory, filesystem_path
    from openprogram.state.files.frontmatter import parse_frontmatter
    from openprogram.state.files.text_encoding import read_text
    from openprogram.extensions.skills.loader import _source_dirs, walk_skill_files

    if override_dirs:
        roots = [("explicit", _Path(d)) for d in override_dirs]
    else:
        roots = list(_source_dirs(os.getcwd()))
    issues: list[str] = []
    shadowed: list[str] = []
    # name -> (source, path) of the last source that defined it; the loader
    # walks sources low to high, so the last one is the one that wins.
    winner: dict[str, tuple[str, str]] = {}
    count = 0

    for source, root in roots:
        if not root.is_dir():
            print(tr(f"[warn] skill dir does not exist: {root}", f"[警告] 技能目录不存在：{root}"))
            continue
        top = deep_directory(root)  # as the loader walks it, past MAX_PATH too
        found = sorted(root / _Path(folder).relative_to(top) / "SKILL.md"
                       for folder, holds_skill in walk_skill_files(top) if holds_skill)
        for entry in sorted(root.iterdir()):
            if entry.is_dir() and not any(
                p.is_relative_to(entry) for p in found
            ):
                issues.append(tr(f"{entry}: missing SKILL.md", f"{entry}：缺少 SKILL.md"))
        for skill_md in found:
            if not os.path.isfile(filesystem_path(skill_md)):
                continue
            count += 1
            try:
                text = read_text(skill_md)
            except (OSError, UnicodeError) as e:
                issues.append(tr(f"{skill_md}: cannot read ({e})", f"{skill_md}：无法读取（{e}）"))
                continue
            fm, _body = parse_frontmatter(text)
            if not fm:
                issues.append(tr(f"{skill_md}: no YAML front matter (--- ... --- block)",
                                 f"{skill_md}：没有 YAML front matter（--- ... --- 块）"))
                continue
            name = str(fm.get("name") or "").strip()
            description = str(fm.get("description") or "").strip()
            if not name:
                issues.append(tr(f"{skill_md}: front matter missing `name`", f"{skill_md}：front matter 缺少 `name`"))
            if not description:
                issues.append(tr(f"{skill_md}: front matter missing `description`", f"{skill_md}：front matter 缺少 `description`"))
            if not name:
                continue
            key = skill_md.parent.relative_to(root).as_posix()
            if key == ".":
                key = name
            if key in winner:
                prev_source, prev_path = winner[key]
                shadowed.append(tr(
                    f"{key!r}: [{source}] {skill_md} overrides "
                    f"[{prev_source}] {prev_path}",
                    f"{key!r}：[{source}] {skill_md} 覆盖了 [{prev_source}] {prev_path}",
                ))
            winner[key] = (source, str(skill_md))

    if shadowed:
        print(tr(f"{len(shadowed)} skill(s) shadowed by a higher-priority source:", f"{len(shadowed)} 个技能被优先级更高的来源覆盖："))
        for line in shadowed:
            print(f"  - {line}")
        print()
    if not issues:
        print(tr(f"All skill dirs OK ({count} SKILL.md discovered, "
                 f"{len(winner)} distinct skill(s)).",
                 f"所有技能目录正常（发现 {count} 个 SKILL.md，共 {len(winner)} 个不同的技能）。"))
        return 0
    print(tr(f"Found {len(issues)} issue(s):", f"发现 {len(issues)} 个问题："))
    for issue in issues:
        print(f"  - {issue}")
    return 1

