#!/usr/bin/env python3
"""Golden-set scoring entry point for automatic structured conversion (issue #966).

Synthetic closed loop (one command, no real documents required):

    PYTHONPATH=backend/src backend/.venv/bin/python scripts/golden_eval.py synthetic

Score real documents after annotating them with ``schemas/v2/golden_doc.schema.json``:

    PYTHONPATH=backend/src backend/.venv/bin/python scripts/golden_eval.py score \
      --golden path/to/*.golden.json \
      --db data/app.db --project default \
      --json report.json --markdown report.md

``--proposals`` accepts an exported list of released ``correction_proposals``
rows instead of reading the app database, and ``--overrides`` scores an
effective overrides document.  The scorer never imports the extraction or gate
modules; it only reads their released output.

Annotation workflow for a real document:

1. Copy the document under review and write a sibling ``<name>.golden.json``
   with ``doc_ref``, one of the five ``shape`` values, and the concepts,
   metrics and statements that *should* be extracted.  Put FAQ/排障 style
   content that must stay unstructured under ``must_not_extract``.
2. Run the extraction pipeline, then score only the released set.  By default
   that means ``status == "auto_applied"``; add ``--include-approved`` when the
   question is overall precision rather than auto-release precision.
3. Read the per-shape table first.  The current recommendation is to enable
   full automation only while the false positive rate (错放率) stays below 2%.
   The threshold is configurable with ``--false-positive-target``; it is a
   starting point from the design spec, not a measured conclusion.
4. Treat ``suspected`` rows as a manual review queue.  They are deliberately
   excluded from both numerators, so a large suspected count means the
   annotation and produced naming need normalization work before the rates are
   trustworthy.

Only the synthetic fixture set is validated in this repository.  Do not present
its 0/0 rates as evidence about real business documents.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from semantica_dataagent import golden_eval

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "backend" / "tests" / "fixtures" / "golden"
E2E_TEST = ROOT / "backend" / "tests" / "test_golden_eval_e2e.py"


def _print_summary(report: dict, *, stream=sys.stdout) -> None:
    totals = report["totals"]
    print("# 金标准转换质量报告", file=stream)
    print(
        f"- 错放率: {totals['false_positive_rate'] * 100:.2f}%"
        f" ({totals['extra']}/{totals['produced']})",
        file=stream,
    )
    print(
        f"- 错拒率: {totals['false_negative_rate'] * 100:.2f}%"
        f" ({totals['missing']}/{totals['expected']})",
        file=stream,
    )
    print(f"- 疑似（未计入分子）: {totals['suspected']}", file=stream)
    print(file=stream)
    print("| 形态 | 错放率 | 错拒率 | 期望 | 产出 |", file=stream)
    print("| --- | ---: | ---: | ---: | ---: |", file=stream)
    for shape, counts in report["by_shape"].items():
        print(
            f"| {shape} | {counts['false_positive_rate'] * 100:.2f}% | "
            f"{counts['false_negative_rate'] * 100:.2f}% | "
            f"{counts['expected']} | {counts['produced']} |",
            file=stream,
        )


def _write_report(
    report: dict, json_path: Path | None, markdown_path: Path | None
) -> None:
    if json_path is not None:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if markdown_path is not None:
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_path.write_text(
            golden_eval.render_markdown(report) + "\n", encoding="utf-8"
        )


def _load_overrides(path: Path) -> dict:
    if path.suffix.lower() in {".yaml", ".yml"}:
        import yaml

        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return json.loads(path.read_text(encoding="utf-8"))


def _score_command(args: argparse.Namespace) -> dict:
    annotations = []
    for golden_path in args.golden:
        annotations.extend(golden_eval.load_golden_annotations(golden_path))
    statuses = golden_eval.released_statuses(args.include_approved)
    if args.db:
        records = golden_eval.read_proposal_records(
            args.db, project_id=args.project, statuses=statuses
        )
        observations = golden_eval.observations_from_proposal_records(
            records, statuses=statuses
        )
    elif args.proposals:
        records = golden_eval.load_proposal_records(args.proposals)
        observations = golden_eval.observations_from_proposal_records(
            records, statuses=statuses
        )
    else:
        document = _load_overrides(Path(args.overrides))
        observations = golden_eval.observations_from_overrides_document(
            document, default_doc_ref=args.doc_ref
        )
    return golden_eval.score(
        annotations,
        observations,
        false_positive_target=args.false_positive_target,
    )


def _synthetic_command(args: argparse.Namespace) -> dict:
    report_dir = Path(args.report_dir).expanduser()
    artifacts = report_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(ROOT / "backend" / "src") + (
        os.pathsep + existing if existing else ""
    )
    env["GOLDEN_EVAL_ARTIFACTS"] = str(artifacts)
    subprocess.run(
        [sys.executable, "-m", "pytest", str(E2E_TEST), "-x", "-q"],
        cwd=ROOT,
        env=env,
        check=True,
    )
    records = golden_eval.load_proposal_records(artifacts / "proposals.json")
    annotations = golden_eval.load_golden_annotations(FIXTURES)
    observations = golden_eval.observations_from_proposal_records(records)
    report = golden_eval.score(
        annotations,
        observations,
        false_positive_target=args.false_positive_target,
    )
    _write_report(report, report_dir / "report.json", report_dir / "report.md")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)

    synthetic = commands.add_parser("synthetic", help="run the 5-document fixture set")
    synthetic.add_argument(
        "--report-dir",
        default=str(
            Path.home()
            / "wt"
            / "sda"
            / "scratch"
            / "spec-auto-conversion"
            / "issue-966"
            / "synthetic"
        ),
    )
    synthetic.add_argument("--false-positive-target", type=float, default=0.02)
    synthetic.set_defaults(handler=_synthetic_command)

    score = commands.add_parser(
        "score", help="score annotations against released output"
    )
    score.add_argument("--golden", action="append", required=True)
    source = score.add_mutually_exclusive_group(required=True)
    source.add_argument("--db", help="SQLite app database to read read-only")
    source.add_argument("--proposals", help="JSON export of proposal rows")
    source.add_argument("--overrides", help="effective overrides JSON/YAML document")
    score.add_argument("--project", default="default")
    score.add_argument("--doc-ref", help="doc_ref for overrides entries that lack one")
    score.add_argument("--include-approved", action="store_true")
    score.add_argument("--false-positive-target", type=float, default=0.02)
    score.add_argument("--json")
    score.add_argument("--markdown")
    score.set_defaults(handler=_score_command)

    args = parser.parse_args(argv)
    report = args.handler(args)
    if args.command == "score":
        _write_report(
            report,
            Path(args.json) if args.json else None,
            Path(args.markdown) if args.markdown else None,
        )
    _print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
