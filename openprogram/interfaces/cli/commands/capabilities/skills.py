"""``openprogram skills`` handlers."""
from __future__ import annotations

import os
import sys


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
        print("(no matches)")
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
        print(f"Error: {name} not found in {src}", file=sys.stderr)
        return 1
    print(f"Installed: {result}")
    return 0


def _cmd_skills_update(all_flag: bool, name: str | None) -> int:
    """Re-pull outdated remote-cache skills.

    Without ``--all`` a name argument is required. With ``--all`` we
    walk every previously-registered discovery source and re-pull any
    skills whose local SKILL.md hash drifted from upstream.
    """
    from openprogram.extensions.skills.discovery import diff, install_one
    from openprogram.extensions.skills.loader import list_skills
    from openprogram.interfaces.server.routes.catalog.skills import _load_discovery_sources, DEFAULT_DISCOVERY_SUGGESTIONS

    if not all_flag and not name:
        print("Error: pass --all or a skill name", file=sys.stderr)
        return 2

    if name and not all_flag:
        # Single-skill update: find which source it came from by slug
        # prefix (the namespace) then install_one re-pulls.
        installed = next((s for s in list_skills() if s.name == name), None)
        if installed is None:
            print(f"Error: skill not installed: {name}", file=sys.stderr)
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
                    print(f"Updated: {r}")
                    return 0
            except Exception:
                continue
        print(f"Error: could not resolve upstream for {name}", file=sys.stderr)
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
            print(f"  [{url}] diff failed: {e}", file=sys.stderr)
            continue
        outdated = d.get("outdated", [])
        if not outdated:
            continue
        print(f"  [{url}] {len(outdated)} outdated")
        for full_name in outdated:
            short = full_name.split("/", 1)[-1] if "/" in full_name else full_name
            try:
                r = install_one(url, short, namespace=slug)
                if r:
                    print(f"    updated: {r}")
                    total += 1
            except Exception as e:
                print(f"    fail {full_name}: {e}", file=sys.stderr)
    print(f"\nUpdated {total} skill(s)")
    return 0


def _listed_here(name: str):
    """The skill ``openprogram skills list`` shows under ``name`` in this
    folder; the one that may be opened when two sources have the name."""
    from openprogram.extensions.skills.loader import all_skills

    found = [s for s in all_skills(os.getcwd()) if s.name == name]
    return next((s for s in reversed(found) if s.trusted), found[-1] if found else None)


