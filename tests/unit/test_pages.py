"""What the pages show, without a database: quotes found in the words, values and sentences for
people, and hostile text that stays text."""

import re
import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi import Request
from fastapi.routing import iter_route_contexts

from dealpilot.agents.evidence import locate, normalize
from dealpilot.api.app import create_app
from dealpilot.pricing.price_list import load_price_list
from dealpilot.review.service import Reviewer
from dealpilot.web.login import OUR_PAGES, api_user, page_user, same_origin
from dealpilot.web.pages import SAID, Problem
from dealpilot.web.render import commands, moment, render, short_day, shown, told
from dealpilot.web.transcript import cut, fold
from dealpilot.web.views import Change, Conversation, DealDetail, DealSummary, HistoryEntry
from tests.conftest import make_settings
from tests.fakes import brandt_insights
from tests.unit.test_evidence import _brandt_content

NOW = datetime(2026, 12, 1, 8, 30, tzinfo=UTC)
CALL = uuid.uuid4()
HOSTILE = "<script>alert(1)</script>"


def change(field: str = "champion", quote: str = "", **values: Any) -> Change:
    defaults = {
        "id": uuid.uuid4(),
        "conversation_id": CALL,
        "label": field.title(),
        "old_value": None,
        "new_value": "Katrin Vogel",
        "confidence": 0.7,
        "risk": "high",
        "status": "pending",
        "decision": None,
        "hubspot": None,
    }
    return Change(field=field, quote=quote, **{**defaults, **values})


# --- the words a change comes from ---------------------------------------------------------


def quotes_in(node: Any) -> list[str]:
    if isinstance(node, dict) and "quote" in node:
        return [node["quote"]]
    inner = node.values() if isinstance(node, dict) else node if isinstance(node, list) else []
    return [quote for child in inner for quote in quotes_in(child)]


def test_every_quote_of_the_sample_call_is_found_where_it_was_said() -> None:
    content, quotes = _brandt_content(), quotes_in(brandt_insights())
    assert len(quotes) == 10
    for quote, span in zip(quotes, locate(quotes, content), strict=True):
        assert span is not None, quote
        assert normalize(content[slice(*span)]) == normalize(quote)


@pytest.mark.parametrize(
    ("quote", "marked"),
    [
        ("WE need  the\ncertificate", "We need\u00a0the   certificate"),  # case and whitespace
        ('"it\'s urgent - really"', "it\u2019s urgent \u2013 really"),  # typographic characters
        ("Katrin: We need the certificate", "Katrin: We need\u00a0the   certificate"),
        ("Markus: We need the certificate", "We need\u00a0the   certificate"),  # a wrong label
        ("we need a certificate", None),
        ("", None),
    ],
)
def test_a_quote_is_found_as_leniently_as_it_is_checked(quote: str, marked: str | None) -> None:
    said = "Katrin: We need\u00a0the   certificate, it\u2019s urgent \u2013 really."
    [span] = locate([quote], said)
    assert (said[slice(*span)] if span else None) == marked


def test_words_that_prove_two_changes_are_marked_once_and_named_twice() -> None:
    low = change("budget_min_eur", "twenty-five, maybe thirty")
    high = change("budget_max_eur", "maybe thirty thousand euros")
    lost = change("champion", "nobody said this")
    asked, answered, empty = cut(
        "Jonas: Is there a budget?\nMarkus: Twenty-five, maybe thirty thousand euros. OK?\n",
        "call",
        [low, high, lost],
        {"Jonas"},
    )
    assert (asked.speaker, asked.ours, asked.pieces[0].proves) == ("Jonas", True, ())
    assert (answered.speaker, answered.ours) == ("Markus", False)
    assert [(p.text, p.proves, p.ends) for p in answered.pieces] == [
        ("Twenty-five, ", (low,), ()),
        ("maybe thirty", (low, high), (low,)),
        (" thousand euros", (high,), (high,)),
        (". OK?", (), ()),
    ]
    assert empty.pieces == ()


