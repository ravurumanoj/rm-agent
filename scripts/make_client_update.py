"""Build apply_client_update.py: one self-contained script carrying ONLY the files this project changed.

Run on this laptop after every change, from any folder:

    python scripts/make_client_update.py              # package the changes since the last confirmed sync
    python scripts/make_client_update.py --dry-run    # list them, write nothing
    python scripts/make_client_update.py --applied    # the client has run the last script: move the baseline up

Then copy the generated apply_client_update.py (project root) to the client laptop's project root and run it
there (see its own docstring).

WHAT CHANGED IN THIS BUILDER
    It used to ship the whole project - every file, every time - and replace the client's copy of all of them.
    It now ships only the files whose bytes differ from the baseline, so the client's other files are not read,
    not compared and not written. A file this project did not change is not in the package at all.

HOW IT KNOWS WHAT CHANGED
    The generated script carries CLIENT_BASELINE: the sha256 of every project file as the client had it BEFORE
    that package. The next build reads that map out of the previous apply_client_update.py and diffs this laptop
    against it. No git, no manual list, nothing to keep in step by hand.

    The baseline moves only when you pass --applied, so building twice without the client running the script in
    between produces a package that still carries the earlier changes. Building more often than you ship can
    therefore only over-include, never under-include, and a file that is already identical on the client is
    reported "already up to date" and not written.

    The first build has no baseline to read: it takes one from the payload of the existing apply_client_update.py
    (the last full replica), which is exactly the state that client has.

WHAT IS NEVER TOUCHED
    app/config.py and every .env* file are handled by hand on the client: never shipped, never written, never
    deleted. Same for the paths in EXCLUDED_FILES / EXCLUDED_DIRS. On the client, nothing outside the package's
    own file list is read, written or deleted - pipeline, Docker, SonarQube and infrastructure files included.

Everything project-specific sits in the configuration block below; the rest works unchanged in any project.
Standard library only, on both laptops.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
import re
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_NAME = "apply_client_update.py"

# --------------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------------

# Handled by hand on the client: never shipped, never written, never deleted. Every .env* file as well.
EXCLUDED_FILES = (
    ".dockerignore",
    "Dockerfile",
    "app/config.py",
    "pyproject.toml",
    "uv.lock",
    "scripts/make_client_update.py",  # the builder stays here, so it cannot be run on the client by mistake
    OUTPUT_NAME,
)
EXCLUDED_DIRS = (".claude",)

# Files this project dropped that were never in a shipped package, so the baseline diff cannot find them.
# A deletion of a file the client does have is detected automatically and needs no entry here.
LEGACY_DELETED_FILES = ()

# Kept on this laptop only (see .gitignore).
LOCAL_ONLY_DIRS = ("docs", "tests")

# Generated, local or machine-specific; never collected from this laptop.
SKIP_DIRS = (
    ".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".idea", ".vscode",
    "node_modules", "logs", "data", "_update_backup",
)
SKIP_SUFFIXES = (".pyc", ".pyo", ".log")

# Where the client keeps a copy of every file this update replaces or deletes.
BACKUP_DIR = "_update_backup"

# Checked on the client before anything is touched, so a wrong --target changes nothing.
TARGET_MARKER = "app/main.py"


# --------------------------------------------------------------------------------------------------
# Collecting this version
# --------------------------------------------------------------------------------------------------

def _excluded(rel: str) -> bool:
    """True for paths that are never written and never deleted on the client."""
    parts = rel.split("/")
    return parts[-1].startswith(".env") or rel in EXCLUDED_FILES or parts[0] in EXCLUDED_DIRS


def _skip_dir(name: str) -> bool:
    return name in SKIP_DIRS or name.startswith(".venv") or name.endswith(".egg-info")


def _shipped(rel: str) -> bool:
    return not (_excluded(rel) or rel.split("/")[0] in LOCAL_ONLY_DIRS or rel.endswith(SKIP_SUFFIXES))


def collect_files(root: Path) -> dict[str, bytes]:
    """Project-relative posix path -> bytes, for every file the client is meant to have."""
    files: dict[str, bytes] = {}
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(name for name in dirs if not _skip_dir(name))
        for name in sorted(names):
            path = Path(folder) / name
            rel = path.relative_to(root).as_posix()
            if _shipped(rel):
                files[rel] = path.read_bytes()
    return files


def digests(files: dict[str, bytes]) -> dict[str, str]:
    """The sha256 of each file, which is what a baseline records."""
    return {rel: hashlib.sha256(data).hexdigest() for rel, data in sorted(files.items())}


def build_archive(files: dict[str, bytes], shipped: list[str]) -> bytes:
    """The shipped files as one deflated zip, with fixed timestamps so an unchanged build repeats byte for byte."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for rel in shipped:
            entry = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            archive.writestr(entry, files[rel])
    return buffer.getvalue()


