#!/usr/bin/env python3
"""Validate and optionally export non-authoritative KDO WEB 66 candidates.

This command is offline. It does not connect to Supabase or any KDO API.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

# Support direct execution from a source checkout.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.scripture_passage_dataset_adapter import (  # noqa: E402
    iter_web66_candidate_envelopes,
    validate_web66_dataset,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="Prepared WEB 66 JSONL dataset")
    parser.add_argument("--workspace-id", required=True, help="Trusted workspace ID from server-side config")
    parser.add_argument("--brand-id", required=True, help="Trusted brand ID from server-side config")
    parser.add_argument("--output", help="Optional local JSONL output for candidate envelopes")
    parser.add_argument("--dry-run", action="store_true", help="Validate and map every record without writing an output file")
    parser.add_argument("--force", action="store_true", help="Allow replacing an existing local output file")
    args = parser.parse_args()

    if args.dry_run and args.output:
        parser.error("--dry-run and --output cannot be used together")
    if not args.dry_run and not args.output:
        parser.error("provide --output or use --dry-run")

    input_path = Path(args.input)
    stats = validate_web66_dataset(input_path)
    candidate_count = 0
    output_path = Path(args.output).resolve() if args.output else None
    if output_path and output_path == input_path.resolve():
        parser.error("--output must not overwrite the input dataset")
    temp_path: Path | None = None

    try:
        if output_path:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            if output_path.exists() and not args.force:
                raise FileExistsError(f"output already exists: {output_path} (use --force to replace)")
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", newline="\n", dir=output_path.parent,
                prefix=f".{output_path.name}.", suffix=".tmp", delete=False,
            ) as output:
                temp_path = Path(output.name)
                for candidate in iter_web66_candidate_envelopes(
                    input_path,
                    workspace_id=args.workspace_id,
                    brand_id=args.brand_id,
                ):
                    output.write(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")) + "\n")
                    candidate_count += 1
        else:
            for _candidate in iter_web66_candidate_envelopes(
                input_path,
                workspace_id=args.workspace_id,
                brand_id=args.brand_id,
            ):
                candidate_count += 1

        if output_path and temp_path:
            os.replace(temp_path, output_path)
            temp_path = None
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()

    print(json.dumps({
        "status": "validated_candidate_export" if output_path else "validated_dry_run",
        **stats,
        "candidate_envelopes": candidate_count,
        "workspace_id": args.workspace_id,
        "brand_id": args.brand_id,
        "output_path": str(output_path) if output_path else None,
        "database_writes": 0,
        "source_fetches": 0,
        "review_submissions": 0,
        "approvals": 0,
        "promotions": 0,
        "publishing_authorized": 0,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
