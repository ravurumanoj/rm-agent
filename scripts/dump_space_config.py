"""Print a Unique space's configuration as raw JSON — run on the client laptop, where the credentials live.

    python scripts/dump_space_config.py                      # list the spaces, with their ids
    python scripts/dump_space_config.py <space_id>           # everything about one space
    python scripts/dump_space_config.py <space_id> --mcp     # only the MCP parts (connectors + tools)

Raw JSON on purpose: it prints exactly what the API returns, including keys the SDK's own TypedDicts do not
model yet (a per-tool `permission` / `annotations` value among them). Nothing here is filtered.

Credentials come from the usual settings (UNIQUE_APP_ID / UNIQUE_APP_KEY / UNIQUE_USER_ID / UNIQUE_COMPANY_ID);
override the identity per run with --user-id / --company-id. Read-only: every call is a GET.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable

from app.config import settings
from app.services.unique_sdk_client import configure_unique_sdk


def show(label: str, value: Any) -> None:
    """One labelled JSON block, readable in a terminal and pasteable into a diff."""
    print(f"\n===== {label} =====")
    print(json.dumps(value, indent=2, default=str, ensure_ascii=False))


def fetch(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run one API call; a failure is reported and returned, never raised, so later sections still print."""
    try:
        return call(*args, **kwargs)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def dump(user_id: str, company_id: str, space_id: str = "", *, mcp_only: bool = False) -> None:
    sdk = configure_unique_sdk()
    identity = {"user_id": user_id, "company_id": company_id}

    if not space_id:
        spaces = fetch(sdk.Space.get_spaces, **identity, take=100)
        show("SPACES (pass an id back in to see one in full)", spaces)
        return

    if not mcp_only:
        # The space itself: modules and their `configuration`, prompts, models, settings. MCP tool entries
        # selected per module live inside the module configurations.
        show(f"SPACE {space_id}", fetch(sdk.Space.get_space, **identity, space_id=space_id))

    # Servers enabled on this space, with this user's own OAuth state and the tool names actually enabled.
    show(
        f"SPACE {space_id} / MCP SERVER STATUS",
        fetch(sdk.Space.get_mcp_server_status, **identity, space_id=space_id),
    )
    # Every connector the company has, with its tools: the org-level view behind the space's selection.
    show("COMPANY MCP SERVERS (MCP.list_servers)", fetch(sdk.MCP.list_servers, **identity))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("space_id", nargs="?", default="", help="Space (assistant) id. Omit to list the spaces.")
    parser.add_argument("--mcp", action="store_true", help="Only the MCP sections.")
    parser.add_argument("--user-id", default=settings.UNIQUE_USER_ID, help="Defaults to UNIQUE_USER_ID.")
    parser.add_argument("--company-id", default=settings.UNIQUE_COMPANY_ID, help="Defaults to UNIQUE_COMPANY_ID.")
    args = parser.parse_args(argv)

    if not args.user_id or not args.company_id:
        print("Need a user id and a company id: set UNIQUE_USER_ID / UNIQUE_COMPANY_ID, or pass "
              "--user-id and --company-id.", file=sys.stderr)
        return 2

    dump(args.user_id, args.company_id, args.space_id, mcp_only=args.mcp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