def test_a_quote_over_two_turns_and_an_email() -> None:
    both = change(quote="need it by June. Markus: That is right")
    first, second = cut("Katrin: We need it by June.\nMarkus: That is right.", "call", [both], ())
    assert [p.text for p in first.pieces if p.proves] == ["need it by June."]
    assert [(p.text, p.ends) for p in second.pieces if p.proves] == [("That is right", (both,))]
    [header, _, body] = cut("Subject: Hello\n\nPrice: too high", "email", [], ())
    assert (header.speaker, header.pieces[0].text) == ("Subject", "Hello")
    assert (body.speaker, body.pieces[0].text) == ("", "Price: too high")


def test_a_long_call_is_folded_where_nothing_is_marked() -> None:
    hm = ["Jonas: Hm."]
    said = hm * 20 + ["Markus: Thirty thousand."] + hm * 10 + ["Markus: In June."] + hm * 5
    changes = [change(quote="Thirty thousand"), change(quote="In June")]
    turns = cut("\n".join(said), "call", changes, ())
    stretches = fold(turns)
    # Four turns stay open on each side of a mark, and so do gaps that aren't worth a click.
    assert [(s.folded, len(s.turns)) for s in stretches] == [
        (True, 16), (False, 9), (False, 2), (False, 9), (False, 1),
    ]  # fmt: skip
    assert [turn for s in stretches for turn in s.turns] == turns
    assert not any(turn.notes for s in stretches if s.folded for turn in s.turns)


def test_a_call_without_a_change_stays_open() -> None:
    assert [s.folded for s in fold(cut("Jonas: Hm.\n" * 40, "call", [], ()))] == [False]


# --- values and sentences for people ---------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "field", "text"),
    [
        (None, "champion", "empty"),
        ([], "frameworks", "empty"),
        (["iso27001", "soc2"], "frameworks", "ISO 27001, SOC 2"),
        ("2027-06-30", "compelling_event_date", "30 June 2027"),
        ("closed_won", "stage", "Closed won"),
        (30000, "budget_max_eur", "€30,000"),
        (2_650_000, "amount_cents", "€26,500.00"),
    ],
)
def test_values_are_written_as_a_person_would(value: Any, field: str, text: str) -> None:
    assert shown(value, field) == text


@pytest.mark.parametrize(
    ("entry", "sentence"),
    [
        ({"action": "deal.field_updated", "field": "stage", "old_value": "discovery",
          "new_value": "demo"}, "Jonas changed Stage from Discovery to Demo."),
        ({"action": "deal.field_updated", "field": "champion", "new_value": "Katrin"},
         "Jonas set Champion to Katrin."),
        ({"action": "crm.edit", "field": "champion", "old_value": "Katrin"},
         "Jonas cleared Champion, which was Katrin."),
        ({"action": "change.rejected", "field": "stage"}, "Jonas rejected the change to Stage."),
        ({"action": "document.approved", "document": "follow_up_email"},
         "Jonas approved the follow-up email."),
        ({"action": "document.outdated", "document": "proposal"},
         "The proposal was out of date and can't be approved any more."),
    ],
)  # fmt: skip
def test_history_reads_as_sentences(entry: dict[str, Any], sentence: str) -> None:
    empty = {"field": None, "old_value": None, "new_value": None, "document": None}
    assert told(HistoryEntry(at=NOW, by="Jonas", **{**empty, **entry})) == sentence


def test_times_say_which_clock() -> None:
    assert moment(NOW) == "1 December 2026, 08:30 UTC"
    assert short_day(date(2026, 9, 3)) == "3 Sep 2026"


def test_only_what_stands_between_backticks_is_a_command() -> None:
    assert commands("2 dead: see `dealpilot outbox dead`") == (
        "2 dead: see <code>dealpilot outbox dead</code>"
    )
    assert commands("<b> `<i>`") == "&lt;b&gt; <code>&lt;i&gt;</code>"