# --------------------------------------------------------------------------------------------------
# The baseline: what the client already has
# --------------------------------------------------------------------------------------------------

def read_baseline(output: Path) -> tuple[dict[str, str], str]:
    """(path -> sha256 as the client has it, where that came from), read from the previous generated script.

    Three sources, in order: the CLIENT_BASELINE this builder writes; failing that the previous script's own
    payload, hashed (the bootstrap case, when the previous script was the old full replica); failing that
    nothing, which only --full can build from.
    """
    if not output.is_file():
        return {}, "no previous script"
    text = output.read_text(encoding="utf-8")

    namespace: dict = {"__name__": "previous_client_update"}
    try:
        exec(compile(text, output.name, "exec"), namespace)
    except Exception:
        namespace = {}
    baseline = namespace.get("CLIENT_BASELINE")
    if isinstance(baseline, dict) and baseline:
        return {str(k): str(v) for k, v in baseline.items()}, f"CLIENT_BASELINE of {namespace.get('GENERATED_AT', '?')}"

    payload = re.search(r'PAYLOAD = """(.*?)"""', text, re.S)
    if payload:
        raw = base64.b64decode("".join(payload.group(1).split()))
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            hashed = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()}
        return hashed, f"payload of the previous package ({len(hashed)} files)"
    return {}, "previous script carries neither a baseline nor a payload"


def plan_package(files: dict[str, bytes], baseline: dict[str, str]) -> tuple[list[str], list[str]]:
    """(files to ship, files to delete) against the baseline. A file identical to the baseline is left out."""
    current = digests(files)
    shipped = sorted(rel for rel, sha in current.items() if baseline.get(rel) != sha)
    deleted = sorted(
        {rel for rel in baseline if rel not in current and not _excluded(rel)}
        | {rel for rel in LEGACY_DELETED_FILES if not _excluded(rel)}
    )
    return shipped, deleted


# --------------------------------------------------------------------------------------------------
# The generated script
# --------------------------------------------------------------------------------------------------

