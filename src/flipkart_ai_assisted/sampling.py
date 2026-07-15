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
    required_fsns: tuple[str, ...] = (),
) -> tuple[SelectionRecord, ...]:
    if size <= 0:
        raise ValueError("Sample size must be positive")
    if size > len(dataset.unique_fsns):
        raise ValueError(f"Sample size {size} exceeds {len(dataset.unique_fsns)} unique valid FSNs")
    first_rows: dict[str, int] = {}
    for row in dataset.rows:
        if row.normalized_fsn is not None:
            first_rows.setdefault(row.normalized_fsn, row.row_number)

    dataset_fsns = set(dataset.unique_fsns)
    missing = tuple(dict.fromkeys(fsn for fsn in required_fsns if fsn not in dataset_fsns))
    if missing:
        raise ValueError(f"Required sample FSNs are absent from the workbook: {', '.join(missing)}")

    leading = min(size, max(0, leading_count))
    selected_members = set(dataset.unique_fsns[:leading])
    selected_members.update(required_fsns)
    if len(selected_members) > size:
        raise ValueError(
            f"Sample size {size} is smaller than the {len(selected_members)} required/leading FSNs"
        )

    remainder = [fsn for fsn in dataset.unique_fsns if fsn not in selected_members]
    random_count = size - len(selected_members)
    if random_count:
        selected_members.update(random.Random(seed).sample(remainder, random_count))
    # The RNG decides membership; input order makes processing/reporting stable.
    selected = [fsn for fsn in dataset.unique_fsns if fsn in selected_members]
    return tuple(SelectionRecord(fsn=fsn, input_row_number=first_rows[fsn]) for fsn in selected)
