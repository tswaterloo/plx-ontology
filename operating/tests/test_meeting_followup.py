"""Meeting follow-up at its boundaries: the transcript admission (fail closed only without a
usable people guard; unknown formats refused, hr marking), the model-only reading (every item
kept only with its quote found word for word in the lines it cites, an owner only when the
transcript shows who, a due date only with its words; a failed or switched-off model makes
no item; read once per content digest; the series' open items carried forward), who sees a
follow-up through every view (attendees, organiser, same department, owner; hr), that nothing
is sent or written, the evidence that closes an item, nudges, the database rows' provenance
and the N=1/10/60 cardinality.

The model is a test double answering through ``ModelExtractor``'s own ``ask`` (the prompt it
is given, masked, is the one a real model reads): ``LabelModel`` answers each synthetic
meeting's labelled action items (``evals/meeting_followup/labels.json``). The reading's
quality on real meetings is measured on the captured transcripts (a paid run, not here).
Evidence label: isolated-fixture."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from evals import meeting_followup_eval as ev
from integrations import meeting_transcripts as mt
from operating import meeting_followup as mf
from operating.pg import meeting_notes

DANA = "dana.price@plx.example"
SAM = "sam.okafor@plx.example"
PRIYA = "priya.nair@plx.example"
MARCO = "marco.silva@plx.example"
DSN = {"PLX_PG_DSN": "postgresql:///t"}
# test data: the dates the synthetic meetings' words name (meeting id, line) -> (date, words)
DUES = {("ops-2026-11-02", 5): ("2026-11-02", "today"),
        ("ops-2026-11-02", 8): ("2026-11-04", "by Wednesday")}


def _raw(name: str, directory: Path = ev.HERE):
    path = directory / name
    return json.loads(path.read_text()) if path.suffix == ".json" else path.read_text()


def _source(name: str) -> str:
    return "circleback" if "circleback" in name else "granola" if "granola" in name \
        else "teams_vtt"


def _md(mid: str, lines: list[tuple[str, str]], *, attendees=None, start="2026-11-02T14:00:00Z",
        title="Ops weekly") -> str:
    people = attendees or [("Dana Price", DANA), ("Sam Okafor", SAM), ("Priya Nair", PRIYA)]
    body = [f"# {title}", f"Date: {start}", f"Organizer: {people[0][0]} <{people[0][1]}>",
            "Attendees: " + ", ".join(f"{n} <{a}>" for n, a in people[1:]), ""]
    body += [f"[00:{i // 60:02d}:{i % 60:02d}] {w}: {t}" for i, (w, t) in enumerate(lines)]
    return "\n".join(body) + f"\n\n<!-- {mid} -->\n"


def _mention(oid: str) -> str:
    rec = ev.RECORDS[oid]
    return rec.get("name") or rec.get("code") or oid.split(":", 1)[1]


class LabelModel:
    """``ask(system, prompt)``: the labelled action items of the synthetic meeting the
    prompt holds, in the reply shape the system prompt asks for; every prompt kept."""

    def __init__(self, directory: Path = ev.HERE) -> None:
        labels = json.loads((directory / "labels.json").read_text())
        self.by_meeting, self.names, self.prompts = {}, {}, []
        for path in ev.transcripts(directory):
            t = mt.parse(_raw(path.name, directory), source=_source(path.name))
            mid = path.name.split(".")[0]
            self.by_meeting[(t["title"], t["start"][:10])] = (mid, labels[mid]["actions"],
                                                              bool(labels[mid]["hr"]))
            for p in ([t["organizer"]] if t.get("organizer") else []) + t["attendees"]:
                self.names[p["address"]] = p["name"]

    def __call__(self, system: str, prompt: str) -> tuple[str, str]:
        self.prompts.append(prompt)
        got = json.loads(prompt)
        lines = {line["i"]: line for line in got["lines"]}
        mid, gold, hr = self.by_meeting[(got["meeting"]["title"], got["meeting"]["date"])]
        items = []
        for g in gold:
            line = lines[g["line"]]
            name = self.names[g["owner"]]
            said = next((n for n in (g["line"], g["line"] + 1) if n in lines and
                         lines[n]["speaker"] == name), g["line"])
            due = DUES.get((mid, g["line"]))
            items.append({
                "kind": "action", "text": line["text"], "lines": [g["line"], g["line"]],
                "quote": line["text"],
                "owner": {"name": name, "lines": [said, said], "quote": lines[said]["text"]},
                "due": {"date": due[0], "lines": [g["line"], g["line"]], "quote": due[1]}
                if due else None,
                "records": [{"mention": _mention(r), "type": r.split(":")[0]}
                            for r in g["records"]], "sensitive": hr})
        first = got["lines"][0]
        return json.dumps({"summary": [{"text": "The meeting opened.", "lines": [first["i"]] * 2,
                                        "quote": first["text"], "sensitive": hr}],
                           "items": items, "sensitive_meeting": hr}), "0.05"


def scripted(reply: dict) -> mf.ModelExtractor:
    """A model answering ``reply`` to every prompt (its prompts in ``.prompts``)."""
    prompts: list[str] = []

    def ask(system: str, prompt: str) -> tuple[str, str]:
        prompts.append(prompt)
        return json.dumps(reply), "0.10"
    model = mf.ModelExtractor("test", ask=ask)
    model.prompts = prompts
    return model


def _on(value: str = "attendees", least: str = "3"):
    return mock.patch.dict("os.environ", {"PLX_MEETING_STAFF_ACCESS": value,
                                          "PLX_MEETING_DEPARTMENT_MIN_PEOPLE": least})


def _index(rows: dict, shared=()):
    from operating import meeting_audience as ma
    return ma.index_of(rows, shared)


def _row(oid: str, upn: str, dept: str | None, given: str | None = "Pat") -> dict:
    return {"object_id": oid, "upn": upn, "department": dept, "given_name": given,
            "surname": None}


class Base(unittest.TestCase):
    def setUp(self) -> None:
        switch = _on("attendees")
        switch.start()
        self.addCleanup(switch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = mf.FollowUps(self.tmp.name, ev.Guard())
        self.world = ev.World()
        self.labels = LabelModel()
        self.model = mf.ModelExtractor("test", ask=self.labels)

    def ingest(self, name: str, guard=None, model=None):
        return self.store.ingest(_raw(name), guard or ev.Guard(), self.world,
                                 source=_source(name), model=model or self.model)


class AdmissionTest(Base):
    def test_admission_fails_closed_only_without_a_usable_guard(self) -> None:
        name = "ops-2026-11-02.granola.md"
        for guard in (None, type("G", (), {"unavailable": "absent"})(), object()):
            with self.subTest(guard=type(guard).__name__):
                self.assertEqual(self.store.ingest(_raw(name), guard, self.world,
                                                   source="granola", model=self.model),
                                 {"status": "withheld", "reason": "people_exclusion_unavailable"})
        self.assertEqual(self.store.all(), [])
        self.assertEqual(self.labels.prompts, [])   # nothing read for it
        # Owner 2026-12-13: an excluded or undecided attendee withholds nothing
        for code, guard in (("excluded_person", ev.Guard(excluded={SAM})),
                            ("undecided_person", ev.Guard(domain="elsewhere.example"))):
            with self.subTest(code), tempfile.TemporaryDirectory() as tmp:
                store = mf.FollowUps(tmp, guard)
                self.assertEqual(store.ingest(_raw(name), guard, ev.World(), source="granola",
                                              model=self.model)["status"], "kept")
                self.assertEqual(len(store.all()), 1)

    def test_unknown_formats_refused(self) -> None:
        for raw in ("WEBVTT\n\n00:00.000 --> 00:01.000\n<v A>hi</v>", "just some prose",
                    b"\xff\xfe", {"title": "x"}, 42, '{"transcript": "nope"}'):
            with self.subTest(raw=str(raw)[:20]):
                with self.assertRaises(mt.TranscriptRefused):
                    mt.parse(raw)

    def test_markings(self) -> None:
        """The model decides sensitivity (owner 2026-12-17): its labelled HR one-on-one is
        restricted, the ops meeting is not; a parsed transcript is restricted until read."""
        self.ingest("hr-2026-11-04.granola.md")
        self.ingest("ops-2026-11-02.granola.md")
        marks = {r["meeting"]["title"]: r["meeting"]["markings"] for r in self.store.all()}
        self.assertEqual(marks["1:1 Sam / Hannah"], ["hr", "meeting", "pii"])
        self.assertEqual(marks["Ops weekly"], ["meeting"])
        self.assertEqual(mt.markings({"title": "x", "cues": [
            {"text": "I'll raise a PO for the freight."}]}), ["hr", "meeting", "pii"])
        self.assertFalse(hasattr(mt, "SENSITIVE"))   # no phrase rule left


class UnderstandTest(Base):
    LINES = [("Dana Price", "Sam, can you ship SO 104511 on Thursday?"),
             ("Sam Okafor", "Yes, I will ship it Thursday morning."),
             ("Priya Nair", "So I can see the batch cards here if I click this."),
             ("Dana Price", "Let's go with Gulf Coast Starch for November.")]

    def transcript_reply(self, **over) -> dict:
        reply = {
            "summary": [{"text": "Shipping and the November buy.", "lines": [0, 0],
                         "quote": "can you ship SO 104511"},
                        {"text": "Made up.", "lines": [2, 2], "quote": "words never said"}],
            "items": [
                {"kind": "action", "text": "Sam ships SO 104511 on Thursday.",
                 "lines": [0, 1], "quote": "ship SO 104511 on Thursday? Yes, I will ship",
                 "owner": {"name": "Sam Okafor", "lines": [1, 1], "quote": "I will ship it"},
                 "due": {"date": "2026-11-05", "lines": [1, 1], "quote": "Thursday morning"},
                 "records": [{"mention": "104511", "type": "SalesOrder"},
                             {"mention": "Andean Ingredients", "type": "Supplier"}]},
                {"kind": "decision", "text": "Buy from Gulf Coast Starch.", "lines": [3, 3],
                 "quote": "go with Gulf Coast Starch"},
                {"kind": "action", "text": "Priya will review batch cards.", "lines": [2, 2],
                 "quote": "Priya will review the batch cards"},
                {"kind": "risk", "text": "x", "lines": [99, 99], "quote": "anything at all"},
                {"kind": "promise", "text": "x", "lines": [0, 0], "quote": "can you ship"}]}
        reply.update(over)
        return reply

    def test_only_quoted_items_are_kept_each_cited_to_its_line(self) -> None:
        model = scripted(self.transcript_reply())
        self.store.ingest(_md("u1", self.LINES), ev.Guard(), self.world, model=model)
        (record,) = self.store.all()
        self.assertEqual(record["extraction"]["status"], "read")
        self.assertEqual(record["extraction"]["dropped"],
                         {"summary_unquoted": 1, "item_unquoted": 2, "item_malformed": 1})
        self.assertEqual(record["summary"], "Shipping and the November buy.")
        self.assertEqual([d["text"] for d in record["decisions"]], ["Buy from Gulf Coast Starch."])
        (action,) = record["actions"]
        self.assertRegex(action["citations"][0], r"^transcript://markdown/.+#t=00:00:00$")
        self.assertEqual(action["quote"], "ship SO 104511 on Thursday? Yes, I will ship")
        self.assertEqual((action["owner"]["address"], action["owner_basis"]), (SAM, "speaker"))
        self.assertEqual((action["due"], action["due_basis"]), ("2026-11-05", "Thursday morning"))
        # a record the model named but the lines never say is not linked
        self.assertEqual([(lk["value"], lk["status"], lk.get("object_id"))
                          for lk in action["records"]],
                         [("104511", "linked", "SalesOrder:104511")])
        self.assertEqual(record["extraction"]["cost_usd"], "0.1000")

    def test_an_owner_only_when_the_transcript_shows_who(self) -> None:
        # a transcript with no speaker names (the tenant's attribution off)
        raw = {"title": "Ops weekly", "date": "2026-11-02T14:00:00Z",
               "organizer": {"name": "Dana Price", "email": DANA},
               "attendees": [{"name": "Sam Okafor", "email": SAM},
                             {"name": "Priya Nair", "email": PRIYA}],
               "transcript": [{"timestamp": i, "text": t}
                              for i, (_w, t) in enumerate(self.LINES)]}
        reply = self.transcript_reply(summary=[], items=[
            # "I will" with no speaker label shows nobody
            {"kind": "action", "text": "Ship it.", "lines": [1, 1], "quote": "I will ship it",
             "owner": {"name": "Sam Okafor", "lines": [1, 1], "quote": "I will ship it"}},
            # the name said with the task shows who
            {"kind": "action", "text": "Sam ships.", "lines": [0, 0], "quote": "Sam, can you ship",
             "owner": {"name": "Sam Okafor", "lines": [0, 0], "quote": "Sam, can you ship"}},
            # a name that is nobody in the meeting stays a name said
            {"kind": "action", "text": "Jesse plans.", "lines": [0, 0],
             "quote": "can you ship SO 104511",
             "owner": {"name": "Jesse", "lines": [0, 0], "quote": "can you ship SO 104511"}},
            # a due date whose words are not in its line is no due date
            {"kind": "action", "text": "Go with it.", "lines": [3, 3],
             "quote": "go with Gulf Coast Starch",
             "due": {"date": "2026-11-30", "lines": [3, 3], "quote": "end of month"}}])
        self.store.ingest(raw, ev.Guard(), self.world, source="json", model=scripted(reply))
        (record,) = self.store.all()
        got = [(a.get("owner") or {}).get("address") for a in record["actions"]]
        self.assertEqual(got, [None, SAM, None, None])
        self.assertEqual(record["actions"][1]["owner_basis"], "named")
        self.assertEqual(record["actions"][2]["owner_named"], "Jesse")
        self.assertIsNone(record["actions"][3]["due"])
        self.assertFalse(record["extraction"]["speaker_names"])
        self.assertEqual(record["extraction"]["dropped"],
                         {"owner_not_shown": 1, "owner_not_in_meeting": 1, "due_unquoted": 1})
        rows = {r["text"]: r for r in meeting_notes.rows_of({**record, "meeting": {
            **record["meeting"], "handle": "meeting-transcript://x@g-1"}})}
        self.assertEqual(rows["Ship it."]["owner_basis"], "unassigned")

    def test_no_model_or_a_failed_one_makes_no_item_and_says_so(self) -> None:
        raw = _md("u3", self.LINES)
        self.assertEqual(self.store.ingest(raw, ev.Guard(), self.world, model=None)["read"], "off")
        (record,) = self.store.all()
        self.assertEqual((record["extraction"]["status"], record["actions"]), ("off", []))
        self.assertIn("model is off", record["summary"])
        calls = []

        def broken(system, prompt):
            calls.append(1)
            return None, None
        failing = mf.ModelExtractor("test", ask=broken)
        got = self.store.ingest(raw, ev.Guard(), self.world, model=failing)
        self.assertEqual((got["read"], got["reason"]), ("failed", "no_reply"))
        self.assertEqual(self.store.all()[0]["decisions"], [])
        # tried again only after RETRY_SECONDS
        self.assertEqual(self.store.ingest(raw, ev.Guard(), self.world, model=failing)["status"],
                         "unchanged")
        self.assertEqual(len(calls), 1)
        with mock.patch.object(mf, "RETRY_SECONDS", -1):
            self.assertEqual(self.store.ingest(raw, ev.Guard(), self.world,
                                               model=scripted(self.transcript_reply()))["read"],
                             "read")
        self.assertEqual(mf.default_model({"PLX_MEETING_MODEL": "off"}), None)
        self.assertEqual(mf.default_model({}).model, mf.DEFAULT_MODEL)

    def test_read_once_per_content_and_again_when_it_changes(self) -> None:
        model = scripted(self.transcript_reply())
        raw = _md("u4", self.LINES)
        self.assertEqual(self.store.ingest(raw, ev.Guard(), self.world, model=model)["status"],
                         "kept")
        for _ in range(3):
            self.assertEqual(self.store.ingest(raw, ev.Guard(), self.world, model=model,
                                               handle="meeting-transcript://x@g-2")["status"],
                             "unchanged")
        self.assertEqual(len(model.prompts), 1)
        self.assertEqual(self.store.all()[0]["meeting"]["handle"], "meeting-transcript://x@g-2")
        # the same meeting's transcript regenerated (its words changed): read again
        changed = raw.replace("Sam, can you ship", "Sam, could you ship")
        self.assertEqual(self.store.ingest(changed, ev.Guard(), self.world, model=model)["status"],
                         "kept")
        self.assertEqual(len(model.prompts), 2)

    def test_the_model_reads_card_numbers_masked(self) -> None:
        shown = "Charge it to card •••• •••• " \
                "•••• 1111"
        model = scripted({"items": [{"kind": "risk", "text": "A card was read out.",
                                     "lines": [0, 0], "quote": shown}]})
        raw = _md("u5", [("Dana Price", "Charge it to card 4111 1111 1111 1111 for the deposit.")])
        self.store.ingest(raw, ev.Guard(), self.world, model=model)
        self.assertNotIn("4111111111111111", "".join(c for c in model.prompts[0] if c.isdigit()))
        self.assertEqual([r["quote"] for r in self.store.all()[0]["risks"]], [shown])

    def test_a_long_transcript_is_read_whole_in_parts(self) -> None:
        lines = [("Dana Price", f"Line number {i} of the long meeting.") for i in range(60)]
        seen: list[int] = []

        def ask(system, prompt):
            got = json.loads(prompt)
            seen.extend(line["i"] for line in got["lines"])
            first = got["lines"][0]
            return json.dumps({"items": [{"kind": "question", "text": f"Part {got['part']}",
                                          "lines": [first["i"]] * 2,
                                          "quote": first["text"]}]}), "0.01"
        with mock.patch.object(mf, "PART_CHARS", 400):
            self.store.ingest(_md("u6", lines), ev.Guard(), self.world,
                              model=mf.ModelExtractor("test", ask=ask))
        (record,) = self.store.all()
        self.assertEqual(seen, list(range(60)))          # every line read, once
        parts = record["extraction"]["parts"]
        self.assertGreater(parts, 1)
        self.assertEqual(len(record["questions"]), parts)
        from decimal import Decimal
        self.assertEqual(record["extraction"]["cost_usd"], str(Decimal("0.0100") * parts))

    def test_the_series_open_items_are_carried_and_closed_by_a_later_meeting(self) -> None:
        self.ingest("ops-2026-11-02.granola.md")
        first = next(r for r in self.store.all() if r["meeting"]["start"].startswith("2026-11-02"))
        priya = next(a for a in first["actions"] if a["owner"]["address"] == PRIYA)
        nxt = _md("ops-next", [("Priya Nair", "I emailed Northfield Bakery the new date already."),
                               ("Dana Price", "Good, thanks.")],
                  attendees=[("Dana Price", DANA), ("Marco Silva", MARCO),
                             ("Priya Nair", PRIYA), ("Sam Okafor", SAM)],   # the same people
                  start="2026-11-09T14:00:00Z", title="Ops weekly")
        model = scripted({"items": [], "carried": [
            {"id": priya["id"], "status": "done", "text": "Priya emailed the new date.",
             "lines": [0, 0], "quote": "I emailed Northfield Bakery"},
            {"id": "a_not_an_open_item", "status": "done", "text": "x", "lines": [1, 1],
             "quote": "Good, thanks."}]})
        got = self.store.ingest(nxt, ev.Guard(), self.world, model=model)
        self.assertEqual(got["carried"], 1)
        given = json.loads(model.prompts[0])["earlier_open_items"]
        self.assertEqual({e["id"] for e in given}, {a["id"] for a in first["actions"]})
        closed = next(a for a in self.store.get(first["meeting"]["meeting_id"])["actions"]
                      if a["id"] == priya["id"])
        self.assertEqual(closed["status"], "done")
        self.assertEqual(closed["evidence"][0]["quote"], "I emailed Northfield Bakery")
        self.assertTrue(closed["evidence"][0]["source"].endswith("#t=00:00:00"))


class CarryAudienceTest(Base):
    def test_a_series_carries_only_between_meetings_of_the_same_people(self) -> None:
        """A manager's recurring 1:1 is one title with different reports: nothing of
        Sam's meeting reaches Priya's reading, nor is Priya's written into Sam's record."""
        def one(mid, who, start):
            return _md(mid, [("Dana Price", f"{who[0]}, can you send the summary today?"),
                             (who[0], "Yes, I will send it.")],
                       attendees=[("Dana Price", DANA), who], start=start, title="1:1")
        reply = {"items": [{"kind": "action", "text": "Send the summary.", "lines": [0, 1],
                            "quote": "can you send the summary today?"}]}
        self.store.ingest(one("s1", ("Sam Okafor", SAM), "2026-11-02T14:00:00Z"), ev.Guard(),
                          self.world, model=scripted(reply))
        (sams,) = self.store.all()
        model = scripted({"items": [], "carried": [
            {"id": sams["actions"][0]["id"], "status": "done", "text": "Done.",
             "lines": [1, 1], "quote": "Yes, I will send it."}]})
        got = self.store.ingest(one("p1", ("Priya Nair", PRIYA), "2026-11-09T14:00:00Z"),
                                ev.Guard(), self.world, model=model)
        self.assertEqual(got["carried"], 0)
        self.assertEqual(json.loads(model.prompts[0])["earlier_open_items"], [])
        held = self.store.get(sams["meeting"]["meeting_id"])
        self.assertEqual((held["actions"][0]["status"], held["actions"][0].get("updates")),
                         ("open", None))
        # the same two people next week: carried
        model = scripted({"items": []})
        self.store.ingest(one("s2", ("Sam Okafor", SAM), "2026-11-16T14:00:00Z"), ev.Guard(),
                          self.world, model=model)
        self.assertEqual([e["id"] for e in json.loads(model.prompts[0])[
            "earlier_open_items"]], [sams["actions"][0]["id"]])


class ShowTest(Base):
    def setUp(self) -> None:
        super().setUp()
        for name in ("ops-2026-11-02.granola.md", "ops-2026-11-09.granola.md",
                     "hr-2026-11-04.granola.md", "qa-2026-11-03.circleback.json"):
            self.assertEqual(self.ingest(name)["status"], "kept")
        self.by_title = {(r["meeting"]["title"], r["meeting"]["start"][:10]): r
                         for r in self.store.all()}
        self.hr = self.by_title[("1:1 Sam / Hannah", "2026-11-04")]
        self.ops = self.by_title[("Ops weekly", "2026-11-02")]

    def test_who_sees_a_meeting_by_the_one_switch(self) -> None:
        idx = _index({"o-dana": _row("o-dana", DANA, "Operations"),
                      "o-lee": _row("o-lee", "lee.ops@plx.example", "Operations"),
                      "o-kim": _row("o-kim", "kim.sales@plx.example", "Sales"),
                      "o-sam": _row("o-sam", SAM, "Operations"),
                      "o-marco": _row("o-marco", MARCO, "Purchasing"),
                      "o-priya": _row("o-priya", PRIYA, "Purchasing"),
                      # an account with no person's name (a shared or service account)
                      "o-box": _row("o-box", "ops.box@plx.example", "Operations", None)})
        sam = mf.Viewer.of([], [], SAM)
        peer = mf.Viewer.of([], [], "lee.ops@plx.example")      # Dana's department
        other = mf.Viewer.of([], [], "kim.sales@plx.example")   # another department
        box = mf.Viewer.of([], [], "ops.box@plx.example")       # no person behind it
        owner = mf.Viewer(owner=True)
        cases = {"off": (False, False, False, False),
                 "attendees": (True, False, False, False),
                 "department": (True, True, False, False),
                 "anything else": (False, False, False, False)}
        for value, want in cases.items():
            with self.subTest(switch=value), _on(value):
                self.assertEqual(tuple(mf.visible(self.ops, v, departments=idx)
                                       for v in (sam, peer, other, box)), want)
                self.assertTrue(mf.visible(self.ops, owner, departments=idx))
        # the department rule needs a meeting of at least min_people (default 3)
        with _on("department", "5"):
            self.assertFalse(mf.visible(self.ops, peer, departments=idx))   # 4 people
        with _on("department"):
            two = {**self.ops, "meeting": {**self.ops["meeting"], "attendees": [
                {"name": "Sam Okafor", "address": SAM}]}}
            self.assertTrue(mf.visible(two, sam, departments=idx))           # its own people
            self.assertFalse(mf.visible(two, peer, departments=idx))         # a 1:1: no one
            # a shared account in the meeting grants nobody its department
            boxed = {**self.ops, "meeting": {**self.ops["meeting"], "organizer": {
                "name": "Ops Box", "address": "ops.box@plx.example"}, "attendees": [
                {"name": "Kim", "address": "kim.sales@plx.example"},
                {"name": "Marco", "address": MARCO}]}}
            self.assertFalse(mf.visible(boxed, peer, departments=idx))
            # hr: the department grants nothing without the hr marking
            hr_idx = _index({"o-sam": _row("o-sam", SAM, "Operations"),
                             "o-lee": _row("o-lee", "lee.ops@plx.example", "Operations"),
                             "o-h": _row("o-h", "hannah.cole@plx.example", "Operations"),
                             "o-x": _row("o-x", "x3@plx.example", "Operations")})
            self.assertFalse(mf.visible(self.hr, peer, departments=hr_idx))
        self.assertIsNone(mf.page(self.hr, mf.Viewer.of([], ["finance"], SAM), self.world))
        self.assertIsNotNone(mf.page(self.hr, mf.Viewer.of([], ["hr"], SAM), self.world))
        nxt = {**self.hr["meeting"], "start": "2026-11-11T18:00:00Z"}
        self.assertEqual(mf.carried_items(self.store, nxt, mf.Viewer.of([], ["finance"], SAM)),
                         [])

    def test_my_items_only_for_the_person_and_the_organiser(self) -> None:
        priya, dana = mf.Viewer.of([], [], PRIYA), mf.Viewer.of([], [], DANA)
        mine = mf.my_items(self.store, priya)
        self.assertTrue(mine)
        self.assertTrue(all(a["owner"]["address"] == PRIYA for a in mine))
        self.assertEqual(len(mf.my_items(self.store, dana, PRIYA)), len(mine))  # organiser
        self.assertEqual(mf.my_items(self.store, mf.Viewer.of([], [], SAM), PRIYA), [])

    def test_page_prepares_work_and_nothing_sends_or_writes(self) -> None:
        dana = mf.Viewer.of([], [], DANA)
        sent = mock.Mock(side_effect=AssertionError("sent"))
        with mock.patch("operating.card_actions.ActionDesk.confirm", sent), \
                mock.patch("operating.write_intents.WriteDesk.prepare", sent), \
                mock.patch("operating.write_intents.WriteDesk.execute", sent, create=True):
            pages = [mf.page(r, dana, self.world) for r in self.store.all()]
        for p in filter(None, pages):
            self.assertEqual((p["sent"], p["writes"]), (False, 0))
            for a in p["actions"]:
                self.assertEqual((a["prepared"]["sent"], a["prepared"]["writes"]), (False, 0))
                self.assertTrue(a["prepared"]["citations"])
        self.assertLessEqual({t for t, _ in self.world.calls}, {
            "plx.find", "plx.object", "plx.around", "plx.documents"})   # reads only
        self.assertEqual(sorted(p.name for p in Path(self.tmp.name).iterdir()),
                         [mf.STORE_DIR])


class TrackTest(Base):
    def test_evidence_closes_items_and_nudges_go_to_the_owner(self) -> None:
        self.ingest("ops-2026-11-02.granola.md")
        record = self.store.all()[0]
        email = {a["owner"]["address"]: a for a in record["actions"]}[PRIYA]
        self.world.edges = [
            {"from": "PurchaseOrder:PO100999", "to": "Supplier:S1",
             "link_type": "PurchaseOrder.ordered_from", "tier": "verified"},
            {"from": "Shipment:SH1", "to": "SalesOrder:104511", "link_type": "Shipment.ships",
             "tier": "verified", "l1_handle": "fixture://Shipment:SH1"}]
        records = dict(ev.RECORDS)
        records["PurchaseOrder:PO100999"] = {"values": [ev._v("order_date", "2026-11-03",
                                                              "PurchaseOrder:PO100999")]}
        self.world.records = records
        before = mf.track(self.store, mf.Evidence(None), date(2026, 11, 3))
        self.assertEqual((before["open"], before["overdue"], before["done"]), (2, 1, 0))
        self.assertEqual({(n["kind"], n["owner"]) for n in mf.nudges(self.store,
                                                                     date(2026, 11, 3))},
                         {("due_soon", MARCO), ("overdue", PRIYA)})
        journal = [{"card_id": "meeting:" + email["id"], "status": "sent", "at": "t"}]
        counts = mf.track(self.store, mf.Evidence(self.world, journal), date(2026, 11, 6))
        self.assertEqual(counts["done"], 3, self.store.all()[0]["actions"])
        self.assertEqual(mf.nudges(self.store, date(2026, 11, 6)), [])


class PublishTest(Base):
    def test_rows_carry_their_transcript_and_memory_takes_the_owners_items(self) -> None:
        guard = ev.Guard()
        guard.object_id_of = lambda a: {SAM: "11111111-2222-3333-4444-555555555555"}.get(a)
        self.store.ingest(_raw("ops-2026-11-02.granola.md"), guard, self.world, source="granola",
                          model=self.model, handle="meeting-transcript://o/m/t@gen-7")
        self.store.ingest(_md("x1", UnderstandTest.LINES), guard, self.world, model=None,
                          handle="meeting-transcript://o/m/u@gen-8")   # not read: no row
        self.store.ingest(_raw("qa-2026-11-03.circleback.json"), guard, self.world,
                          source="circleback", model=self.model)       # an export: no handle
        rows = [r for rec in self.store.all() for r in meeting_notes.rows_of(rec)]
        self.assertTrue(rows)
        self.assertEqual({r["handle"] for r in rows}, {"meeting-transcript://o/m/t@gen-7"})
        self.assertEqual({r["kind"] for r in rows}, {"summary", "action"})
        self.assertTrue(all(set(r) == set(meeting_notes.COLUMNS) for r in rows))

        class Writer:
            def __init__(self):
                self.kept = []

            def remember_for(self, person, **item):
                self.kept.append((person, item))
                return len(self.kept)
        writer = Writer()
        counts = mf.commitments(self.store, writer)
        sams = [a for r in self.store.all() for a in r["actions"]
                if (a.get("owner") or {}).get("address") == SAM]
        actions = sum(len(r["actions"]) for r in self.store.all())
        self.assertTrue(sams)
        self.assertEqual((counts["kept"], counts["no_owner_id"]), (len(sams), actions - len(sams)))
        self.assertEqual({(p, i["kind"], i["source"]) for p, i in writer.kept},
                         {("11111111-2222-3333-4444-555555555555", "commitment", "meeting")})
        # the person the item is about is named by their object id, which the people
        # exclusion decides, never by an address a guard without the directory cannot
        # (12-18: every owned item since 11-25 refused as undecidable)
        self.assertEqual({tuple(i["people"]) for _p, i in writer.kept},
                         {("11111111-2222-3333-4444-555555555555",)})
        from operator_api import work_log as wl

        class IdsOnly:   # the learning job's guard: object ids and the tenant's mail domain
            unavailable = None

            def is_excluded(self, value):
                return value == "99999999-2222-3333-4444-555555555555"

            def decides(self, address):
                return False

            def known_domains(self):
                return frozenset({SAM.rsplit("@", 1)[1]})
        self.assertTrue(wl._person_excluded(IdsOnly(), SAM))     # an address: undecidable
        self.assertFalse(wl._person_excluded(IdsOnly(), "11111111-2222-3333-4444-555555555555"))
        self.assertTrue(wl._person_excluded(IdsOnly(), "99999999-2222-3333-4444-555555555555"))
        ops = next(i for _p, i in writer.kept if i["citations"][0]["label"].startswith("Ops"))
        self.assertEqual(ops["citations"][0]["handle"], "meeting-transcript://o/m/t@gen-7")
        self.assertEqual(mf.commitments(self.store, writer)["unchanged"], len(sams))  # once
        self.assertEqual(len(writer.kept), len(sams))
        with _on("off"):   # staff read no meeting: nothing of one goes to their memory
            self.assertEqual(mf.commitments(self.store, Writer()),
                             {"status": "staff_access_off"})


class CardinalityTest(unittest.TestCase):
    def test_n_1_10_60(self) -> None:
        lines = [("Dana Price", "Sam, can you ship SO 104511 on Thursday?"),
                 ("Sam Okafor", "Yes."),
                 ("Priya Nair", "I'll email Northfield Bakery today with the new date.")]
        model = scripted({"items": [
            {"kind": "action", "text": "Ship it.", "lines": [0, 1], "quote": "Thursday? Yes.",
             "owner": {"name": "Sam Okafor", "lines": [0, 1], "quote": "Thursday? Yes."}},
            {"kind": "action", "text": "Email Northfield.", "lines": [2, 2],
             "quote": "I'll email Northfield Bakery",
             "owner": {"name": "Priya Nair", "lines": [2, 2], "quote": "I'll email Northfield"}}]})
        for n in (1, 10, 60):
            with self.subTest(n=n), tempfile.TemporaryDirectory() as tmp:
                exports = Path(tmp) / mf.EXPORTS_DIR
                exports.mkdir()
                for i in range(n):
                    (exports / f"m{i:03d}.granola.md").write_text(_md(f"m{i}", lines, start=(
                        f"2026-10-{1 + i % 28:02d}T{10 + i // 28:02d}:00:00Z"),
                        title=f"Meeting {i}"))
                started = time.monotonic()
                report = mf.run(tmp, ev.Guard(), ev.World(), model=model)
                self.assertLess(time.monotonic() - started, 0.5 * n + 2)
                self.assertEqual(report["counts"], {"kept:read": n})
                store = mf.FollowUps(tmp, ev.Guard())
                actions = [a["id"] for r in store.all() for a in r["actions"]]
                self.assertEqual((len(actions), len(set(actions))), (2 * n, 2 * n))
                self.assertEqual(mf.run(tmp, ev.Guard(), ev.World(), model=model)["counts"],
                                 {"unchanged": n})


class DoorTest(unittest.TestCase):
    """The department rule where the item gate and the staff scope decide (the guarded
    view's own test: ``test_business_staff.MeetingsThroughTheDoor``)."""

    def test_every_employee_holds_the_organizer_units_the_item_rule_decides(self) -> None:
        from operating import staff_scope
        own = "aaaaaaaa-0000-4000-8000-0000000000c1"
        other = "aaaaaaaa-0000-4000-8000-0000000000d1"
        got = staff_scope.staff_grants([f"meetings:organizer:{other}",
                                        f"meetings:calendar:{other}"], {}, own=own,
                                       excluded=lambda people: False)
        self.assertTrue(got[f"meetings:organizer:{other}"])
        self.assertFalse(got[f"meetings:calendar:{other}"])     # a calendar stays its own
        self.assertFalse(staff_scope.staff_grants([f"meetings:organizer:{other}"], {}, own="",
                                                  excluded=lambda p: False)[
            f"meetings:organizer:{other}"])                      # no employee: nothing

    def test_the_reader_side_of_the_view_by_the_one_switch(self) -> None:
        from types import SimpleNamespace
        from operating.pg import business_comms
        idx = _index({"o-c": _row("o-c", "cara@plx.example", "Warehouse")})
        who = SimpleNamespace(actor=object(), full_read=None,
                              source_identities=frozenset({"cara@plx.example", "o-c"}))
        runtime = SimpleNamespace(employee_gate=SimpleNamespace(entitlement=lambda a: who))
        own = ["cara@plx.example", "o-c"]
        want = {"off": {"ids": []}, "attendees": {"ids": own},
                "department": {"ids": own, "dept_ids": own, "person": {
                    "cara@plx.example": "o-c", "o-c": "o-c"}, "min": 3},
                "on": {"ids": []}}
        for value, side in want.items():
            with self.subTest(switch=value), _on(value), \
                    mock.patch("operating.meeting_audience.index", return_value=idx):
                self.assertEqual(business_comms.transcript_reader(runtime, object()),
                                 {"full": False, **side})

    def test_a_meeting_counts_only_indexed_persons_toward_the_minimum(self) -> None:
        from operating import meeting_audience as ma
        idx = _index({"o-a": _row("o-a", "a@plx.example", "Warehouse"),
                      "o-b": _row("o-b", "b@plx.example", "Sales"),
                      "o-c": _row("o-c", "c@plx.example", "Finance"),
                      "o-l": _row("o-l", "label@plx.example", "IT", None),
                      "o-s": _row("o-s", "shared@plx.example", "IT")},
                     shared={"shared@plx.example"})
        one_to_one = ["a@plx.example", "b@plx.example"]
        with _on("department"):
            for extra in (["room.boardroom@plx.example"],      # a room
                          ["guest@outside.example"],           # a guest
                          ["shared@plx.example"],              # a shared mailbox
                          ["label@plx.example"],               # an account with no name
                          ["o-a", "o-b"]):                     # the same two by object id
                with self.subTest(extra=extra):
                    self.assertEqual(ma.people_count(one_to_one + extra, idx), 2)
                    self.assertEqual(ma.meeting_departments(one_to_one + extra, idx),
                                     frozenset())
            three = one_to_one + ["c@plx.example"]
            self.assertEqual(ma.people_count(three + ["o-c"], idx), 3)
            self.assertEqual(ma.meeting_departments(three, idx),
                             {"department:warehouse", "department:sales",
                              "department:finance"})
            self.assertEqual(ma.departments_of(["label@plx.example", "shared@plx.example"],
                                               idx), frozenset())   # nor take one
        with _on("department", "2"):
            self.assertEqual(ma.meeting_departments(one_to_one, idx),
                             {"department:warehouse", "department:sales"})

    def test_the_item_gate_opens_a_transcript_to_a_department_peer_only(self) -> None:
        from types import SimpleNamespace
        from operating.case_runtime import CaseRuntime
        runtime = SimpleNamespace(people_exclusion=ev.Guard())
        acl = {"status": "derived", "kind": "meeting_participants",
               "identities": ["bob@plx.example", "aaaaaaaa-0000-4000-8000-0000000000b1"]}
        acl = {**acl, "identities": [*acl["identities"], "ann@plx.example",
                                     "xavier@plx.example"]}   # 3 people
        depts = _index({"aaaaaaaa-0000-4000-8000-0000000000b1": _row(
            "aaaaaaaa-0000-4000-8000-0000000000b1", "bob@plx.example", "Warehouse"),
            "o-c": _row("o-c", "cara@plx.example", "Warehouse"),
            "o-d": _row("o-d", "dan@plx.example", "Sales"),
            "o-a": _row("o-a", "ann@plx.example", None),
            "o-x": _row("o-x", "xavier@plx.example", "Ops")})

        def allows(reader: str, acl=acl) -> bool:
            who = SimpleNamespace(actor=object(), source_identities=frozenset({reader}))
            with mock.patch("operating.meeting_audience.index", return_value=depts):
                return CaseRuntime._staff_item_allows(runtime, who, "meeting-transcript", acl,
                                                      {})
        switch = _on("department")
        switch.start()
        self.addCleanup(switch.stop)
        self.assertTrue(allows("cara@plx.example"))
        for value in ("off", "attendees"):
            with self.subTest(switch=value), _on(value):
                self.assertFalse(allows("cara@plx.example"))
        with _on("department"):
            self.assertFalse(allows("cara@plx.example", {**acl, "identities": acl[
                "identities"][:2]}))   # a 1:1 (Bob's id and address: one person)
            # Cara moves to sales: the gate reads the live index, as the view does
            moved = _index({**{k: v for k, v in {
                "aaaaaaaa-0000-4000-8000-0000000000b1": _row(
                    "aaaaaaaa-0000-4000-8000-0000000000b1", "bob@plx.example", "Warehouse"),
                "o-a": _row("o-a", "ann@plx.example", None),
                "o-x": _row("o-x", "xavier@plx.example", "Ops")}.items()},
                "o-c": _row("o-c", "cara@plx.example", "Sales")})
            who = SimpleNamespace(actor=object(), source_identities=frozenset(
                {"cara@plx.example"}))
            with mock.patch("operating.meeting_audience.index", return_value=moved):
                self.assertFalse(CaseRuntime._staff_item_allows(
                    runtime, who, "meeting-transcript", acl, {}))
        # the attendee rule of the item gate follows the switch too
        from operating import meeting_audience as ma
        bob = SimpleNamespace(item_acl_allows=lambda a, statuses: True)
        for value, want in (("off", False), ("attendees", True), ("department", True)):
            with self.subTest(attendee=value), _on(value):
                self.assertEqual(ma.item_allows(bob, acl, ("derived",)), want)
        self.assertFalse(allows("dan@plx.example"))
        self.assertFalse(allows("eve@plx.example"))                         # no department
        self.assertFalse(allows("cara@plx.example", {**acl, "status": "partial"}))
        self.assertFalse(allows("cara@plx.example", {**acl, "kind": "mailbox_owner"}))
        with mock.patch.dict("os.environ", {"PLX_STAFF_SCOPE": "off"}):
            self.assertFalse(allows("cara@plx.example"))


class TeamsJoinAndCycleTest(unittest.TestCase):
    ORG = "aaaaaaaa-0000-4000-8000-000000000001"

    def _event(self, mailbox, is_org, attendees):
        return {"ical_uid": "uid-1", "mailbox": mailbox, "is_organizer": is_org,
                "organizer": {"name": "Dana Price", "address": DANA},
                "attendees": [{"name": n, "address": a} for n, a in attendees]}

    def _row(self):
        return {"source": "graph_meeting_transcript", "ical_uid": "uid-1",
                "organizer": self.ORG, "meeting_id": "m1", "subject": "Ops weekly",
                "meeting_start": "2026-11-02T14:00:00Z",
                "cues": [{"start": "00:00:05.000", "speaker": "Dana Price",
                          "text": "Sam, can you ship SO 104511 on Thursday?"},
                         {"start": "00:00:09.000", "speaker": "Sam Okafor", "text": "Yes."}]}

    def test_join_admits_on_one_answer_and_fails_closed_otherwise(self) -> None:
        sam = [("Sam Okafor", SAM)]
        joined, _ = mf.join_teams([self._row()], [
            self._event(self.ORG, True, sam), self._event("other", False, [])])
        self.assertEqual(len(joined), 1)
        joined, withheld = mf.join_teams([self._row()], [
            self._event("a", False, sam), self._event("b", False, [])])
        self.assertEqual((joined, withheld["attendees_ambiguous"]), ([], 1))
        joined, withheld = mf.join_teams([self._row()], [])
        self.assertEqual((joined, withheld["attendees_unjoined"]), ([], 1))
        with tempfile.TemporaryDirectory() as tmp:
            store = mf.FollowUps(tmp, ev.Guard())
            self.assertEqual(store.ingest(self._row(), ev.Guard(), ev.World(),
                                          source="teams_vtt", model=None)["status"], "kept")
            (record,) = store.all()
            self.assertTrue(mf.visible(record, mf.Viewer(owner=True)))
            self.assertFalse(mf.visible(record, mf.Viewer.of([], [], SAM), departments={}))

    def test_cycle_is_a_no_op_without_transcripts_or_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            out = mf.cycle(tmp, lambda *a: calls.append(a) or {}, people=ev.Guard())
            self.assertEqual(out, {"skipped": "no_transcripts"})
            self.assertEqual((calls, list(Path(tmp).iterdir())), ([], []))
            (Path(tmp) / mf.EXPORTS_DIR).mkdir()
            (Path(tmp) / mf.EXPORTS_DIR / "a.granola.md").write_text(
                (ev.HERE / "ops-2026-11-02.granola.md").read_text())
            out = mf.cycle(tmp, ev.World(), people=ev.Guard(), today=date(2026, 11, 3),
                           environ={"PLX_MEETING_MODEL": "off", "PLX_PG_DSN": "dbname=nowhere"})
            self.assertEqual(out["counts"], {"kept:off:model_off": 1})
            self.assertEqual(out["published"]["status"], "failed")   # said, never silent
            self.assertNotIn("commitments", out)   # the learning job writes them
            self.assertEqual((out["sent"], out["writes"]), (False, 0))


    # ------------------------------------------------------------ publishing on the box

    def _store_with(self, tmp: str, people: object) -> "mf.FollowUps":
        store = mf.FollowUps(tmp, ev.Guard())
        store.ingest(_raw("ops-2026-11-02.granola.md"), ev.Guard(), ev.World(),
                     source="granola", model=None)
        return mf.FollowUps(tmp, people)

    def test_publish_needs_the_writer_named_and_uses_it(self) -> None:
        """No PLX_PG_DSN: ``not_configured`` (said, nothing read or written); the box's pass
        unit names it (deploy/systemd/plx-proactive-whole.service)."""
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store_with(tmp, ev.Guard())
            with mock.patch.object(meeting_notes, "run") as run:
                self.assertEqual(mf.publish(store, {}),
                                 {"published": {"status": "not_configured"}})
            run.assert_not_called()
            seen = {}
            with mock.patch.object(meeting_notes, "run", lambda dsn, records, **kw: seen.update(
                    dsn=dsn, n=len(records), **kw) or {"status": "ok"}):
                out = mf.publish(store, DSN)
            self.assertEqual(out, {"published": {"status": "ok"}})
            self.assertEqual(seen, {"dsn": DSN["PLX_PG_DSN"], "n": 1, "remove_gone": True})
        unit = (Path(__file__).resolve().parents[2] / "deploy" / "systemd"
                / "plx-proactive-whole.service").read_text()
        self.assertIn("Environment=PLX_PG_DSN=postgresql:///plx", unit)

    def test_publish_with_the_people_guard_unavailable_writes_and_removes_nothing(self) -> None:
        """A manual box run without the host's exclusion settings read 0 follow-ups: it must
        say so, never publish the empty read (which would remove every meeting's rows)."""
        class Unavailable(ev.Guard):
            unavailable = "excluded_people_oids_absent"
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store_with(tmp, Unavailable())
            with mock.patch.object(meeting_notes, "run") as run:
                out = mf.publish(store, DSN)
            run.assert_not_called()
            self.assertEqual(out, {"published": {"status": "people_exclusion_unavailable",
                                                 "withheld": 1}})
            with mock.patch.object(mf, "people_for", return_value=Unavailable()), \
                    mock.patch.dict("os.environ", DSN), \
                    mock.patch.object(meeting_notes, "run") as run, \
                    mock.patch("sys.stdout"):
                self.assertEqual(mf.main(["publish", "--state-dir", tmp]), 1)
            run.assert_not_called()

    def test_an_unreadable_follow_up_keeps_its_meetings_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store_with(tmp, ev.Guard())
            (store.dir / "broken.json").write_text("{not json")
            seen = {}
            with mock.patch.object(meeting_notes, "run", lambda dsn, records, **kw: seen.update(
                    n=len(records), **kw) or {"status": "ok"}):
                out = mf.publish(store, DSN)
            self.assertEqual(seen, {"n": 1, "remove_gone": False})
            self.assertEqual(out["published"], {"status": "ok", "unreadable": 1})

    def test_a_standby_is_never_written(self) -> None:
        class Pg:
            executed = []

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, *a):
                self.executed.append(sql)
                return mock.Mock(fetchone=lambda: (True,))
        with mock.patch("psycopg.connect", return_value=Pg()):
            self.assertEqual(meeting_notes.run("postgresql:///plx", [{"x": 1}]),
                             {"status": "standby"})
        self.assertEqual(Pg.executed, ["SELECT pg_is_in_recovery()"])

