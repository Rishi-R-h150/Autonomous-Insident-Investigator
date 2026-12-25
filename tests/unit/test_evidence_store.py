import json
import time
from pathlib import Path

import pytest

from aii_core.ids import IdPrefix, is_valid_id, new_id
from aii_evidence import (
    EvidenceError,
    EvidenceIntegrityError,
    EvidenceNotFoundError,
    EvidenceStore,
    canonical_bytes,
)
from tests.unit.conftest import envelope

INV = "inv_01JD3Q7K8Z6X2V0M4N5P9R1S2T"


async def test_save_then_get_round_trips_and_verifies_hash(store: EvidenceStore) -> None:
    record = await store.save(INV, envelope(), args={"service": "payments"})

    assert is_valid_id(record.evidence_id, IdPrefix.EVIDENCE)
    assert record.investigation_id == INV
    assert record.source == "logs"
    assert record.args == {"service": "payments"}
    assert record.size_bytes == len(canonical_bytes(envelope()))

    fetched, payload = await store.get(record.evidence_id)
    assert fetched == record
    assert payload["data"] == {"lines": ["a", "b"]}


def test_canonical_bytes_ignore_key_order() -> None:
    assert canonical_bytes({"b": 1, "a": {"y": 2, "x": 1}}) == canonical_bytes(
        {"a": {"x": 1, "y": 2}, "b": 1}
    )


async def test_tampered_blob_is_detected(store: EvidenceStore) -> None:
    record = await store.save(INV, envelope())
    path = Path(record.blob_uri.removeprefix("file://"))
    path.write_bytes(path.read_bytes().replace(b'"a"', b'"z"'))

    with pytest.raises(EvidenceIntegrityError):
        await store.get(record.evidence_id)


async def test_existing_and_list(store: EvidenceStore) -> None:
    first = await store.save(INV, envelope(summary="first"))
    second = await store.save(INV, envelope(summary="second"))
    await store.save("inv_01JD3Q7K8Z6X2V0M4N5P9R1S2V", envelope())

    unknown = new_id(IdPrefix.EVIDENCE)
    assert await store.existing([first.evidence_id, unknown]) == {first.evidence_id}
    listed = await store.list_for_investigation(INV)
    assert [e.summary for e in listed] == ["first", "second"]
    assert listed[1].evidence_id == second.evidence_id


async def test_missing_keys_and_unknown_ids_raise(store: EvidenceStore) -> None:
    bad = envelope()
    del bad["summary"]
    with pytest.raises(EvidenceError, match="missing"):
        await store.save(INV, bad)
    with pytest.raises(EvidenceNotFoundError):
        await store.get(new_id(IdPrefix.EVIDENCE))


async def test_large_payload_saves_quickly(store: EvidenceStore) -> None:
    big = envelope(data={"lines": ["x" * 500] * 10_000})  # ~5 MB
    started = time.perf_counter()
    record = await store.save(INV, big)
    elapsed = time.perf_counter() - started
    _, payload = await store.get(record.evidence_id)
    assert record.size_bytes > 5_000_000
    assert elapsed < 2.0
    assert json.dumps(payload["data"]) == json.dumps(big["data"])
