import pytest

from aii_core.ids import (
    IdPrefix,
    incident_id,
    is_valid_id,
    is_valid_incident_id,
    new_id,
    parse_incident_id,
)


def test_new_id_has_prefix_and_ulid() -> None:
    value = new_id(IdPrefix.FINDING)
    assert value.startswith("fnd_")
    assert len(value) == len("fnd_") + 26
    assert is_valid_id(value, IdPrefix.FINDING)


def test_new_ids_are_unique_and_time_ordered() -> None:
    ids = [new_id(IdPrefix.EVIDENCE) for _ in range(200)]
    assert len(set(ids)) == 200
    assert [i[:14] for i in ids] == sorted(i[:14] for i in ids)  # timestamp part sorts


@pytest.mark.parametrize(
    ("value", "prefix"),
    [
        ("inv_01JD3Q7K8Z6X2V0M4N5P9R1S2T", IdPrefix.FINDING),  # wrong prefix
        ("fnd_not-a-ulid", IdPrefix.FINDING),
        ("fnd01JD3Q7K8Z6X2V0M4N5P9R1S2T", IdPrefix.FINDING),  # no separator
        ("fnd_01JD3Q7K8Z6X2V0M4N5P9R1S2", IdPrefix.FINDING),  # 25 chars
    ],
)
def test_is_valid_id_rejects_bad_values(value: str, prefix: IdPrefix) -> None:
    assert not is_valid_id(value, prefix)


def test_incident_id_round_trip() -> None:
    assert incident_id(2026, 1) == "INC-2026-001"
    assert incident_id(2026, 1234) == "INC-2026-1234"
    assert parse_incident_id("INC-2026-001") == (2026, 1)
    assert is_valid_incident_id("INC-2026-042")
    assert not is_valid_incident_id("INC-26-1")


@pytest.mark.parametrize(("year", "seq"), [(2026, 0), (1, 1)])
def test_incident_id_rejects_out_of_range(year: int, seq: int) -> None:
    with pytest.raises(ValueError, match=r"range|sequence"):
        incident_id(year, seq)