class _Sensitive(Base):
    """A meeting with one pay-related line, read by a scripted model."""

    LINES = [("Dana Price", "Sam, can you ship SO 104511 on Thursday?"),
             ("Sam Okafor", "Yes, I will ship it Thursday morning."),
             ("Dana Price", "Also Sam, your salary review is moved to next week."),
             ("Dana Price", "Let's go with Gulf Coast Starch for November.")]

    def reply(self, **over) -> dict:
        reply = {"summary": [{"text": "Shipping and the November buy.", "lines": [0, 0],
                              "quote": "can you ship SO 104511", "sensitive": False}],
                 "items": [
                     {"kind": "action", "text": "Sam ships SO 104511 on Thursday.",
                      "lines": [0, 1], "quote": "ship SO 104511 on Thursday? Yes, I will ship",
                      "owner": {"name": "Sam Okafor", "lines": [1, 1],
                                "quote": "I will ship it"}, "sensitive": False},
                     {"kind": "action", "text": "Sam's salary review moves to next week.",
                      "lines": [2, 2], "quote": "your salary review is moved to next week",
                      "owner": {"name": "Sam Okafor", "lines": [2, 2],
                                "quote": "Also Sam, your salary review"}, "sensitive": True},
                     {"kind": "decision", "text": "Buy from Gulf Coast Starch.",
                      "lines": [3, 3], "quote": "go with Gulf Coast Starch",
                      "sensitive": False}],
                 "sensitive_meeting": False}
        reply.update(over)
        return reply

    def read(self, reply: dict) -> dict:
        self.store.ingest(_md("s1", self.LINES), ev.Guard(), self.world, model=scripted(reply))
        (record,) = self.store.all()
        return record



