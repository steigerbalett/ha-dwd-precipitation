"""Merge upstream into the fork, keeping what is the fork's own.

Run by .github/workflows/sync-upstream.yml, in a full clone with the fork's
branch checked out; by hand:

    git fetch https://github.com/Hoffmann77/ha-dwd-precipitation.git main
    python .github/scripts/sync_upstream.py FETCH_HEAD

Git merges upstream as usual, so the fork's extensions stay and a change on
both sides of the same lines is a conflict. Three things are decided here:

- .github is the fork's alone: its workflows, its Dependabot settings. (The
  token of a workflow may not push changed workflow files either.)
- The manifest has the newer of the two versions.
- website/package-lock.json is written by npm if both sides changed it.

Any other conflict ends the run with exit code 1 and nothing changed.
Otherwise HEAD is the merge commit. GITHUB_OUTPUT gets ``sha`` (empty if there
was nothing to merge) and ``new_version`` (true if the version went up).

"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

UPSTREAM = "Hoffmann77/ha-dwd-precipitation"
OWN = ".github"
MANIFEST = "custom_components/dwd_precipitation/manifest.json"
NPM_LOCK = "website/package-lock.json"

_VERSION = re.compile(r'("version":\s*")([^"]+)(")')
_PARTS = re.compile(r"v?(\d+)\.(\d+)\.(\d+)[-.]?(?:(a|b|rc)\.?(\d+))?$")


def git(*args: str, check: bool = True) -> str:
    """Run git and return its output without the final newline."""
    done = subprocess.run(["git", *args], check=check, capture_output=True, text=True)
    return done.stdout.rstrip("\n")


def version_key(version: str) -> tuple:
    """Return a sort key; a beta comes before its release (2027.1.0b1 < 2027.1.0)."""
    if (match := _PARTS.match(version)) is None:
        raise ValueError(f"unknown version format: {version!r}")
    year, month, patch, stage, number = match.groups()
    # "a" < "b" < "rc" < "~", which stands for the release itself.
    return int(year), int(month), int(patch), stage or "~", int(number or 0)


def manifest_version(text: str) -> str:
    """Return the version in the manifest's text."""
    match = _VERSION.search(text)
    if match is None:
        raise ValueError("the manifest has no version")
    return match.group(2)


def merge_manifest(base: str, ours: str, theirs: str) -> tuple[str, bool]:
    """Merge three texts of the manifest; return the result and whether it is clean.

    The newer version is put into all three first, so it is never a conflict
    and the other lines merge as in any file.

    """
    newest = max(manifest_version(ours), manifest_version(theirs), key=version_key)
    with tempfile.TemporaryDirectory() as folder:
        paths = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            path = Path(folder, name)
            path.write_text(_VERSION.sub(rf"\g<1>{newest}\g<3>", text), encoding="utf-8")
            paths.append(str(path))
        done = subprocess.run(["git", "merge-file", "-p", *paths], capture_output=True, text=True)
    return done.stdout, done.returncode == 0


def unmerged() -> list[str]:
    """Return the paths git could not merge."""
    return git("diff", "--name-only", "--diff-filter=U").splitlines()


def report(text: str) -> None:
    """Print ``text``, and add it to the run's summary page."""
    print(text)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(text + "\n")


def output(**values: str) -> None:
    """Hand ``values`` to the workflow's next steps."""
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as file:
            file.writelines(f"{key}={value}\n" for key, value in values.items())


def main(ref: str) -> int:
    """Merge ``ref`` into HEAD; return the exit code."""
    upstream = git("rev-parse", f"{ref}^{{commit}}")
    base = git("merge-base", "HEAD", upstream)
    if base == upstream:
        report(f"Nothing new in {UPSTREAM}.")
        output(sha="", new_version="false")
        return 0

    subjects = git("log", "--no-merges", "--format=- %s (%h)", f"HEAD..{upstream}")
    not_taken = git("diff", "--name-only", base, upstream, "--", OWN)
    texts = [git("show", f"{commit}:{MANIFEST}") + "\n" for commit in (base, "HEAD", upstream)]

    # A conflict is exit code 1 and is looked at below; anything else is an error.
    started = subprocess.run(["git", "merge", "--no-ff", "--no-commit", upstream])
    if started.returncode > 1 or not git("rev-parse", "-q", "--verify", "MERGE_HEAD", check=False):
        raise RuntimeError("git could not start the merge")

    git("rm", "-r", "-q", "-f", "--ignore-unmatch", "--", OWN)
    git("checkout", "HEAD", "--", OWN)

    merged, clean = merge_manifest(*texts)
    if clean:
        Path(MANIFEST).write_text(merged, encoding="utf-8")
        git("add", "--", MANIFEST)

    conflicts = unmerged()
    if NPM_LOCK in conflicts and "website/package.json" not in conflicts:
        git("checkout", "--theirs", "--", NPM_LOCK)
        subprocess.run(
            ["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"],
            cwd="website",
            check=True,
        )
        git("add", "--", NPM_LOCK)
        conflicts = unmerged()

    if conflicts or not clean:
        names = sorted({*conflicts, *([] if clean else [MANIFEST])})
        git("merge", "--abort")
        report(
            "## The merge needs you\n\n"
            f"Your fork and {UPSTREAM} changed the same lines. Nothing was changed.\n\n"
            + "\n".join(f"- `{name}`" for name in names)
            + f"\n\nNew there:\n\n{subjects}"
        )
        return 1

    git("commit", "-q", "-m", f"Sync with {UPSTREAM}", "-m", subjects or "(merges only)")
    new_version = manifest_version(merged) != manifest_version(texts[1])
    report(f"## Merged from {UPSTREAM}\n\n{subjects}\n\nVersion: {manifest_version(merged)}")
    if not_taken:
        report(
            "\nChanged there, but yours are kept (have a look if you want the same):\n\n"
            + "\n".join(f"- `{name}`" for name in not_taken.splitlines())
        )
    output(sha=git("rev-parse", "HEAD"), new_version=str(new_version).lower())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "FETCH_HEAD"))
