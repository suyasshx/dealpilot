"""Hand-annotated gold set for the extraction eval.

    uv run python scripts/gold.py new data/synthetic/transcripts/brandt-spedition-call1.json
        Write an empty annotation (every field null / []) to data/synthetic/gold/.
    uv run python scripts/gold.py check
        Validate every gold file: schema-valid, and every quote found verbatim in its source.

Annotate by reading the transcript, not by correcting model output: a gold set seeded from
the model inherits its mistakes and makes it look better than it is.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from dealpilot.agents.evidence import verify_evidence
from dealpilot.agents.schema import SCHEMA_VERSION, DealInsights
from dealpilot.ingestion.processing import parse_raw_event

ROOT = Path(__file__).resolve().parents[1]
GOLD_DIR = ROOT / "data" / "synthetic" / "gold"
SOURCES = {"call.completed": "call_recorder", "email.message": "email"}

EMPTY: dict[str, Any] = {
    "pain_points": [],
    "frameworks": [],
    "compelling_event": None,
    "budget": None,
    "stakeholders": [],
    "meddpicc": {
        k: None
        for k in ("metrics", "economic_buyer", "decision_criteria", "decision_process",
                  "paper_process", "identified_pain", "champion")
    },
    "objections": [],
    "competitors": [],
    "next_steps": [],
    "stage_suggestion": None,
}  # fmt: skip


def transcript_text(source: Path) -> str:
    body = source.read_bytes()
    return parse_raw_event(SOURCES[json.loads(body)["event_type"]], body).content


def new(source: Path) -> Path:
    target = GOLD_DIR / source.name
    if target.exists():
        raise SystemExit(f"{target} already exists")
    GOLD_DIR.mkdir(parents=True, exist_ok=True)
    doc = {
        "source": source.resolve().relative_to(ROOT).as_posix(),
        "schema_version": SCHEMA_VERSION,
        "annotator": "",
        "notes": "",
        "insights": EMPTY,
    }
    target.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return target


def check_file(path: Path) -> list[str]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    problems = []
    if doc.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema_version is {doc.get('schema_version')!r}, want {SCHEMA_VERSION}")
    if not doc.get("annotator"):
        problems.append("annotator is empty")
    try:
        insights = DealInsights.model_validate(doc["insights"])
    except ValidationError as exc:
        return [*problems, f"schema: {exc.error_count()} errors, first: {exc.errors()[0]['msg']}"]
    _, dropped = verify_evidence(insights, transcript_text(ROOT / doc["source"]))
    problems += [f"{d.path}: quote {d.reason}: {d.quote!r}" for d in dropped]
    return problems


def check() -> int:
    files = sorted(GOLD_DIR.glob("*.json"))
    failed = 0
    for path in files:
        problems = check_file(path)
        failed += bool(problems)
        print(f"{'ok ' if not problems else 'BAD'} {path.name}")
        for p in problems:
            print(f"    {p}")
    print(f"{len(files) - failed}/{len(files)} gold files valid")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("new").add_argument("source", type=Path)
    sub.add_parser("check")
    args = parser.parse_args()
    if args.command == "new":
        print(f"created {new(args.source)}")
        return
    sys.exit(check())


if __name__ == "__main__":
    main()
