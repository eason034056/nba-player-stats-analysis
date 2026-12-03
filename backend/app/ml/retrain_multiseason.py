"""Fit the line-free multi-season model and write predictions.

Train is 2020-21 through 2023-24. Validation is 2024-25. The test is
2025-26, scored once. Features are box-score and injury columns. The
command reads a Parquet or JSON export. It does not open a database.

Run from ``backend/``. This command reads a file. It does not open a database::

    python -m app.ml.retrain_multiseason \\
        --dataset player_games.parquet \\
        --predictions predictions.json \\
        --provenance provenance.json

Pick hit rate, ROI, and date-cluster intervals are left pending for the
SPO-164 evaluator. The files this command writes contain predictions and
MAE against the last-10 mean.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from app.ml.multiseason import run_multiseason
from app.ml.train_baseline import _redact_provenance, load_dataset, write_metrics


def build_parser() -> argparse.ArgumentParser:
    """Return the CLI parser. There is no database argument."""
    parser = argparse.ArgumentParser(
        prog="python -m app.ml.retrain_multiseason",
        description=(
            "Fit box-score and injury features on 2020-21 through 2023-24. "
            "Write predictions for 2024-25 and 2025-26. "
            "This command does not open a database."
        ),
    )
    parser.add_argument("--dataset", required=True, type=Path, help="Parquet or JSON export.")
    parser.add_argument("--predictions", required=True, type=Path, help="Prediction JSON path.")
    parser.add_argument("--provenance", required=True, type=Path, help="Provenance JSON path.")
    parser.add_argument("--seed", type=int, default=168)
    parser.add_argument("--code-version", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> dict[str, object]:
    """Load an export, fit, and write the two JSON files.

    Args:
        argv: Arguments without the program name. ``None`` reads ``sys.argv``.

    Returns:
        The prediction list and the provenance dict.
    """
    args = build_parser().parse_args(None if argv is None else list(argv))
    tokens = ["python", "-m", "app.ml.retrain_multiseason"]
    if argv is None:
        tokens.extend(sys.argv[1:])
    else:
        tokens.extend(str(item) for item in argv)
    result = run_multiseason(
        load_dataset(args.dataset),
        seed=args.seed,
        command=" ".join(tokens),
        code_version=args.code_version,
    )
    write_metrics({"predictions": result["predictions"]}, args.predictions)
    write_metrics(result["provenance"], args.provenance)
    print("wrote", _redact_provenance(str(args.predictions)))
    print("wrote", _redact_provenance(str(args.provenance)))
    return result


if __name__ == "__main__":
    main()
