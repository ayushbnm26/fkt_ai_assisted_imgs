"""Deterministic bounded sample selection with auditable source row numbers."""

from __future__ import annotations

import random

from .models import InputDataset
from .reports import SelectionRecord


def select_deterministic_sample(
    dataset: InputDataset,
    *,
    size: int,
    seed: int,
    leading_count: int = 4,
) -> tuple[SelectionRecord, ...]:
    if size <= 0:
        raise ValueError("Sample size must be positive")
    if size > len(dataset.unique_fsns):
        raise ValueError(f"Sample size {size} exceeds {len(dataset.unique_fsns)} unique valid FSNs")
    first_rows: dict[str, int] = {}
    for row in dataset.rows:
        if row.normalized_fsn is not None:
            first_rows.setdefault(row.normalized_fsn, row.row_number)

    leading = min(size, max(0, leading_count))
    selected = list(dataset.unique_fsns[:leading])
    remainder = list(dataset.unique_fsns[leading:])
    random_count = size - leading
    if random_count:
        picked = random.Random(seed).sample(remainder, random_count)
        # The RNG decides membership; input order makes processing/reporting stable.
        picked.sort(key=dataset.unique_fsns.index)
        selected.extend(picked)
    return tuple(SelectionRecord(fsn=fsn, input_row_number=first_rows[fsn]) for fsn in selected)
