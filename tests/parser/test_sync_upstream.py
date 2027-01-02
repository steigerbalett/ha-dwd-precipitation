"""Tests for .github/scripts/sync_upstream.py, on small git repositories."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / ".github" / "scripts" / "sync_upstream.py"
_spec = importlib.util.spec_from_file_location("sync_upstream", SCRIPT)
assert _spec is not None and _spec.loader is not None
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)

WORKFLOW = ".github/workflows/tests.yml"
CODE = "code.py"
LINES = "".join(f"line {n}\n" for n in range(20))


def _manifest(version: str, **extra: str) -> str:
    return json.dumps({"domain": "x", **extra, "name": "X", "version": version}, indent=2) + "\n"


def _commit(subject: str, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        path = Path(name)
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    sync.git("add", "-A")
    sync.git("commit", "-q", "-m", subject)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository on the fork's branch, and a function that commits upstream."""
    monkeypatch.chdir(tmp_path)
    for key in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.setenv(key, str(tmp_path / ".git" / key))
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.org")
    sync.git("init", "-q", "-b", "upstream")
    _commit("Start", {sync.MANIFEST: _manifest("2027.1.0"), CODE: LINES, WORKFLOW: "theirs: 1\n"})
    sync.git("checkout", "-q", "-b", "fork")
    _commit(
        "The fork's extension",
        {
            sync.MANIFEST: _manifest("2027.1.0b1", card="yes"),
            CODE: LINES.replace("line 2\n", "line 2, fork\n"),
            "own.py": "own\n",
            WORKFLOW: "ours: 1\n",
        },
    )

    def upstream(subject: str, files: dict[str, str | None]) -> None:
        sync.git("checkout", "-q", "upstream")
        _commit(subject, files)
        sync.git("checkout", "-q", "fork")

    return upstream


def _outputs() -> dict[str, str]:
    text = Path(".git/GITHUB_OUTPUT").read_text(encoding="utf-8")
    return dict(line.split("=", 1) for line in text.splitlines())


def test_versions_are_ordered_like_releases() -> None:
    ordered = ["2026.12.1b4", "2027.1.0a1", "2027.1.0b1", "2027.1.0b10", "2027.1.0rc1", "2027.1.0", "2027.1.1"]
    assert sorted(reversed(ordered), key=sync.version_key) == ordered
    assert sync.version_key("2026.7.0-rc.1") < sync.version_key("2026.7.0")
    with pytest.raises(ValueError, match="unknown version"):
        sync.version_key("latest")


def test_nothing_new_changes_nothing(repo) -> None:
    before = sync.git("rev-parse", "HEAD")
    assert sync.main("upstream") == 0
    assert sync.git("rev-parse", "HEAD") == before
    assert _outputs() == {"sha": "", "new_version": "false"}


def test_upstream_comes_in_and_the_forks_own_stays(repo) -> None:
    repo(
        "Fix something",
        {
            CODE: LINES.replace("line 15\n", "line 15, upstream\n"),
            sync.MANIFEST: _manifest("2027.1.1"),
            WORKFLOW: "theirs: 2\n",
            ".github/workflows/new.yml": "theirs\n",
        },
    )
    before = sync.git("rev-parse", "HEAD")
    assert sync.main("upstream") == 0

    code = Path(CODE).read_text(encoding="utf-8")
    assert "line 2, fork" in code and "line 15, upstream" in code
    assert Path("own.py").exists()
    manifest = json.loads(Path(sync.MANIFEST).read_text(encoding="utf-8"))
    assert (manifest["version"], manifest["card"]) == ("2027.1.1", "yes")
    # Nothing in .github moved: the workflow token could not push it.
    assert sync.git("diff", "--name-only", before, "HEAD", "--", ".github") == ""
    # A real merge, so the next one starts from here.
    assert sync.git("rev-parse", "HEAD^1", "HEAD^2").split() == [
        before,
        sync.git("rev-parse", "upstream"),
    ]
    assert sync.git("status", "--porcelain") == ""
    assert _outputs() == {"sha": sync.git("rev-parse", "HEAD"), "new_version": "true"}
    summary = Path(".git/GITHUB_STEP_SUMMARY").read_text(encoding="utf-8")
    assert "- Fix something (" in summary and "`.github/workflows/new.yml`" in summary


def test_the_forks_newer_version_stays(repo) -> None:
    _commit("Own release", {sync.MANIFEST: _manifest("2027.2.0b1", card="yes")})
    repo("Patch release", {sync.MANIFEST: _manifest("2027.1.1")})
    assert sync.main("upstream") == 0
    assert sync.manifest_version(Path(sync.MANIFEST).read_text(encoding="utf-8")) == "2027.2.0b1"
    assert _outputs()["new_version"] == "false"


@pytest.mark.parametrize(
    "files",
    [
        {CODE: LINES.replace("line 2\n", "line 2, upstream\n")},
        {sync.MANIFEST: _manifest("2027.1.0", card="no")},
        {CODE: None},
    ],
    ids=["same line", "manifest", "file deleted"],
)
def test_a_conflict_is_reported_and_leaves_the_fork_alone(repo, files) -> None:
    repo("Rebuild", files)
    before = sync.git("rev-parse", "HEAD")
    assert sync.main("upstream") == 1
    assert sync.git("rev-parse", "HEAD") == before
    assert sync.git("status", "--porcelain") == ""
    assert f"- `{next(iter(files))}`" in Path(".git/GITHUB_STEP_SUMMARY").read_text(encoding="utf-8")
    assert not Path(".git/GITHUB_OUTPUT").exists()


def test_npm_writes_the_lock_file_both_changed(repo, tmp_path, monkeypatch) -> None:
    """npm starts from upstream's lock and the merged package.json."""
    real = subprocess.run
    seen = []

    def run(command, **kwargs):
        if command[0] != "npm":
            return real(command, **kwargs)
        seen.append(Path(sync.NPM_LOCK).read_text(encoding="utf-8"))
        Path(sync.NPM_LOCK).write_text("by npm\n", encoding="utf-8")
        return None

    _commit("Own pins", {sync.NPM_LOCK: "fork\n"})
    repo("New packages", {sync.NPM_LOCK: "upstream\n"})
    monkeypatch.setattr(sync.subprocess, "run", run)
    assert sync.main("upstream") == 0
    assert seen == ["upstream\n"]
    assert sync.git("show", f"HEAD:{sync.NPM_LOCK}") == "by npm"
