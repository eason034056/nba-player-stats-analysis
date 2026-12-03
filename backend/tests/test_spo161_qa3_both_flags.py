"""One CLI parse of the flags the dev merge and SPO-161 each added.

No database connection and no Parquet file.
"""

from __future__ import annotations

import inspect
from datetime import date

from app.ml.build_dataset import (
    absence_coverage_note,
    assemble_dataset,
    build_parser,
    export_dataset,
    main,
)


def test_cli_parses_absence_source_and_placeholder_flags_together() -> None:
    """``--absence-source`` and the two placeholder flags are one argv."""
    args = build_parser().parse_args(
        [
            "--dsn-env",
            "ML_DATABASE_URL",
            "--seasons",
            "2024:2025",
            "--out",
            "x.parquet",
            "--absence-source",
            "actual",
            "--admit-placeholder-openers",
            "--placeholder-era-before",
            "2025-06-01",
        ]
    )
    assert args.absence_source == "actual"
    assert args.admit_placeholder_openers is True
    assert args.placeholder_era_before == date(2025, 6, 1)

    source = inspect.getsource(main)
    assert "absence_source=args.absence_source" in source
    assert "admit_placeholder_openers=args.admit_placeholder_openers" in source
    assert "placeholder_era_before=args.placeholder_era_before" in source

    assembled = inspect.signature(assemble_dataset).parameters
    exported = inspect.signature(export_dataset).parameters
    for name in (
        "absence_source",
        "official_rows",
        "admit_placeholder_openers",
        "placeholder_era_before",
    ):
        assert name in assembled
    for name in ("absence_source", "admit_placeholder_openers", "placeholder_era_before"):
        assert name in exported
    assert callable(absence_coverage_note)
