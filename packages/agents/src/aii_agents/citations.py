"""The citation check: a diagnosis may cite only evidence this run produced and stored."""

from __future__ import annotations

from collections.abc import Collection

from aii_evidence import EvidenceStore
from aii_schemas import Diagnosis


async def check_citations(
    diagnosis: Diagnosis, produced_ids: Collection[str], store: EvidenceStore | None = None
) -> list[str]:
    """Return a list of problems; empty means every citation is valid."""
    problems: list[str] = []
    produced = set(produced_ids)
    if not diagnosis.root_cause_refs:
        problems.append("root_cause_refs is empty: the root cause must cite evidence")
    for index, claim in enumerate(diagnosis.claims, start=1):
        if not claim.evidence_refs:
            problems.append(f"claim {index} cites no evidence: {claim.statement[:80]!r}")
    cited = diagnosis.cited_ids()
    unknown = sorted(cited - produced)
    if unknown:
        problems.append(f"cites evidence this investigation did not produce: {', '.join(unknown)}")
    if store is not None:
        missing = sorted((cited & produced) - await store.existing(cited & produced))
        if missing:
            problems.append(f"evidence missing from the store: {', '.join(missing)}")
    return problems
