"""scripts/preflight.py: passes on a copy of this repository, and fails, naming the check and the reason,
when an input is broken on purpose."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Preflight Test",
    "GIT_AUTHOR_EMAIL": "preflight@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "Preflight Test",
    "GIT_COMMITTER_EMAIL": "preflight@users.noreply.github.com",
}


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    """The tracked files of this checkout (as in the working tree), without its history or untracked files."""
    dest = tmp_path_factory.mktemp("preflight-template") / "repo"
    for rel in git(REPO, "ls-files", "-z").split("\0"):
        if rel and (REPO / rel).is_file():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / rel, dest / rel)
    # This test runs while the script is being developed too, before it is tracked.
    (dest / "scripts").mkdir(exist_ok=True)
    shutil.copy2(REPO / "scripts/preflight.py", dest / "scripts/preflight.py")
    return dest


@pytest.fixture
def repo(template, tmp_path) -> Path:
    dest = tmp_path / "repo"
    shutil.copytree(template, dest)
    git(dest, "init", "-q", "-b", "main")
    commit(dest)
    return dest


def commit(repo: Path) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-verify", "-m", "snapshot")


def preflight(repo: Path, *checks: str) -> tuple[int, str]:
    p = subprocess.run(
        [sys.executable, str(repo / "scripts/preflight.py"), *checks],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=600,
    )
    return p.returncode, p.stdout + p.stderr


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{old!r} not in {path}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_every_check_passes_on_this_repository(repo):
    code, out = preflight(repo)
    assert code == 0, out
    for name in ("docs", "links", "version", "changelog", "env-example", "compose", "private-info", "licenses",
                 "site", "git"):
        assert f"✓ {name}:" in out, out
    assert "preflight: 10 passed, 0 failed" in out
    assert "Still to confirm by hand" in out


def test_version_copy_out_of_step(repo):
    edit(repo / "backend/pyproject.toml", f'version = "{(repo / "VERSION").read_text().strip()}"', 'version = "9.9.9"')
    commit(repo)
    code, out = preflight(repo, "version", "docs")
    assert code == 1
    assert "✗ version:" in out and "backend/pyproject.toml: 9.9.9" in out, out
    assert "✓ docs:" in out
    assert "FAILED: version" in out


def test_version_without_its_changelog_section(repo):
    (repo / "VERSION").write_text("9.9.9\n")
    commit(repo)
    code, out = preflight(repo, "changelog")
    assert code == 1
    assert "✗ changelog:" in out and "no '## [9.9.9] - YYYY-MM-DD' section" in out, out


def test_changelog_without_unreleased(repo):
    edit(repo / "CHANGELOG.md", "## [Unreleased]", "## Unreleased changes")
    commit(repo)
    code, out = preflight(repo, "changelog")
    assert code == 1
    assert "no '## [Unreleased]' section" in out, out


def test_missing_required_document(repo):
    (repo / "SECURITY.md").unlink()
    (repo / "docs/operations.md").write_text("\n")
    commit(repo)
    code, out = preflight(repo, "docs")
    assert code == 1
    assert "SECURITY.md: missing" in out and "docs/operations.md: empty" in out, out


def test_broken_relative_link(repo):
    with (repo / "README.md").open("a", encoding="utf-8") as f:
        f.write("\nSee [the guide](docs/no-such-guide.md#start).\n")
    commit(repo)
    code, out = preflight(repo, "links")
    assert code == 1
    assert "README.md: docs/no-such-guide.md#start" in out, out


def test_compose_key_missing_from_env_example(repo):
    edit(repo / ".env.example", "\nPOSTGRES_DB=", "\n# POSTGRES_DB=")
    commit(repo)
    code, out = preflight(repo, "env-example", "compose")
    assert code == 1
    assert "✗ env-example:" in out and "POSTGRES_DB: required by docker-compose.yml" in out, out
    assert "✗ compose:" in out, out


def test_invalid_compose_file(repo):
    edit(repo / "docker-compose.yml", "    restart: unless-stopped\n", "    restart: unless-stopped\n    not_a_compose_key: 1\n")
    commit(repo)
    code, out = preflight(repo, "compose")
    assert code == 1
    assert "✗ compose: docker compose config rejects" in out and "not_a_compose_key" in out, out


def test_private_info_in_a_tracked_file(repo):
    lan_address = ".".join(["192", "168", "0", "23"])  # assembled, so this file itself passes the check
    (repo / "docs/notes.md").write_text(f"The dev box: {lan_address}\n")
    commit(repo)
    code, out = preflight(repo, "private-info")
    assert code == 1
    assert "✗ private-info:" in out and "docs/notes.md" in out, out


def test_licenses_without_a_lockfile(repo):
    (repo / "backend/uv.lock").unlink()
    commit(repo)
    code, out = preflight(repo, "licenses")
    assert code == 1
    assert "✗ licenses: could not install the production dependencies offline" in out, out


def test_site_redirect_changed(repo):
    (repo / "site/_redirects").write_text("/install.sh /install-main.sh 302\n")
    commit(repo)
    code, out = preflight(repo, "site")
    assert code == 1
    assert "✗ site:" in out, out


def test_uncommitted_change(repo):
    (repo / "README.md").write_text((repo / "README.md").read_text() + "\nedited\n")
    code, out = preflight(repo, "git")
    assert code == 1
    assert "✗ git:" in out and "README.md" in out, out


def test_unknown_check_name(repo):
    code, out = preflight(repo, "nope")
    assert code == 2
    assert "unknown check: nope" in out
