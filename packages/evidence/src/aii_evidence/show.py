"""Print a stored piece of evidence.

uv run python -m aii_evidence.show evd_01JD...          # record + summary
uv run python -m aii_evidence.show evd_01JD... --data   # plus the full stored result
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from aii_core.config import Settings
from aii_evidence.store import EvidenceError, EvidenceStore


async def _show(evidence_id: str, with_data: bool) -> int:
    store = EvidenceStore.from_settings(Settings())
    try:
        record, payload = await store.get(evidence_id)
    except EvidenceError as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        await store.close()
    meta = record.model_dump(mode="json", exclude={"summary"})
    print(json.dumps(meta, indent=2))
    print("\n--- summary the model saw ---")
    print(record.summary)
    if with_data:
        print("\n--- full stored result ---")
        print(json.dumps(payload.get("data"), indent=2)[:200_000])
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aii_evidence.show")
    parser.add_argument("evidence_id")
    parser.add_argument("--data", action="store_true", help="also print the full stored result")
    args = parser.parse_args(argv)
    return asyncio.run(_show(args.evidence_id, args.data))


if __name__ == "__main__":
    sys.exit(main())
