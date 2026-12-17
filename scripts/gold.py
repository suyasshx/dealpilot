"""Hand-annotated gold set for the extraction eval.

    uv run python scripts/gold.py new data/synthetic/transcripts/brandt-spedition-call1.json
        Write an empty annotation (every field null / []) to data/synthetic/gold/.
    uv run python scripts/gold.py check
        Validate every gold file: schema-valid, and every quote found verbatim in its source.
    uv run python scripts/gold.py review [brandt-spedition-call1]
        Show a call with each label below the words it quotes, and ask a person to confirm
        them. Without a name: the next call nobody has checked yet.

Annotate by reading the transcript, not by correcting model output: a gold set seeded from
the model inherits its mistakes and makes it look better than it is.
"""

import argparse
import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from dealpilot.agents.evidence import verify_evidence
from dealpilot.agents.schema import SCHEMA_VERSION, DealInsights
from dealpilot.evals.answers import CHECKED, UNCHECKED, is_checked
from dealpilot.evals.scoring import Said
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
        "annotator": UNCHECKED,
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
    annotator = doc.get("annotator") or ""
    if UNCHECKED not in annotator and not is_checked(doc):
        problems.append(f"annotator needs {UNCHECKED!r} until a person has confirmed the labels")
    elif annotator.startswith("("):
        problems.append("annotator doesn't say who wrote the labels")
    try:
        insights = DealInsights.model_validate(doc["insights"])
    except ValidationError as exc:
        return [*problems, f"schema: {exc.error_count()} errors, first: {exc.errors()[0]['msg']}"]
    content = transcript_text(ROOT / doc["source"])
    _, dropped = verify_evidence(insights, content)
    problems += [f"{d.path}: quote {d.reason}: {d.quote!r}" for d in dropped]
    said, wrong = Said(content), {d.quote for d in dropped}
    problems += [
        f"{field}: nobody says {quote!r}"  # it is only the name in front of a turn
        for field, _, quote in labels(doc["insights"])
        if quote is not None and quote not in wrong and not said.turns_of(quote)
    ]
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


def labels(insights: dict[str, Any]) -> Iterator[tuple[str, str, str | None]]:
    """(field, what the label says, its quote). Empty fields too: a missing label is a claim."""
    for field, node in insights.items():
        items = node.items() if field == "meddpicc" else [(field, n) for n in _as_list(node)]
        for name, cited in items:
            if cited is None:
                yield name, "nothing", None
                continue
            value = cited["value"]
            if isinstance(value, dict):
                value = ", ".join(f"{k}: {v}" for k, v in value.items() if v is not None)
            yield name, value, cited["quote"]


def _as_list(node: Any) -> list[Any]:
    return node or [None] if isinstance(node, list) else [node]


def review(name: str | None) -> None:
    files = sorted(GOLD_DIR.glob("*.json"))
    todo = [f for f in files if not is_checked(json.loads(f.read_text(encoding="utf-8")))]
    if name is None and not todo:
        print(f"a person has checked all {len(files)} calls")
        return
    path = GOLD_DIR / f"{name}.json" if name else todo[0]
    if path not in files:
        raise SystemExit(f"no labels for {name}; use one of: {', '.join(f.stem for f in files)}")
    text = path.read_text(encoding="utf-8")
    doc = json.loads(text)
    content = transcript_text(ROOT / doc["source"])
    said = Said(content)
    every = list(labels(doc["insights"]))

    print(f"{path.stem} ({len(todo)} of {len(files)} calls not checked yet)\n{doc['notes']}")
    if "week_only" in doc:
        print(f"Only the week was said, so any day of it is right: {', '.join(doc['week_only'])}")
    for number, line in enumerate(content.split("\n")):
        print(f"\n{line}")
        for field, value, quote in every:
            if quote is not None and number in said.turns_of(quote):
                print(f'    > {field}: {value}\n      "{quote}"')
    empty = [field for field, _, quote in every if quote is None]
    print(f"\nThe labels say this is not in the call: {', '.join(empty) or '-'}\n")
    if is_checked(doc):
        print(f"already checked: {doc['annotator']}")
        return
    print(f"Something wrong or missing? Change {path.relative_to(ROOT)} and run this again.")
    if problems := check_file(path):  # a label with a wrong quote may not even be shown above
        print("Nobody can confirm this before it is corrected:", *problems, sep="\n    ")
        return
    if not sys.stdin.isatty():
        print("Not confirmed: only a person at a terminal can do that.")
        return
    try:
        typed = input("All right? Type your name to confirm, or press Enter to leave it open: ")
    except EOFError:  # Windows takes an empty input (NUL) for a terminal
        typed = ""
    # Without what nobody can see: PowerShell may add a byte order mark to an empty line.
    person = "".join(c for c in typed if c.isprintable()).strip()
    if any(c.isalpha() for c in person):
        checked = f"{CHECKED}{person}, {datetime.now(UTC):%Y-%m-%d})"
        as_json = json.dumps(checked, ensure_ascii=False)[1:-1]  # a name can contain a "
        path.write_text(text.replace(UNCHECKED, as_json, 1), encoding="utf-8", newline="\n")
        print(f"saved: {checked}")
        print("The results count checked calls: uv run dealpilot eval report --save")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("new").add_argument("source", type=Path)
    sub.add_parser("check")
    sub.add_parser("review").add_argument("call", nargs="?", help="file name without .json")
    args = parser.parse_args()
    if args.command == "new":
        print(f"created {new(args.source)}")
    elif args.command == "review":
        review(args.call)
    else:
        sys.exit(check())


if __name__ == "__main__":
    main()
