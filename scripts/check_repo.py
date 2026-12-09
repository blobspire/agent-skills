#!/usr/bin/env python3
"""Check that the repo's skills, plugin manifests, marketplace and skills.sh.json agree.

    python scripts/check_repo.py [REPO]              structure checks (default REPO: this checkout)
    python scripts/check_repo.py [REPO] --base REF   also require a version bump in every plugin changed since REF

Rules, so every installer finds the same skills:
- each plugins/<name>/ holds .claude-plugin/plugin.json (name == <name>, semver version, description) and
  skills/<name>/SKILL.md, whose frontmatter has name == <name> and a description (Agent Skills spec limits);
- except plugins/all/, the bundle: no skills of its own, and `dependencies` naming exactly every other plugin, so
  installing it installs everything and a new skill can't be left out of it;
- .claude-plugin/marketplace.json lists every plugin once, with source ./plugins/<name> and plugin.json's description;
- skills.sh.json lists ./plugins/<name>/skills for every skill plugin, and nothing else;
- the README gives every plugin's install id (<name>@<marketplace>);
- no caches or oversized files are tracked under plugins/.
Standard library only.
"""
from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
MAX_NAME, MAX_DESC = 64, 1024
MAX_FILE_BYTES = 1_000_000
JUNK = ("__pycache__", ".pyc", ".DS_Store", ".part.")
BUNDLE = "all"


def frontmatter(text: str) -> dict[str, str] | None:
    """The top-level keys of a SKILL.md's leading --- block, or None if it has none. Handles the YAML a SKILL.md
    uses: plain or quoted scalars, and `>` / `|` block scalars (folded or literal), with LF or CRLF line ends."""
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 3)
    if end < 0:
        return None
    lines = text[4:end].split("\n")
    out: dict[str, str] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.startswith((" ", "\t", "#")) or ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip()
        if v[:1] in (">", "|"):
            block = []
            while i < len(lines) and (not lines[i].strip() or lines[i].startswith((" ", "\t"))):
                block.append(lines[i].strip())
                i += 1
            v = " ".join(b for b in block if b) if v[0] == ">" else "\n".join(block).strip()
        elif len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


def is_git_repo(repo: Path) -> bool:
    try:
        top = subprocess.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], check=True,
                             capture_output=True, text=True).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    return Path(top).resolve() == repo.resolve()


def plugin_files(repo: Path, plugin: Path) -> list[Path]:
    """The files under `plugin` that would be published: in a git checkout, those tracked or not ignored; elsewhere
    (an exported copy), every file except what the repo's .gitignore names (simple name patterns only)."""
    if is_git_repo(repo):
        out = subprocess.run(["git", "-C", str(repo), "ls-files", "--cached", "--others", "--exclude-standard", "--",
                              str(plugin.relative_to(repo))], check=True, capture_output=True, text=True).stdout
        return [repo / line for line in out.splitlines() if line]
    gi = repo / ".gitignore"
    pats = [x.strip().rstrip("/") for x in gi.read_text().splitlines()] if gi.is_file() else []
    pats = [x for x in pats if x and not x.startswith(("#", "!"))]
    return [f for f in plugin.rglob("*")
            if not any(fnmatch.fnmatch(part, pat) for part in f.relative_to(repo).parts for pat in pats)]


def load_json(path: Path, problems: list[str]) -> dict | None:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        problems.append(f"{path}: missing")
    except json.JSONDecodeError as e:
        problems.append(f"{path}: not valid JSON ({e})")
    return None


