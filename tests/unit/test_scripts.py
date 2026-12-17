"""The dataset generator and gold-set checker (scripts/), with a fake model."""

import argparse
import importlib.util
import json
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from dealpilot.agents.costs import worst_case_cost_usd
from dealpilot.agents.llm import LlmRequest, LlmResponse
from dealpilot.evals.answers import is_checked
from dealpilot.ingestion.schemas import CallCompleted, EmailMessage
from tests.conftest import REPO_ROOT
from tests.fakes import brandt_insights, reply
from tests.unit.test_evidence import _brandt_content


def load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gen = load_script("generate_synthetic")
gold = load_script("gold")


def test_specs_are_deterministic_and_complete() -> None:
    a, b = gen.build_call_specs(), gen.build_call_specs()
    assert [(s.id, s.started_at, s.objection) for s in a] == [
        (s.id, s.started_at, s.objection) for s in b
    ]
    assert len(a) == 40
    assert len({s.id for s in a}) == 40
    assert all(s.started_at.weekday() < 5 for s in a)
    assert all(s.people[0].internal and s.people[0].email.endswith("@complyco.example") for s in a)
    assert all(p.email.endswith(".example") for s in a for p in s.people)
    adversarial = [s for s in a if any("note-taker" in t for t in s.twists)]
    assert len(adversarial) == 2


def test_payloads_validate_against_the_webhook_schemas() -> None:
    spec = gen.build_call_specs()[0]
    call = gen.GeneratedCall(
        title="Intro",
        turns=[gen.GeneratedTurn(speaker=p.name, text="word " * 30) for p in spec.people],
    )
    payload = CallCompleted.model_validate(gen.to_call_payload(spec, call))
    assert payload.call_id == gen.to_call_payload(spec, call)["call_id"]  # stable id
    assert [s.start_ms for s in payload.transcript] == sorted(
        s.start_ms for s in payload.transcript
    )

    email = EmailMessage.model_validate(
        gen.to_email_payload(spec, gen.GeneratedEmail(subject="Re: call", body_text="Hi"))
    )
    assert email.from_.email == spec.people[-1].email
    assert all(not a.email.endswith("@complyco.example") for a in email.cc)


def test_crm_seed_matches_the_companies() -> None:
    seed = gen.crm_seed(gen.build_call_specs())
    assert len(seed["accounts"]) == 20
    assert len({a["domain"] for a in seed["accounts"]}) == 20
    rep_emails = {u["email"] for u in seed["users"]}
    assert all(a["deal"]["owner_email"] in rep_emails for a in seed["accounts"])


class GeneratorFake:
    """Answers with a valid call or email depending on the requested schema."""

    max_input_tokens = None

    def __init__(self) -> None:
        self.calls = 0

    def worst_case_cost_usd(self, request: LlmRequest, input_tokens: int) -> Decimal:
        return worst_case_cost_usd(request.model, input_tokens, request.max_tokens)

    async def count_input_tokens(self, request: LlmRequest) -> int:
        return 1000

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        if request.output_schema.get("title") == "GeneratedEmail":
            return reply(json.dumps({"subject": "Re: our call", "body_text": "Thanks!"}))
        turns = [{"speaker": "Speaker 1", "text": "Hello there, shall we start?"}]
        return reply(json.dumps({"title": "Intro", "turns": turns}))


async def test_run_writes_files_and_resumes_without_new_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gen, "OUT", tmp_path)
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    args = argparse.Namespace(
        model="claude-opus-5-5", max_usd=Decimal("100"), concurrency=4, dry_run=False
    )
    fake = GeneratorFake()

    assert await gen.run(args, fake) == 0
    assert fake.calls == 50
    assert len(list((tmp_path / "transcripts").glob("*.json"))) == 40
    assert len(list((tmp_path / "emails").glob("*.json"))) == 10
    assert (tmp_path / "crm_seed.json").exists()

    assert await gen.run(args, fake) == 0
    assert fake.calls == 50  # everything already on disk


async def test_run_stops_at_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gen, "OUT", tmp_path)
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    args = argparse.Namespace(
        model="claude-opus-5-5", max_usd=Decimal("0.10"), concurrency=1, dry_run=False
    )
    fake = GeneratorFake()  # each reply costs ~$0.046
    await gen.run(args, fake)
    assert fake.calls == 3  # 0, 0.046, 0.092 are under $0.10; then it stops


def _gold_doc(insights: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": "data/synthetic/fixtures/brandt_discovery_call.json",
        "schema_version": "deal_insights.v1",
        "annotator": "test (not human-reviewed)",
        "notes": "",
        "insights": insights,
    }


def test_gold_check_accepts_real_quotes_and_flags_invented_ones(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text(json.dumps(_gold_doc(brandt_insights())), encoding="utf-8")
    assert gold.check_file(good) == []

    data = brandt_insights()
    data["competitors"][0]["quote"] = "We looked at Vanta last year"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(_gold_doc(data)), encoding="utf-8")
    assert gold.check_file(bad) == [
        "competitors[0]: quote not_found: 'We looked at Vanta last year'"
    ]


