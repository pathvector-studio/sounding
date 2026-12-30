#!/usr/bin/env python3
"""Pre-release preflight: the checks of RELEASING.md that a machine can decide, in one command.

  scripts/preflight.py                  # every check
  scripts/preflight.py version changelog  # only these checks
  scripts/preflight.py --list           # the checks and what each one decides

Nothing leaves the machine: no network (uv runs --offline), no LLM, no container is started, and the real
.env is never read (the compose check uses .env.example in a temporary directory). Exit 0 when every check
that ran passed, 1 when one failed (each failure says which check and why), 2 on bad arguments.

What it cannot decide (CI green on the release commit, the fresh-install smoke, the upgrade drill, the
release notes reading well) is listed at the end; see RELEASING.md section 2.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Files a public release must ship, non-empty.
REQUIRED_FILES = [
    "README.md",
    "LICENSE",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "CHANGELOG.md",
    "RELEASING.md",
    "THIRD_PARTY_NOTICES.md",
    "VERSION",
    ".env.example",
    "config/profile.example.yaml",
    "docker-compose.yml",
    "install.sh",
    "docs/operations.md",
    "docs/fresh-install-smoke.md",
    "docs/restore-upgrade-drill.md",
    "site/index.html",
    "site/en/index.html",
    "site/_redirects",
]
# Markdown whose relative links must point at files that exist.
LINKED_DOCS = ["*.md", "docs/*.md"]
INSTALL_REDIRECT = re.compile(
    r"^/install\.sh\s+https://github\.com/pathvector-studio/sounding/releases/latest/download/install\.sh\s+30[27]\s*$",
    re.M,
)
MANUAL = [
    "CI is green on the release commit (private-info, version, compose, backend, installer, audit-backend)",
    "fresh install on a throwaway instance: scripts/smoke-fresh-install.sh (docs/fresh-install-smoke.md)",
    "update from the previous tag and restore an old backup: scripts/drill-restore-upgrade.sh",
    "the CHANGELOG section reads as release notes",
]


class Failed(Exception):
    """A check failed; args[0] is the reason, details are extra lines."""

    def __init__(self, reason: str, details: list[str] | None = None) -> None:
        super().__init__(reason)
        self.details = details or []


def run(cmd: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None, timeout: int = 300) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
        )
    except FileNotFoundError:
        raise Failed(f"{cmd[0]} is not installed") from None
    except subprocess.TimeoutExpired:
        raise Failed(f"{' '.join(cmd[:3])} did not finish in {timeout}s") from None
    return p.returncode, (p.stdout + p.stderr).strip()


def lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


# --- checks: each returns a one-line summary or raises Failed --------------------------------------------


def check_docs() -> str:
    bad = []
    for rel in REQUIRED_FILES:
        path = ROOT / rel
        if not path.is_file():
            bad.append(f"{rel}: missing")
        elif not path.read_text(encoding="utf-8", errors="replace").strip():
            bad.append(f"{rel}: empty")
    license_file = ROOT / "LICENSE"
    if license_file.is_file() and "MIT License" not in license_file.read_text(encoding="utf-8", errors="replace"):
        bad.append("LICENSE: not the MIT License (AGENTS.md 4.2)")
    if bad:
        raise Failed(f"{len(bad)} required file(s) missing or wrong", bad)
    return f"{len(REQUIRED_FILES)} required files present"


LINK = re.compile(r"\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")


def check_links() -> str:
    bad, count = [], 0
    docs = sorted({p for pattern in LINKED_DOCS for p in ROOT.glob(pattern) if p.is_file()})
    for doc in docs:
        text = doc.read_text(encoding="utf-8", errors="replace")
        text = re.sub(r"```.*?```", "", text, flags=re.S)  # examples in code blocks are not links
        for target in LINK.findall(text):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("#"):
                continue  # URLs and in-page anchors
            count += 1
            path = target.split("#", 1)[0]
            if not (doc.parent / path).exists():
                bad.append(f"{doc.relative_to(ROOT)}: {target}")
    if bad:
        raise Failed(f"{len(bad)} relative link(s) point at nothing", bad)
    return f"{count} relative links in {len(docs)} documents resolve"


def check_version() -> str:
    code, out = run([sys.executable, str(ROOT / "scripts/version.py"), "check"])
    if code:
        raise Failed("a copy of the version differs from VERSION (scripts/version.py check)", lines(out))
    return f"VERSION {read_version()} matches backend/pyproject.toml and backend/uv.lock"


def read_version() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def check_changelog() -> str:
    path = ROOT / "CHANGELOG.md"
    if not path.is_file():
        raise Failed("CHANGELOG.md is missing")
    text = path.read_text(encoding="utf-8")
    headings = re.findall(r"(?m)^## \[([^\]]+)\](.*)$", text)
    names = [h[0] for h in headings]
    version = read_version()
    bad = []
    if "Unreleased" not in names:
        bad.append("no '## [Unreleased]' section (RELEASING.md#changelog)")
    elif names[0] != "Unreleased":
        bad.append(f"'## [Unreleased]' must be the first section, found '## [{names[0]}]' above it")
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        bad.append(f"sections appear more than once: {', '.join(dupes)}")
    released = dict(headings)
    if version not in released:
        bad.append(f"no '## [{version}] - YYYY-MM-DD' section for VERSION {version}")
    elif not re.fullmatch(r" - \d{4}-\d{2}-\d{2}\s*", released[version]):
        bad.append(f"'## [{version}]' has no date ('## [{version}] - YYYY-MM-DD')")
    if bad:
        raise Failed("CHANGELOG.md is not ready", bad)
    unreleased = re.search(r"(?ms)^## \[Unreleased\]\s*$(.*?)(?=^## \[|\Z)", text)
    entries = len(re.findall(r"(?m)^- ", unreleased.group(1))) if unreleased else 0
    return f"[Unreleased] has {entries} entr{'y' if entries == 1 else 'ies'}; [{version}] has its dated section"


COMPOSE_VAR = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(:?[?\-+])?")


def check_env_example() -> str:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    compose = re.sub(r"\$\$", "", compose)  # $${X} is the container's variable, not compose's
    keys = set(re.findall(r"(?m)^([A-Z_][A-Z0-9_]*)=", (ROOT / ".env.example").read_text(encoding="utf-8")))
    required = sorted({name for name, op in COMPOSE_VAR.findall(compose) if op in (":?", "?")})
    missing = [f"{name}: required by docker-compose.yml, not in .env.example" for name in required if name not in keys]
    if missing:
        raise Failed("docker-compose.yml needs keys that .env.example does not have", missing)
    return f"the {len(required)} keys docker-compose.yml requires are all in .env.example"


def check_compose() -> str:
    # In a temporary directory with .env.example as .env, so the real .env is never read (CI does the same).
    with tempfile.TemporaryDirectory(prefix="sounding-preflight-") as tmp:
        shutil.copy(ROOT / "docker-compose.yml", Path(tmp) / "docker-compose.yml")
        shutil.copy(ROOT / ".env.example", Path(tmp) / ".env")
        env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
        code, out = run(
            ["docker", "compose", "--project-directory", tmp, "-f", f"{tmp}/docker-compose.yml", "config", "-q"],
            cwd=Path(tmp),
            env=env,
            timeout=60,
        )
    if code:
        raise Failed("docker compose config rejects docker-compose.yml with .env.example", lines(out))
    return "docker compose config accepts docker-compose.yml with .env.example"


def check_private_info() -> str:
    code, out = run([sys.executable, str(ROOT / "scripts/check-private-info.py")])
    if code:
        raise Failed("local details or secret-shaped values in tracked files (scripts/check-private-info.py)", lines(out))
    return "no local details or secret-shaped values in tracked files"


def check_licenses() -> str:
    # The production dependencies of uv.lock in a throwaway environment, as in the audit workflow, offline.
    with tempfile.TemporaryDirectory(prefix="sounding-preflight-") as tmp:
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": f"{tmp}/venv"}
        env.pop("VIRTUAL_ENV", None)
        project = str(ROOT / "backend")
        sync = ["uv", "sync", "--project", project, "--frozen", "--no-dev", "--no-install-project", "--offline", "-q"]
        code, out = run(sync, env=env)
        if code:
            raise Failed(
                "could not install the production dependencies offline (run `cd backend && uv sync --frozen` once)",
                lines(out),
            )
        script = str(ROOT / "scripts/check-licenses.py")
        code, out = run(["uv", "run", "--project", project, "--no-sync", "python", script, "python"], env=env)
    if code:
        raise Failed("a production dependency has a license Sounding does not ship (AGENTS.md 4.2)", lines(out))
    return out.splitlines()[-1].strip(" ✓") if out else "licenses checked"


def check_site() -> str:
    path = ROOT / "site/_redirects"
    if not path.is_file() or not INSTALL_REDIRECT.search(path.read_text(encoding="utf-8")):
        raise Failed("site/_redirects does not send /install.sh to the latest Release's install.sh (RELEASING.md)")
    return "/install.sh goes to the latest Release's install.sh"


def check_git() -> str:
    code, out = run(["git", "status", "--porcelain", "--untracked-files=normal"])
    if code:
        raise Failed("git status failed", lines(out))
    if out:
        raise Failed("the working tree has uncommitted changes (preflight checks a commit)", lines(out))
    _, head = run(["git", "rev-parse", "--short", "HEAD"])
    return f"working tree clean at {head}"


CHECKS: dict[str, tuple[str, Callable[[], str]]] = {
    "docs": ("required documents and files exist, LICENSE is MIT", check_docs),
    "links": ("relative links in *.md and docs/*.md resolve", check_links),
    "version": ("every copy of the version matches VERSION", check_version),
    "changelog": ("[Unreleased] first, a dated section for VERSION, no duplicates", check_changelog),
    "env-example": ("keys docker-compose.yml requires are in .env.example", check_env_example),
    "compose": ("docker compose config accepts the file with .env.example (needs docker)", check_compose),
    "private-info": ("scripts/check-private-info.py on tracked files", check_private_info),
    "licenses": ("production dependency licenses, offline (needs uv and its cache)", check_licenses),
    "site": ("site/_redirects sends /install.sh to the latest Release", check_site),
    "git": ("the working tree is clean", check_git),
}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Pre-release preflight (RELEASING.md).")
    ap.add_argument("checks", nargs="*", metavar="CHECK", help="run only these (default: all)")
    ap.add_argument("--list", action="store_true", help="list the checks and exit")
    args = ap.parse_args(argv)
    if args.list:
        for name, (desc, _) in CHECKS.items():
            print(f"{name:13} {desc}")
        return 0
    unknown = [c for c in args.checks if c not in CHECKS]
    if unknown:
        print(f"unknown check: {', '.join(unknown)} (choose from {', '.join(CHECKS)})", file=sys.stderr)
        return 2
    selected = args.checks or list(CHECKS)

    failed = []
    for name in selected:
        try:
            summary = CHECKS[name][1]()
        except Failed as e:
            failed.append(name)
            print(f"✗ {name}: {e}", flush=True)
            for detail in e.details:
                print(f"    {detail}", flush=True)
        else:
            print(f"✓ {name}: {summary}", flush=True)

    not_run = [n for n in CHECKS if n not in selected]
    print()
    print(f"preflight: {len(selected) - len(failed)} passed, {len(failed)} failed", end="")
    print(f", not run: {', '.join(not_run)}" if not_run else "")
    if failed:
        print(f"FAILED: {', '.join(failed)}")
    print("\nStill to confirm by hand (RELEASING.md section 2):")
    for item in MANUAL:
        print(f"  - {item}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
