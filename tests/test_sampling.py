from __future__ import annotations

from pathlib import Path

import pytest

from flipkart_ai_assisted.models import InputDataset, InputRow
from flipkart_ai_assisted.sampling import select_deterministic_sample


def dataset() -> InputDataset:
    fsns = tuple(f"FSN{i:03d}" for i in range(30))
    return InputDataset(
        path=Path("input.xlsx"),
        workbook_sha256="a" * 64,
        sheet_name="Sheet1",
        headers=("FSN",),
        rows=tuple(InputRow(i + 2, fsn, fsn) for i, fsn in enumerate(fsns)),
        unique_fsns=fsns,
        duplicate_count=0,
        empty_count=0,
        invalid_count=0,
    )


def test_sample_contains_leading_and_seeded_random_subset() -> None:
    first = select_deterministic_sample(dataset(), size=12, seed=20260713)
    second = select_deterministic_sample(dataset(), size=12, seed=20260713)
    changed = select_deterministic_sample(dataset(), size=12, seed=1)
    assert first == second
    assert [item.fsn for item in first[:4]] == [f"FSN{i:03d}" for i in range(4)]
    assert first != changed
    assert [item.input_row_number for item in first] == sorted(
        item.input_row_number for item in first
    )


def test_invalid_sample_sizes_fail() -> None:
    with pytest.raises(ValueError):
        select_deterministic_sample(dataset(), size=0, seed=1)
    with pytest.raises(ValueError):
        select_deterministic_sample(dataset(), size=31, seed=1)


def test_required_fsns_are_included_without_changing_sample_size() -> None:
    selected = select_deterministic_sample(
        dataset(),
        size=8,
        seed=9,
        required_fsns=("FSN020", "FSN010", "FSN020"),
    )
    repeated = select_deterministic_sample(
        dataset(),
        size=8,
        seed=9,
        required_fsns=("FSN020", "FSN010", "FSN020"),
    )
    reordered = select_deterministic_sample(
        dataset(),
        size=8,
        seed=9,
        required_fsns=("FSN010", "FSN020"),
    )
    assert selected == repeated == reordered
    assert len(selected) == 8
    assert {"FSN010", "FSN020"}.issubset(item.fsn for item in selected)
    assert [item.input_row_number for item in selected] == sorted(
        item.input_row_number for item in selected
    )


def test_required_leading_fsn_is_deduplicated_without_consuming_an_extra_slot() -> None:
    selected = select_deterministic_sample(
        dataset(),
        size=4,
        seed=9,
        required_fsns=("FSN001", "FSN001"),
    )

    assert [item.fsn for item in selected] == [f"FSN{i:03d}" for i in range(4)]


def test_missing_or_oversized_required_sample_fails() -> None:
    with pytest.raises(ValueError, match="absent"):
        select_deterministic_sample(dataset(), size=8, seed=1, required_fsns=("NOT_IN_WORKBOOK",))
    with pytest.raises(ValueError, match="smaller"):
        select_deterministic_sample(
            dataset(),
            size=4,
            seed=1,
            required_fsns=("FSN010",),
        )