def _cmd_skills_trust(name: str) -> int:
    """Show a project's skill and trust it when the person at the terminal
    says so. There is no flag that answers for them: a skill is trusted by
    a person who was shown its text."""
    from dataclasses import replace

    from openprogram.extensions.skills.loader import all_skills, text_sha256
    from openprogram.extensions.skills.tool import _read_skill_text
    from openprogram.extensions.skills.trust import trust

    s = next((s for s in reversed(all_skills(os.getcwd())) if s.name == name and not s.trusted), None)
    if s is None:
        known = _listed_here(name)
        if known is None:
            print(f"Error: skill not found: {name}", file=sys.stderr)
            return 1
        print(f"Already trusted: {name}")
        return 0
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Error: trusting a skill needs a person at a terminal", file=sys.stderr)
        return 2
    text = _read_skill_text(s)
    # Raw control characters could hide or rewrite lines of what is shown.
    print("".join(c if c.isprintable() or c in "\n\t" else "\ufffd" for c in text))
    print(f"\n{s.path}\nEvery conversation of this project may then follow these instructions.")
    try:
        answer = input(f"Trust {name}? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer not in ("y", "yes"):
        print("Not trusted.")
        return 1
    trust(replace(s, sha256=text_sha256(text)))
    print(f"Trusted: {name}")
    return 0


def _cmd_skills_remove(name: str) -> int:
    """Delete an installed skill — only allowed for project/user/remote-cache
    sources (plugin-provided skills are read-only)."""
    from openprogram.extensions.skills.loader import delete_files
    from openprogram.extensions.skills.trust import withdraw

    s = _listed_here(name)
    if s is None:
        print(f"Error: skill not found: {name}", file=sys.stderr)
        return 1
    if s.source not in ("project", "user", "remote-cache"):
        print(f"Error: cannot remove skill from source {s.source!r}", file=sys.stderr)
        return 1
    skill_dir = os.path.dirname(s.path)
    if s.source == "user" and s.path_segments[0] == "routines":
        from openprogram.extensions.skills.routines import end_schedule

        end_schedule(s.leaf)
    delete_files(s)
    withdraw(s)
    print(f"Removed: {name}  ({skill_dir})")
    return 0


def _cmd_skills_list(override_dirs, as_json: bool) -> int:
    """Print the skills the runtime discovers.

    Without ``--dir`` that is every source (builtin / remote-cache /
    plugin / user / project), the project being the folder this command runs
    in; a skill that is not trusted yet is marked. With ``--dir`` it is exactly
    the directories named, read by the same loader so the rows mean the
    same thing either way."""
    from openprogram.extensions.skills.loader import all_skills, load_skills, merged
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
        print("(no skills discovered)")
        return 0
    # Group by source.
    by_source: dict[str, list] = {}
    for s in skills:
        by_source.setdefault(s.source, []).append(s)
    print(f"Discovered {len(skills)} skill(s) across {len(by_source)} source(s):\n")
    for source in sorted(by_source):
        rows = by_source[source]
        print(f"  [{source}] {len(rows)} skill(s)")
        for s in rows:
            desc = (s.description or "").strip().replace("\n", " ")
            if len(desc) > 70:
                desc = desc[:67] + "…"
            print(f"    {s.name:40s} {'' if s.trusted else '(not trusted) '}{desc}")
        print()
    if waiting := [s.name for s in skills if not s.trusted]:
        print(f"{len(waiting)} skill(s) are offered to no conversation until you trust them: "
              "openprogram skills trust <name>")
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
            print(f"[warn] skill dir does not exist: {root}")
            continue
        top = deep_directory(root)  # as the loader walks it, past MAX_PATH too
        found = sorted(root / _Path(folder).relative_to(top) / "SKILL.md"
                       for folder, holds_skill in walk_skill_files(top) if holds_skill)
        for entry in sorted(root.iterdir()):
            if entry.is_dir() and not any(
                p.is_relative_to(entry) for p in found
            ):
                issues.append(f"{entry}: missing SKILL.md")
        for skill_md in found:
            if not os.path.isfile(filesystem_path(skill_md)):
                continue
            count += 1
            try:
                text = read_text(skill_md)
            except (OSError, UnicodeError) as e:
                issues.append(f"{skill_md}: cannot read ({e})")
                continue
            fm, _body = parse_frontmatter(text)
            if not fm:
                issues.append(f"{skill_md}: no YAML front matter (--- ... --- block)")
                continue
            name = str(fm.get("name") or "").strip()
            description = str(fm.get("description") or "").strip()
            if not name:
                issues.append(f"{skill_md}: front matter missing `name`")
            if not description:
                issues.append(f"{skill_md}: front matter missing `description`")
            if not name:
                continue
            key = skill_md.parent.relative_to(root).as_posix()
            if key == ".":
                key = name
            if key in winner:
                prev_source, prev_path = winner[key]
                shadowed.append(
                    f"{key!r}: [{source}] {skill_md} overrides "
                    f"[{prev_source}] {prev_path}"
                )
            winner[key] = (source, str(skill_md))

    if shadowed:
        print(f"{len(shadowed)} skill(s) shadowed by a higher-priority source:")
        for line in shadowed:
            print(f"  - {line}")
        print()
    if not issues:
        print(f"All skill dirs OK ({count} SKILL.md discovered, "
              f"{len(winner)} distinct skill(s)).")
        return 0
    print(f"Found {len(issues)} issue(s):")
    for issue in issues:
        print(f"  - {issue}")
    return 1