# --- who gets in, and where the login leads --------------------------------------------------


def test_every_route_needs_a_login_or_a_signature() -> None:
    signed = {"/webhooks/calls", "/webhooks/emails", "/webhooks/hubspot", "/slack/interactions"}
    for_everybody = {"/health", "/login", "/logout"}
    behind_a_login = []
    for route in iter_route_contexts(create_app(make_settings()).routes):
        needs = getattr(route, "dependant", None)  # None: the API's docs and the stylesheet
        if needs is None or route.path in signed | for_everybody:
            continue
        checks = {dependency.call for dependency in needs.dependencies}
        assert checks & {api_user, page_user}, route.path
        assert api_user in checks or same_origin in checks, route.path  # a cookie isn't enough
        behind_a_login.append(route.path)
    assert len(behind_a_login) == 13  # so the loop above has really seen them


@pytest.mark.parametrize(
    "path",
    ["/deals", f"/deals/{CALL}", f"/deals/{CALL}?conversation={CALL}", "/status?days=30"],
)
def test_after_the_login_back_to_the_page(path: str) -> None:
    assert OUR_PAGES.fullmatch(path)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "https://evil.example/deals",
        "//evil.example/deals",
        "/\\evil.example",
        "/deals//evil.example",
        "/deals\n",
        "/deals?next=//evil.example",
        "/logout",
        "/documents/x/file",
    ],
)
def test_and_nowhere_else(path: str) -> None:
    assert not OUR_PAGES.fullmatch(path)


# --- hostile text stays text -----------------------------------------------------------------


def _page(
    changes: list[Change], problem: Problem | None = None, reading: Any = "done", **more: Any
) -> str:
    """The deal page, for a deal in which everything anybody can write is hostile."""
    deal = DealSummary(
        id=uuid.uuid4(), name=HOSTILE, account=HOSTILE, employees=140, country=None,
        owner=HOSTILE, stage="discovery", amount_cents=None, waiting=1, hubspot="on_its_way",
        hubspot_deal_id='"><b>', last_contact=NOW, you_may_decide=True,
    )  # fmt: skip
    conversations = [
        Conversation(id=i, kind="call", title=HOSTILE, occurred_at=NOW, reading=reading)
        for i in (CALL, uuid.uuid4())
    ]
    entry = HistoryEntry(
        at=NOW, by=HOSTILE, action="deal.field_updated", field="champion", old_value=HOSTILE,
        new_value=HOSTILE, document=None,
    )  # fmt: skip
    detail = DealDetail(
        deal=deal, fields={"champion": HOSTILE, "stage": "discovery"},
        conversations=conversations, changes=changes, documents=[], history=[entry],
    )  # fmt: skip
    turns = cut(f"{HOSTILE}: {HOSTILE} said they\nx", "call", changes, ())
    context = {
        "user": {"name": HOSTILE},
        "by": Reviewer("human_web", "x", None, False),
        "said": {},
        "problem": problem,
        "detail": detail,
        "deal": deal,
        "source": conversations[0],
        "reading": reading,
        "stretches": fold(turns),
        "number": {c.id: n for n, c in enumerate((c for t in turns for c in t.notes), 1)},
        "waiting": [c for c in changes if c.status == "pending"],
        "decided": [c for c in changes if c.status != "pending"],
        "waiting_in": [CALL],
        "discounts": load_price_list().discounts,
        "portal": 42,
        **more,
    }
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    return bytes(render(request, "deal.html", context).body).decode()


def test_nothing_said_or_written_can_become_html() -> None:
    waiting = change(quote=f"{HOSTILE} said", old_value=HOSTILE, new_value=HOSTILE)
    rejected = change("metrics", HOSTILE, new_value=HOSTILE, status="superseded")
    typed = Problem(waiting.id, {"value": HOSTILE}, {"value": "</textarea>" + HOSTILE})
    page = _page([waiting, rejected], typed)
    assert page.count("&lt;script&gt;alert(1)&lt;/script&gt;") >= 15
    assert "<script" not in page
    assert '"><b>' not in page
    assert page.count("</textarea>") == page.count("<textarea")
    assert f'id="words-{waiting.id}"' in page  # found, although it looks like a tag