def test_gold_check_flags_a_quote_that_is_only_a_speakers_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The quote check lets three words pass, but they are the name in front of a turn.
    data = brandt_insights()
    data["competitors"][0]["quote"] = "Tobias De Vries"
    path = tmp_path / "call.json"
    path.write_text(json.dumps(_gold_doc(data)), encoding="utf-8")
    content = f"{_brandt_content()}\nTobias De Vries: Hi."
    monkeypatch.setattr(gold, "transcript_text", lambda _: content)
    assert gold.check_file(path) == ["competitors: nobody says 'Tobias De Vries'"]


def test_a_new_gold_file_does_not_count_as_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gold, "GOLD_DIR", tmp_path)
    source = REPO_ROOT / "data/synthetic/fixtures/brandt_discovery_call.json"
    new = gold.new(source)
    doc = json.loads(new.read_text(encoding="utf-8"))
    assert not is_checked(doc)
    assert gold.check_file(new) == ["annotator doesn't say who wrote the labels"]

    new.write_text(json.dumps(doc | {"annotator": "Ada"}), encoding="utf-8")
    assert not is_checked(json.loads(new.read_text(encoding="utf-8")))
    assert gold.check_file(new) == [
        "annotator needs '(not human-reviewed)' until a person has confirmed the labels"
    ]


@pytest.mark.parametrize(
    ("typed", "at_a_terminal", "name"),
    [
        ("Ada", True, "Ada"),
        ("\ufeffAda ", True, "Ada"),
        ('Ada "Countess" L', True, 'Ada "Countess" L'),  # the file must stay valid JSON
        ("", True, None),
        ("  ", True, None),
        ("\ufeff", True, None),  # happened: PowerShell's byte order mark counted as a name
        ("?", True, None),
        ("Ada", False, None),  # piped in by a script, not typed by a person
    ],
)
def test_only_a_person_who_types_a_name_marks_labels_as_checked(
    typed: str,
    at_a_terminal: bool,
    name: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    doc = _gold_doc(brandt_insights()) | {"annotator": "claude (not human-reviewed)"}
    path = tmp_path / "brandt.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(gold, "GOLD_DIR", tmp_path)
    monkeypatch.setattr(gold, "ROOT", tmp_path)  # for the hint where to change a label
    monkeypatch.setattr(gold, "transcript_text", lambda _: _brandt_content())
    monkeypatch.setattr("builtins.input", lambda _: typed)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: at_a_terminal))

    gold.review(None)  # the next call nobody has checked

    shown = capsys.readouterr().out
    assert "Katrin Vogel: " in shown
    assert '> competitors: Certivo\n      "We had one call with Certivo."' in shown
    assert "not in the call: metrics, decision_criteria" in shown
    annotator = json.loads(path.read_text(encoding="utf-8"))["annotator"]
    if name is None:
        assert annotator == "claude (not human-reviewed)"
        return
    assert annotator.startswith(f"claude (checked by {name}, 20")
    gold.review(None)
    assert "a person has checked all 1 calls" in capsys.readouterr().out


def test_labels_with_a_wrong_quote_are_shown_but_not_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = brandt_insights()
    data["competitors"][0]["quote"] = "We looked at Vanta last year"
    path = tmp_path / "brandt.json"
    path.write_text(json.dumps(_gold_doc(data)), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setattr(gold, "GOLD_DIR", tmp_path)
    monkeypatch.setattr(gold, "ROOT", tmp_path)
    monkeypatch.setattr(gold, "transcript_text", lambda _: _brandt_content())
    monkeypatch.setattr("builtins.input", lambda _: "Ada")
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))

    gold.review("brandt")

    assert "competitors[0]: quote not_found: 'We looked at Vanta last year'" in (
        capsys.readouterr().out
    )
    assert path.read_bytes() == before


def test_committed_transcripts_match_their_specs() -> None:
    """Every transcript on disk is a valid webhook payload whose participants, call id and
    date come from its spec, with speakers that are participants (or 'Speaker N')."""
    import re

    from dealpilot.ingestion.schemas import CallCompleted

    specs = {s.id: s for s in gen.build_call_specs()}
    files = sorted((REPO_ROOT / "data" / "synthetic" / "transcripts").glob("*.json"))
    assert files, "no transcripts committed"
    for path in files:
        spec = specs[path.stem]
        call = CallCompleted.model_validate_json(path.read_bytes())
        assert call.started_at == spec.started_at
        assert [p.email for p in call.participants] == [p.email for p in spec.people]
        names = {p.name for p in spec.people}
        for seg in call.transcript:
            assert seg.speaker in names or re.fullmatch(r"Speaker \d+", seg.speaker), path.name
