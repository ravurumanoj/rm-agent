"""Turn on model switching for a Unique space — run on the client laptop, where the credentials live.

    python scripts/set_space_models.py                # list the models this tenant offers
    python scripts/set_space_models.py <space_id>     # set the MODELS below on that space

Put the model ids from the first command's list into MODELS below; the display name is what the RM sees in the
model picker, and the first entry is also the space's default model. Credentials and proxy/SSL come from the
usual settings, as in scripts/dump_space_config.py; override the identity with --user-id / --company-id.
"""

from __future__ import annotations

import argparse
import sys

from app.config import settings
from app.services.unique_sdk_client import configure_unique_sdk

# ---- fill these in: (display name, model id from the list) - the first one is the space's default -------------
MODELS = [
    ("Gemma", "GEMMA_MODEL_ID"),
    ("Mistral Medium", "MISTRAL_MEDIUM_MODEL_ID"),
]
# ----------------------------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("space_id", nargs="?", default="", help="Space (assistant) id. Omit to only list the models.")
    parser.add_argument("--user-id", default=settings.UNIQUE_USER_ID, help="Defaults to UNIQUE_USER_ID.")
    parser.add_argument("--company-id", default=settings.UNIQUE_COMPANY_ID, help="Defaults to UNIQUE_COMPANY_ID.")
    args = parser.parse_args(argv)

    if not args.user_id or not args.company_id:
        print("Need a user id and a company id: set UNIQUE_USER_ID / UNIQUE_COMPANY_ID, or pass "
              "--user-id and --company-id.", file=sys.stderr)
        return 2

    sdk = configure_unique_sdk()  # api key, app id, api base and version, plus the project's proxy / SSL settings
    identity = {"user_id": args.user_id, "company_id": args.company_id}

    # Step 1: what this tenant actually offers.
    available = list(sdk.LLMModels.get_models(**identity, module="UNIQUE_AI").models)
    print(f"{len(available)} models available on this tenant:")
    for model_id in available:
        print("   ", model_id)
    if not args.space_id:
        print("\nPut the ids you want in MODELS at the top of this file, then run it again with the space id.")
        return 0

    unknown = [model_id for _, model_id in MODELS if model_id not in available]
    if unknown:
        print(f"\nNot offered by this tenant: {unknown}. Fix MODELS and run again.", file=sys.stderr)
        return 1

    # Step 2: apply them to the space.
    space = sdk.Space.update_space(
        **identity,
        space_id=args.space_id,
        languageModel=MODELS[0][1],
        allowModelSwitching=True,
        switchableLanguageModels=[{"displayName": name, "languageModel": model_id} for name, model_id in MODELS],
    )
    print(f"\nSpace {args.space_id} updated")
    print("allowModelSwitching:", space["allowModelSwitching"])
    print("switchable:", space["switchableLanguageModels"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