def test_each_change_stands_next_to_its_words() -> None:
    found, lost = change(quote="said they"), change("metrics", quote="nobody said this")
    old = change("metrics", quote="said", status="superseded")
    page = _page([found, lost, old])
    [_, words, *_, after] = page.split('<div class="row turn')
    assert f'id="words-{found.id}" href="#change-{found.id}"' in words
    assert f'id="change-{found.id}"' in words
    assert "said they</blockquote>" not in page  # they are marked right next to it
    # Without a place in the call, the quote stands in the note.
    assert f'id="change-{lost.id}"' in after
    assert "<blockquote>nobody said this</blockquote>" in after
    replaced = after.split("1 replaced by a newer proposal")[1]
    assert f'id="change-{old.id}"' in replaced
    assert "/decision" not in replaced.split("</details>")[0]


def test_the_page_offers_what_the_field_can_take() -> None:
    page = _page(
        [
            change("stage", old_value="discovery", new_value="demo"),
            change("compelling_event_date", new_value="2027-06-30"),
            change("frameworks", new_value=["iso27001"]),
        ]
    )
    assert '<option value="demo" selected>Demo</option>' in page
    assert 'type="date" value="2027-06-30"' in page
    assert "Comma-separated. Allowed: iso27001, soc2, tisax, gdpr." in page
    assert "3 changes wait for you" in page
    assert "Approve all 3" in page
    assert "Approve all" not in _page([change()])


@pytest.mark.parametrize(
    ("reading", "title", "again", "label"),
    [
        (
            "in_progress",
            "This call is still being read",
            "This call is being read again.",
            "being read",
        ),
        (
            "failed",
            "This call couldn't be read",
            "The last attempt to read this call failed.",
            "reading failed",
        ),
    ],
)
def test_a_call_that_is_not_read_says_so(reading: str, title: str, again: str, label: str) -> None:
    page = _page([], reading=reading)
    assert f"<h2>{title}</h2>" in page
    assert again not in page
    calls = page.split('aria-label="Conversations"')[1].split("</nav>")[0]
    assert calls.count(label) == 2  # next to "1 waiting", and without it

    # What an earlier reading proposed stays, open or not.
    for title, before in (
        ("1 change waits for you", change()),
        ("Nothing to decide", change(status="superseded")),
    ):
        page = _page([before], reading=reading)
        assert f"<h2>{title}</h2>" in page
        assert again in page
        assert (f"<code>dealpilot extract requeue {CALL}</code>" in page) == (reading == "failed")


def test_a_call_that_was_read_can_have_nothing_to_decide() -> None:
    page = _page([])
    assert "<h2>Nothing to decide</h2>" in page
    assert not re.search("be read|being read|reading failed|attempt to read", page)


def test_a_message_stands_where_the_decision_was_made() -> None:
    one = change(status="conflict")
    for kind, outcomes in SAID.items():
        place, end = (f"change-{one.id}", "article") if kind == "change" else (kind, "section")
        for text in outcomes.values():
            page = _page([one], said={place: text})
            assert 'role="status"' in page.split(f'id="{place}"')[1].split(f"</{end}>")[0]
            assert page.count('role="status"') == 1


def test_a_message_is_neither_hidden_nor_put_at_an_open_change() -> None:
    replaced, waiting = change(status="superseded"), change()
    text = SAID["change"]["already_decided"]
    page = _page([replaced, waiting], said={f"change-{replaced.id}": text})
    assert '<details class="margin" open>' in page
    assert '<details class="margin">' in _page([replaced, waiting])
    # Such an address can only be made up: a decision always closes the change.
    assert text not in _page([replaced, waiting], said={f"change-{waiting.id}": text})