APPLY_CODE = r'''

def _excluded(rel):
    """True for paths this update never writes and never deletes."""
    parts = rel.split("/")
    return parts[-1].startswith(".env") or rel in EXCLUDED_FILES or parts[0] in EXCLUDED_DIRS


def package_files():
    """Every file in this package: project-relative posix path -> exact bytes."""
    raw = base64.b64decode(PAYLOAD)
    if hashlib.sha256(raw).hexdigest() != PAYLOAD_SHA256:
        raise SystemExit("This file is damaged (checksum mismatch). Copy it from the development laptop again.")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def build_plan(target, files):
    """What this update would change: (create, update, delete, unchanged). Nothing else is ever touched."""
    create, update, unchanged = [], [], []
    for rel in sorted(files):
        if _excluded(rel):
            continue
        path = target / rel
        if not path.is_file():
            create.append(rel)
        elif path.read_bytes() != files[rel]:
            update.append(rel)
        else:
            unchanged.append(rel)
    delete = [rel for rel in DELETED_FILES if not _excluded(rel) and (target / rel).is_file()]
    return create, update, delete, unchanged


def _backup(target, rel, backup_root):
    if backup_root is None:
        return
    copy = backup_root / rel
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(target / rel), str(copy))


def _prune_empty_dirs(target, deleted):
    """Drop a folder only when one of these deletions left it completely empty."""
    for rel in deleted:
        folder = (target / rel).parent
        while folder != target and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
            folder = folder.parent


def apply_plan(target, files, create, update, delete, backup_root):
    """Write each file whole, one at a time, then delete the listed ones. Every step is printed as it happens."""
    total = len(create) + len(update) + len(delete)
    step = 0
    for rel in create + update:
        step += 1
        path = target / rel
        existed = path.is_file()
        if existed:
            _backup(target, rel, backup_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(files[rel])
        print("  [%d/%d] %s  %s (%d bytes)" % (step, total, "updated" if existed else "created", rel, len(files[rel])))
    for rel in delete:
        step += 1
        _backup(target, rel, backup_root)
        (target / rel).unlink()
        print("  [%d/%d] deleted  %s" % (step, total, rel))
    _prune_empty_dirs(target, delete)


def _confirm(question):
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def main():
    parser = argparse.ArgumentParser(description="Apply this rm-agent change set to the project in this folder.")
    parser.add_argument("--target", default=str(Path(__file__).resolve().parent),
                        help="Project root to update (default: the folder this file sits in).")
    parser.add_argument("--dry-run", action="store_true", help="Only report what would change.")
    parser.add_argument("--yes", action="store_true", help="Apply without asking.")
    parser.add_argument("--no-backup", action="store_true", help="Do not keep a copy of replaced and deleted files.")
    parser.add_argument("--list", action="store_true", help="List the files in this change set and exit.")
    parser.add_argument("--extract", metavar="DIR", help="Write this change set to DIR for inspection and exit.")
    args = parser.parse_args()

    files = package_files()

    if args.list:
        for rel in sorted(files):
            print("%9d  %s" % (len(files[rel]), rel))
        print("%d changed file(s), built %s" % (len(files), GENERATED_AT))
        return 0

    if args.extract:
        folder = Path(args.extract).resolve()
        for rel in sorted(files):
            path = folder / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(files[rel])
        print("Wrote %d files to %s" % (len(files), folder))
        return 0

    target = Path(args.target).resolve()
    print("Target    : %s" % target)
    print("Change set: %s (%d changed file(s), %d to delete)" % (GENERATED_AT, len(files), len(DELETED_FILES)))
    if not (target / TARGET_MARKER).is_file():
        print("This is not the rm-agent project root (no %s). Nothing was changed." % TARGET_MARKER)
        return 1

    create, update, delete, unchanged = build_plan(target, files)
    print("")
    print("This update touches these files and no others:")
    for rel in create:
        print("  create  %s" % rel)
    for rel in update:
        print("  update  %s" % rel)
    for rel in delete:
        print("  delete  %s" % rel)
    for rel in unchanged:
        print("  same    %s (already up to date)" % rel)
    print("")
    print("%d to create, %d to update, %d to delete, %d already up to date."
          % (len(create), len(update), len(delete), len(unchanged)))
    print("Never written or deleted: %s" % PROTECTED_SUMMARY)
    print("Every other file in this project is left exactly as it is: not read, not compared, not written.")

    if not (create or update or delete):
        print("Nothing to do: this client already has every change in this set.")
        return 0
    if args.dry_run:
        print("Dry run: nothing was changed.")
        return 0
    if not args.yes and not _confirm("Apply these changes? [y/N] "):
        print("Cancelled: nothing was changed.")
        return 0

    backup_root = None
    if not args.no_backup and (update or delete):
        backup_root = target / BACKUP_DIR / datetime.now().strftime("%Y%m%d-%H%M%S")
    print("")
    apply_plan(target, files, create, update, delete, backup_root)

    print("")
    print("Done: %d created, %d updated, %d deleted." % (len(create), len(update), len(delete)))
    if backup_root is not None:
        print("Replaced and deleted files were copied to %s" % backup_root)
    print("Reminder: app/config.py and .env* were not touched. Apply any setting changes there by hand.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def render_script(payload: bytes, shipped: list[str], deleted: list[str], baseline: dict[str, str],
                  generated_at: str) -> str:
    """The complete text of apply_client_update.py."""
    encoded = base64.b64encode(payload).decode("ascii")
    wrapped = "\n".join(encoded[index:index + 110] for index in range(0, len(encoded), 110))
    protected = ".env*, " + ", ".join(sorted(EXCLUDED_FILES) + [name + "/" for name in sorted(EXCLUDED_DIRS)])
    shipped_block = "\n".join(f"    {rel!r}," for rel in shipped)
    deleted_block = "\n".join(f"    {rel!r}," for rel in deleted)
    baseline_block = "\n".join(f"    {rel!r}: {sha!r}," for rel, sha in sorted(baseline.items()))
    header = f'''#!/usr/bin/env python3
"""Apply the rm-agent changes of {generated_at}: {len(shipped)} changed file(s), {len(deleted)} to delete.

Made on the development laptop by scripts/make_client_update.py. Put this file in the project root (the folder
that holds app/ and .env), then run:

    python {OUTPUT_NAME} --dry-run     # list what would change, change nothing
    python {OUTPUT_NAME}               # apply, after showing the same list
    python {OUTPUT_NAME} --yes         # apply without the question
    python {OUTPUT_NAME} --list        # the files in this change set
    python {OUTPUT_NAME} --extract DIR # unpack it somewhere to look at it

THIS IS A CHANGE SET, NOT A REPLICA. It carries only the files the project actually changed, listed in
SHIPPED_FILES below. Each one replaces the existing copy completely, so a file is never half-updated. Every
other file in the project is not read, not compared and not written - whatever it is, wherever it sits.

These are never written and never deleted either: {protected}
app/config.py and .env* in particular are yours to edit by hand; this script will not change a setting for you.

Replaced and deleted files are copied to {BACKUP_DIR}/<timestamp>/ first (--no-backup to skip).
Python 3.8+, standard library only.
"""