class SensitivityTest(_Sensitive):
    """Owner 2026-12-17: one pay-related line no longer marks a whole meeting; the model
    marks the item, the meeting is restricted as a whole only when the model judges it so,
    and wherever the model did not decide, restricted (fail safe)."""

    def test_one_pay_line_marks_its_item_never_the_meeting(self) -> None:
        record = self.read(self.reply())
        self.assertEqual(record["meeting"]["markings"], ["meeting"])
        self.assertEqual(record["extraction"]["sensitivity"], "ordinary")
        sam, hr = mf.Viewer.of([], [], SAM), mf.Viewer.of([], ["hr"], SAM)
        self.assertTrue(mf.visible(record, sam))
        page = mf.page(record, sam, self.world)
        self.assertEqual([a["text"] for a in page["actions"]], ["Sam ships SO 104511 on Thursday."])
        self.assertEqual(len(mf.page(record, hr, self.world)["actions"]), 2)
        self.assertNotIn("salary", json.dumps(page))
        self.assertNotIn("salary", json.dumps(mf.my_items(self.store, sam)))
        self.assertNotIn("salary", json.dumps(mf.seen(record, sam)))
        # the database rows: the pay item restricted, the rest as their meeting
        marks = {r["text"]: r["markings"] for r in meeting_notes.rows_of(
            {**record, "meeting": {**record["meeting"], "handle": "meeting-transcript://x@1"}})}
        self.assertEqual(marks["Sam's salary review moves to next week."], ["hr", "meeting", "pii"])
        self.assertEqual(marks["Buy from Gulf Coast Starch."], ["meeting"])
        self.assertEqual(marks["Shipping and the November buy."], ["meeting"])
        # nor into anyone's memory
        writer = mock.Mock()
        writer.remember_for.return_value = {"id": 1}
        record["actions"][0]["owner"]["oid"] = record["actions"][1]["owner"]["oid"] = "o-sam"
        self.store.put(record)
        got = mf.commitments(self.store, writer)
        self.assertEqual((got["kept"], got["sensitive"]), (1, 1))
        self.assertNotIn("salary", json.dumps(writer.remember_for.call_args_list))

    def test_a_meeting_the_model_judges_sensitive_is_restricted_whole(self) -> None:
        record = self.read(self.reply(sensitive_meeting=True))
        self.assertEqual(record["meeting"]["markings"], ["hr", "meeting", "pii"])
        self.assertFalse(mf.visible(record, mf.Viewer.of([], [], SAM)))
        self.assertTrue(mf.visible(record, mf.Viewer.of([], ["hr"], SAM)))

    def test_undecided_is_restricted(self) -> None:
        reply = self.reply()
        del reply["sensitive_meeting"]
        for item in reply["items"]:
            item.pop("sensitive")
        record = self.read(reply)
        self.assertEqual(record["extraction"]["sensitivity"], "undecided")
        self.assertEqual(record["extraction"]["items_sensitivity_undecided"], 3)
        self.assertEqual(record["meeting"]["markings"], ["hr", "meeting", "pii"])
        self.assertFalse(mf.visible(record, mf.Viewer.of([], [], SAM)))
        # a reading that failed, or a model switched off: restricted too
        with tempfile.TemporaryDirectory() as tmp:
            store = mf.FollowUps(tmp, ev.Guard())
            store.ingest(_md("s2", self.LINES), ev.Guard(), self.world, model=None)
            (off,) = store.all()
            self.assertEqual(off["meeting"]["markings"], ["hr", "meeting", "pii"])
        # an item kept without a true/false (a reading before 2026-12-17) is restricted
        self.assertEqual(mf.item_markings({"text": "x"}, {"markings": ["meeting"]}),
                         ["hr", "meeting", "pii"])

    def test_a_reading_before_the_model_decided_is_read_again(self) -> None:
        record = self.read(self.reply())
        record["extraction"].pop("reading")          # as every reading kept before 12-17
        record["meeting"]["markings"] = ["hr", "meeting", "pii"]   # the phrase rule's mark
        self.store.put(record)
        model = scripted(self.reply())
        got = self.store.ingest(_md("s1", self.LINES), ev.Guard(), self.world, model=model)
        self.assertEqual((got["status"], len(model.prompts)), ("kept", 1))
        (again,) = self.store.all()
        self.assertEqual((again["extraction"]["reading"], again["meeting"]["markings"]),
                         (mf.READING, ["meeting"]))
        model = scripted(self.reply())                # read once: never again for nothing
        self.assertEqual(self.store.ingest(_md("s1", self.LINES), ev.Guard(), self.world,
                                           model=model)["status"], "unchanged")
        self.assertEqual(model.prompts, [])
        self.assertIn("sensitive_meeting", mf.SYSTEM)