def check(repo: Path) -> list[str]:
    P: list[str] = []
    plugins_dir = repo / "plugins"
    names = sorted(p.name for p in plugins_dir.iterdir() if p.is_dir()) if plugins_dir.is_dir() else []
    if not names:
        P.append("plugins/: no plugins")
    manifests: dict[str, dict] = {}
    skill_plugins = [n for n in names if n != BUNDLE]
    for n in names:
        if not NAME_RE.match(n) or len(n) > MAX_NAME:
            P.append(f"plugins/{n}: name must be lowercase words joined by single hyphens, at most {MAX_NAME} chars")
        pj = load_json(plugins_dir / n / ".claude-plugin" / "plugin.json", P)
        if pj is not None:
            manifests[n] = pj
            if pj.get("name") != n:
                P.append(f"plugins/{n}: plugin.json name is {pj.get('name')!r}, not {n!r}")
            if not SEMVER_RE.match(str(pj.get("version", ""))):
                P.append(f"plugins/{n}: plugin.json version {pj.get('version')!r} is not MAJOR.MINOR.PATCH")
            if not pj.get("description"):
                P.append(f"plugins/{n}: plugin.json has no description")
        skill = plugins_dir / n / "skills" / n / "SKILL.md"
        if n == BUNDLE:
            if (plugins_dir / n / "skills").exists():
                P.append(f"plugins/{n}: the bundle ships no skills of its own (it depends on the skill plugins)")
            deps = (pj or {}).get("dependencies")
            if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
                P.append(f"plugins/{n}: plugin.json needs \"dependencies\": a list of plugin names")
            else:
                for d in sorted(set(skill_plugins) - set(deps)):
                    P.append(f"plugins/{n}: dependencies leave out {d!r}")
                for d in sorted(set(deps) - set(skill_plugins)):
                    P.append(f"plugins/{n}: dependencies name {d!r}, which isn't a skill plugin here")
                if len(deps) != len(set(deps)):
                    P.append(f"plugins/{n}: dependencies list a plugin twice")
        elif not skill.is_file():
            P.append(f"plugins/{n}: missing skills/{n}/SKILL.md")
        else:
            fm = frontmatter(skill.read_text())
            if fm is None:
                P.append(f"plugins/{n}/skills/{n}/SKILL.md: no frontmatter block")
            else:
                if fm.get("name") != n:
                    P.append(f"plugins/{n}/skills/{n}/SKILL.md: frontmatter name is {fm.get('name')!r}, not {n!r}")
                d = fm.get("description", "")
                if not d:
                    P.append(f"plugins/{n}/skills/{n}/SKILL.md: no description")
                elif len(d) > MAX_DESC:
                    P.append(f"plugins/{n}/skills/{n}/SKILL.md: description is {len(d)} chars (max {MAX_DESC})")
        for f in plugin_files(repo, plugins_dir / n):
            rel = f.relative_to(repo)
            if any(j in str(rel) for j in JUNK):
                P.append(f"{rel}: cache or junk file")
            elif f.is_file() and f.stat().st_size > MAX_FILE_BYTES:
                P.append(f"{rel}: {f.stat().st_size} bytes (max {MAX_FILE_BYTES})")

    mk = load_json(repo / ".claude-plugin" / "marketplace.json", P)
    if mk is not None:
        entries = mk.get("plugins", [])
        listed = [e.get("name") for e in entries]
        for n in names:
            if listed.count(n) != 1:
                P.append(f"marketplace.json: plugin {n!r} listed {listed.count(n)} times (want 1)")
        for e in entries:
            n = e.get("name")
            if n not in names:
                P.append(f"marketplace.json: lists {n!r}, which has no plugins/{n}/")
                continue
            if e.get("source") != f"./plugins/{n}":
                P.append(f"marketplace.json: {n} source is {e.get('source')!r}, not './plugins/{n}'")
            if n in manifests and e.get("description") != manifests[n].get("description"):
                P.append(f"marketplace.json: {n} description differs from its plugin.json")

    sj = load_json(repo / "skills.sh.json", P)
    if sj is not None:
        paths = sj.get("paths", [])
        want = [f"./plugins/{n}/skills" for n in skill_plugins]
        for w in want:
            if w not in paths:
                P.append(f"skills.sh.json: missing {w!r}")
        for p in paths:
            if p not in want:
                P.append(f"skills.sh.json: {p!r} is not a plugin's skills folder")

    readme = repo / "README.md"
    text = readme.read_text() if readme.is_file() else ""
    market = (mk or {}).get("name", "")
    for n in names:
        if f"{n}@{market}" not in text:
            P.append(f"README.md: doesn't give the install id {n}@{market}")
    return P


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def semver(v) -> tuple[int, int, int] | None:
    return tuple(int(x) for x in str(v).split(".")) if SEMVER_RE.match(str(v)) else None


def check_bumps(repo: Path, base: str) -> list[str]:
    """Every plugin with files changed between `base` and HEAD (committed changes only) must raise its plugin.json
    version at HEAD: installed copies update only when the version changes, and a lower one never installs."""
    try:
        git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
        changed = git(repo, "diff", "--no-renames", "--name-only", f"{base}...HEAD").split()
    except subprocess.CalledProcessError as e:
        return [f"--base {base}: can't diff against it ({(e.stderr or '').strip() or 'unknown ref'}); "
                "is the history fetched (fetch-depth: 0)?"]
    P = []
    for n in sorted({c.split("/")[1] for c in changed if c.startswith("plugins/") and c.count("/") >= 2}):
        pj = f"plugins/{n}/.claude-plugin/plugin.json"
        try:
            new = json.loads(git(repo, "show", f"HEAD:{pj}")).get("version")
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            continue  # the plugin was removed, or its manifest is broken (check() reports that)
        try:
            old = json.loads(git(repo, "show", f"{base}:{pj}")).get("version")
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            continue  # a new plugin: nothing to bump from
        if old == new:
            P.append(f"plugins/{n}: files changed since {base} but version is still {new}; bump it in {pj}")
        elif semver(old) and semver(new) and semver(new) < semver(old):
            P.append(f"plugins/{n}: files changed since {base} but version {new} is not above {old}; bump it in {pj}")
    return P


def main(argv: list[str]) -> int:
    args = argv[1:]
    base = None
    if "--base" in args:
        i = args.index("--base")
        if i + 1 >= len(args):
            print("usage: check_repo.py [REPO] [--base REF]", file=sys.stderr)
            return 2
        base = args[i + 1]
        del args[i:i + 2]
    repo = Path(args[0]) if args else Path(__file__).resolve().parent.parent
    problems = check(repo) + (check_bumps(repo, base) if base else [])
    for p in problems:
        print("FAIL", p)
    print("OK" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
