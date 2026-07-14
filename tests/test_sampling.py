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
