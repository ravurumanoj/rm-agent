"""Build apply_client_update.py: one self-contained script that brings the client laptop to this version.

Run on this laptop after every change, from any folder:

    python scripts/make_client_update.py

Then copy the generated apply_client_update.py (project root) to the client laptop's project root and run it
there (see its own docstring).

What the generated script does on the client:

1. Every file it carries replaces the client's copy completely, so a file is never half-updated and the two
   laptops hold byte-identical code. Files are embedded as one compressed archive with a checksum.
2. It deletes exactly the paths in DELETED_FILES below, and nothing else. The client keeps every other file it
   has - pipeline, Docker, SonarQube and infrastructure files included - whether or not this project knows
   about it.
3. The paths in EXCLUDED_FILES / EXCLUDED_DIRS and every .env* file are never written and never deleted.

When you delete a file here, add it to DELETED_FILES. The build refuses to run if a listed file still exists
here, and it compares this package with the previous one, so a file you dropped without listing is reported
instead of silently living on at the client.

Everything project-specific sits in the configuration block below; the rest works unchanged in any project.
Standard library only, on both laptops.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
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

# Deleted from this project, so deleted on the client too. The ONLY paths the update removes there.
# Add a file here when you delete it; an entry that is already gone on the client is simply skipped.
DELETED_FILES = (
    # Code moved into other modules or no longer used.
    "app/prompts/admin_agent.py",
    "app/prompts/memory.py",
    "app/routes/llm.py",
    "app/schemas/llm.py",
    "app/schemas/tool_args.py",
    "app/services/llm.py",
    "app/services/llm_catalog.py",
    # Legacy audit_log placeholder; the compliance trail is query_audit (app/services/query_audit.py).
    "app/services/audit.py",
    # Never reached the client (kept out by .gitignore), removed here; listed in case an old update left one.
    "app/services/entitlements.py",
    "app/services/guardrails.py",
    # Old placeholder tools; the agents now use the MCP tools (app/tools/mcp), placeholders included.
    "app/tools/crm_tools.py",
    "app/tools/portfolio_tools.py",
    # Old update/replica tools (replaced by this script) and unused helper scripts.
    "replicate_rm_agent.py",
    "update_rm_agent.py",
    "scripts/build_replica.py",
    "scripts/build_update.py",
    "scripts/create_project_structure.ps1",
    "scripts/unique_event_socket_dropin.py",
    "scripts/webhook_sse_tap.py",
)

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


def collect_files(root: Path) -> list[str]:
    """Project-relative posix paths of every file the client should have."""
    files: list[str] = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(name for name in dirs if not _skip_dir(name))
        for name in sorted(names):
            rel = (Path(folder) / name).relative_to(root).as_posix()
            if _shipped(rel):
                files.append(rel)
    return files


def build_archive(root: Path, files: list[str]) -> bytes:
    """The files as one deflated zip, with fixed timestamps so an unchanged version rebuilds byte for byte."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for rel in files:
            entry = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            archive.writestr(entry, (root / rel).read_bytes())
    return buffer.getvalue()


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
    """Write every file whole, then delete the listed ones."""
    for rel in create + update:
        path = target / rel
        if path.is_file():
            _backup(target, rel, backup_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(files[rel])
    for rel in delete:
        _backup(target, rel, backup_root)
        (target / rel).unlink()
    _prune_empty_dirs(target, delete)


def _confirm(question):
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def main():
    parser = argparse.ArgumentParser(description="Bring this rm-agent project to the version embedded in this file.")
    parser.add_argument("--target", default=str(Path(__file__).resolve().parent),
                        help="Project root to update (default: the folder this file sits in).")
    parser.add_argument("--dry-run", action="store_true", help="Only report what would change.")
    parser.add_argument("--yes", action="store_true", help="Apply without asking.")
    parser.add_argument("--no-backup", action="store_true", help="Do not keep a copy of replaced and deleted files.")
    parser.add_argument("--list", action="store_true", help="List the files in this package and exit.")
    parser.add_argument("--extract", metavar="DIR", help="Write this package to DIR for inspection and exit.")
    args = parser.parse_args()

    files = package_files()

    if args.list:
        for rel in sorted(files):
            print("%9d  %s" % (len(files[rel]), rel))
        print("%d files, version of %s" % (len(files), GENERATED_AT))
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
    print("Target : %s" % target)
    print("Version: %s (%d files in this package)" % (GENERATED_AT, len(files)))
    if not (target / TARGET_MARKER).is_file():
        print("This is not the rm-agent project root (no %s). Nothing was changed." % TARGET_MARKER)
        return 1

    create, update, delete, unchanged = build_plan(target, files)
    for rel in create:
        print("  create  %s" % rel)
    for rel in update:
        print("  update  %s" % rel)
    for rel in delete:
        print("  delete  %s" % rel)
    print("%d new, %d changed, %d to delete, %d already up to date." % (len(create), len(update), len(delete), len(unchanged)))
    print("Never written or deleted: %s" % PROTECTED_SUMMARY)
    print("Any other file on this machine is left exactly as it is.")

    if not (create or update or delete):
        print("Already on this version.")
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
    apply_plan(target, files, create, update, delete, backup_root)

    print("Done: %d created, %d updated, %d deleted." % (len(create), len(update), len(delete)))
    if backup_root is not None:
        print("Replaced and deleted files were copied to %s" % backup_root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def render_script(payload: bytes, files: list[str], generated_at: str) -> str:
    """The complete text of apply_client_update.py."""
    encoded = base64.b64encode(payload).decode("ascii")
    wrapped = "\n".join(encoded[index:index + 110] for index in range(0, len(encoded), 110))
    protected = ".env*, " + ", ".join(sorted(EXCLUDED_FILES) + [name + "/" for name in sorted(EXCLUDED_DIRS)])
    shipped_block = "\n".join(f"    {rel!r}," for rel in files)
    deleted_block = "\n".join(f"    {rel!r}," for rel in DELETED_FILES)
    header = f'''#!/usr/bin/env python3
"""Bring this rm-agent project to the version of {generated_at} ({len(files)} files).

Made on the development laptop by scripts/make_client_update.py. Put this file in the project root (the folder
that holds app/ and .env), then run:

    python {OUTPUT_NAME} --dry-run     # list what would change, change nothing
    python {OUTPUT_NAME}               # apply, after showing the same list
    python {OUTPUT_NAME} --yes         # apply without the question
    python {OUTPUT_NAME} --list        # what this package carries
    python {OUTPUT_NAME} --extract DIR # unpack it somewhere to look at it

The files in SHIPPED_FILES (below) each replace the existing copy completely, and the files in DELETED_FILES
are removed. Nothing else on this machine is read, written or deleted: files this project does not know about
- pipeline, Docker, SonarQube, infrastructure, anything of your own - are left exactly as they are, wherever
they sit. These are never written and never deleted either: {protected}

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

# Everything this update writes, each one replaced whole.
SHIPPED_FILES = (
{shipped_block}
)

PAYLOAD = """
{wrapped}
"""
'''
    return header + APPLY_CODE


# --------------------------------------------------------------------------------------------------
# Checks and build
# --------------------------------------------------------------------------------------------------

def check_delete_list(root: Path, files: list[str], output: Path) -> None:
    """Keep DELETED_FILES honest: listed files must be gone here, and dropped files must be listed."""
    still_here = [rel for rel in DELETED_FILES if (root / rel).exists()]
    if still_here:
        raise SystemExit(f"DELETED_FILES still exist here; delete them or take them off the list: {still_here}")

    previous = previous_shipped(output)
    dropped = sorted(previous - set(files) - set(DELETED_FILES))
    dropped = [rel for rel in dropped if not _excluded(rel)]
    if dropped:
        listing = "\n".join(f'    "{rel}",' for rel in dropped)
        raise SystemExit(
            "The last package shipped these files and this one does not. The client would keep its old copies.\n"
            f"Add them to DELETED_FILES (or to EXCLUDED_FILES / LOCAL_ONLY_DIRS if they are only kept here):\n{listing}"
        )


def previous_shipped(output: Path) -> set[str]:
    """File list of the previous build, empty when there is none or it is too old to say."""
    if not output.is_file():
        return set()
    namespace: dict = {"__name__": "previous_client_update"}
    try:
        exec(compile(output.read_text(encoding="utf-8"), output.name, "exec"), namespace)
    except Exception:
        return set()
    return set(namespace.get("SHIPPED_FILES", ()))


def verify(script: str, root: Path, files: list[str]) -> None:
    """Run the generated script's own unpacking and compare it with this laptop, file by file."""
    namespace: dict = {"__name__": "apply_client_update_check"}
    exec(compile(script, OUTPUT_NAME, "exec"), namespace)
    restored = namespace["package_files"]()
    missing = sorted(set(files) ^ set(restored))
    if missing:
        raise SystemExit(f"Round-trip check failed, file list differs: {missing}")
    changed = [rel for rel in files if restored[rel] != (root / rel).read_bytes()]
    if changed:
        raise SystemExit(f"Round-trip check failed, content differs: {changed}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the client update script from this project.")
    parser.add_argument("--output", default=str(ROOT / OUTPUT_NAME),
                        help=f"Where to write the script (default: {ROOT / OUTPUT_NAME}).")
    args = parser.parse_args()

    output = Path(args.output).resolve()
    files = collect_files(ROOT)
    check_delete_list(ROOT, files, output)

    payload = build_archive(ROOT, files)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    script = render_script(payload, files, generated_at)
    verify(script, ROOT, files)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(script, encoding="utf-8", newline="\n")
    print(f"Wrote {output}")
    print(f"Version of {generated_at}: {len(files)} files to write, {len(DELETED_FILES)} to delete, "
          f"{output.stat().st_size // 1024} KB. Round-trip check passed.")
    print("On the client, nothing outside those two lists is touched.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