import argparse
import base64
import hashlib
import io
import shutil
import sys
import zipfile
from datetime import datetime
from pathlib import Path

GENERATED_AT = {generated_at!r}
PAYLOAD_SHA256 = {hashlib.sha256(payload).hexdigest()!r}

EXCLUDED_FILES = {tuple(sorted(EXCLUDED_FILES))!r}
EXCLUDED_DIRS = {tuple(sorted(EXCLUDED_DIRS))!r}
BACKUP_DIR = {BACKUP_DIR!r}
TARGET_MARKER = {TARGET_MARKER!r}
PROTECTED_SUMMARY = {protected!r}

# The only paths this update deletes.
DELETED_FILES = (
{deleted_block}
)

# The only files this update writes, each one replaced whole.
SHIPPED_FILES = (
{shipped_block}
)

# Read by scripts/make_client_update.py on the development laptop, never used here: the sha256 of every project
# file as this client had it BEFORE this change set, which is what the next build diffs against to decide what
# changed. Leave it alone.
CLIENT_BASELINE = {{
{baseline_block}
}}

PAYLOAD = """
{wrapped}
"""
'''
    return header + APPLY_CODE


# --------------------------------------------------------------------------------------------------
# Checks and build
# --------------------------------------------------------------------------------------------------

def verify(script: str, files: dict[str, bytes], shipped: list[str]) -> None:
    """Run the generated script's own unpacking and compare it with this laptop, file by file."""
    namespace: dict = {"__name__": "apply_client_update_check"}
    exec(compile(script, OUTPUT_NAME, "exec"), namespace)
    restored = namespace["package_files"]()
    differing = sorted(set(shipped) ^ set(restored))
    if differing:
        raise SystemExit(f"Round-trip check failed, file list differs: {differing}")
    changed = [rel for rel in shipped if restored[rel] != files[rel]]
    if changed:
        raise SystemExit(f"Round-trip check failed, content differs: {changed}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the client change set from this project.")
    parser.add_argument("--output", default=str(ROOT / OUTPUT_NAME),
                        help=f"Where to write the script (default: {ROOT / OUTPUT_NAME}).")
    parser.add_argument("--dry-run", action="store_true", help="List what would be packaged and write nothing.")
    parser.add_argument("--applied", action="store_true",
                        help="The client has run the last script: move the baseline up to this project's state.")
    parser.add_argument("--full", action="store_true",
                        help="Ship every file, ignoring the baseline (only for a client with no history).")
    args = parser.parse_args()

    output = Path(args.output).resolve()
    files = collect_files(ROOT)
    baseline, source = read_baseline(output)
    if args.applied:
        baseline = digests(files)
        source = "this project's current state (--applied)"
    if args.full:
        baseline, source = {}, "ignored (--full): shipping every file"
    elif not baseline:
        raise SystemExit(
            f"No baseline to compare against ({source}). Without one there is no way to tell which files "
            f"changed, so nothing was written. Use --full to ship every file instead."
        )

    shipped, deleted = plan_package(files, baseline)
    print(f"Project  : {len(files)} files")
    print(f"Baseline : {source}")
    for rel in shipped:
        print(f"  ship   {rel}")
    for rel in deleted:
        print(f"  delete {rel}")
    print(f"{len(shipped)} changed file(s) to ship, {len(deleted)} to delete.")

    if not shipped and not deleted:
        print("Nothing changed since the baseline; the existing script is still current.")
        return 0
    if args.dry_run:
        print("Dry run: nothing was written.")
        return 0

    payload = build_archive(files, shipped)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    script = render_script(payload, shipped, deleted, baseline, generated_at)
    verify(script, files, shipped)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(script, encoding="utf-8", newline="\n")
    print(f"\nWrote {output}")
    print(f"Change set of {generated_at}: {len(shipped)} file(s) to write, {len(deleted)} to delete, "
          f"{output.stat().st_size // 1024} KB. Round-trip check passed.")
    print("On the client, no file outside that list is read, written or deleted.")
    print("After the client has run it, build again with --applied so the next change set starts from there.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