class RereadKeepsTheHeldRecordTest(_Sensitive):
    """Review 12-17: the once-only re-read must never replace a good record with no reading
    (a usage wall at the first box pass would have wiped every meeting's items, and publish
    then their rows); a successful one keeps what tracking found."""

    def held_v1(self) -> dict:
        record = self.read(self.reply())
        record["extraction"].pop("reading")              # a reading kept before 12-17
        action = record["actions"][0]
        action.update(status="done", evidence=[{"what": "card sent"}],
                      updates=[{"what": "said later"}], done_at="2026-11-04T10:00:00Z")
        self.store.put(record)
        return record

    def failing(self) -> mf.ModelExtractor:
        calls: list[str] = []

        def ask(system: str, prompt: str):
            calls.append(prompt)
            return "the model's usage limit is reached", None
        model = mf.ModelExtractor("test", ask=ask)
        model.prompts = calls
        return model

    def ingest_again(self, model):
        return self.store.ingest(_md("s1", self.LINES), ev.Guard(), self.world, model=model)

    def test_a_failed_reread_keeps_the_items_restricted(self) -> None:
        held = self.held_v1()
        model = self.failing()
        got = self.ingest_again(model)
        self.assertEqual((got["status"], got["read"]), ("kept_held", "failed"))
        (kept,) = self.store.all()
        self.assertEqual([a["text"] for a in kept["actions"]],
                         [a["text"] for a in held["actions"]])
        self.assertEqual((kept["actions"][0]["status"], kept["actions"][0]["evidence"]),
                         ("done", [{"what": "card sent"}]))
        self.assertEqual(kept["meeting"]["markings"], ["hr", "meeting", "pii"])
        self.assertEqual(kept["extraction"]["sensitivity"], "undecided")
        self.assertFalse(mf.visible(kept, mf.Viewer.of([], [], SAM)))
        # its rows stay published, full-reader only
        rows = meeting_notes.rows_of({**kept, "meeting": {**kept["meeting"],
                                                          "handle": "meeting-transcript://x@1"}})
        self.assertEqual(len(rows), 1 + len(kept["actions"]) + len(kept["decisions"]))
        self.assertTrue(all("hr" in r["markings"] for r in rows))
        # not tried again within the hour
        self.assertEqual(self.ingest_again(model)["status"], "unchanged")
        self.assertEqual(len(model.prompts), 1)

    def test_the_model_off_keeps_the_items_restricted(self) -> None:
        self.held_v1()
        got = self.ingest_again(None)
        self.assertEqual((got["status"], got["read"]), ("kept_held", "off"))
        (kept,) = self.store.all()
        self.assertEqual(kept["actions"][0]["status"], "done")
        self.assertEqual(kept["meeting"]["markings"], ["hr", "meeting", "pii"])
        self.assertEqual(self.ingest_again(None)["status"], "unchanged")   # no rewrite

    def test_a_successful_reread_keeps_each_actions_progress(self) -> None:
        held = self.held_v1()
        self.assertEqual(self.ingest_again(scripted(self.reply()))["status"], "kept")
        (again,) = self.store.all()
        self.assertEqual(again["extraction"]["reading"], mf.READING)
        first = next(a for a in again["actions"] if a["id"] == held["actions"][0]["id"])
        self.assertEqual((first["status"], first["evidence"], first["updates"],
                          first["done_at"]),
                         ("done", [{"what": "card sent"}], [{"what": "said later"}],
                          "2026-11-04T10:00:00Z"))
        self.assertEqual(again["meeting"]["markings"], ["meeting"])

    def test_a_part_not_read_leaves_the_meeting_undecided(self) -> None:
        asked: list[str] = []

        def ask(system: str, prompt: str):   # the first part read, every other one not
            asked.append(prompt)
            return (json.dumps(self.reply()) if len(asked) == 1 else None), "0.01"
        with mock.patch.object(mf, "PART_CHARS", 60):
            record = self.read_with(mf.ModelExtractor("test", ask=ask))
        self.assertGreater(record["extraction"]["parts"], 1)
        self.assertEqual(record["extraction"]["parts_failed"], record["extraction"]["parts"] - 1)
        self.assertEqual(record["extraction"]["sensitivity"], "undecided")
        self.assertEqual(record["meeting"]["markings"], ["hr", "meeting", "pii"])

    def read_with(self, model) -> dict:
        self.store.ingest(_md("s3", self.LINES), ev.Guard(), self.world, model=model)
        (record,) = self.store.all()
        return record


if __name__ == "__main__":
    unittest.main()
