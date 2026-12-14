"""The upcoming meetings at their boundary, read as one reader through a reader-scoped fake
of the primitives (``plx.object``, ``plx.around``, ``plx.find``): people exclusion fail
closed, markings, the reader's own meetings each once, N=1/10/60 cardinality.

SYNTHETIC records and handles only; evidence label: isolated-fixture.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
import time
import unittest

from operating import briefs as br

NOW = datetime(2026, 11, 9, 15, 0, tzinfo=timezone.utc)
CUS = "Customer:bc.customers:synth-cus-1"
FIN = ["finance"]
OPS, ALL = frozenset({"ops"}), frozenset({"ops", "secret"})


class People:
    """The people exclusion as the briefs see it: loaded (``unavailable`` None) naming the
    synthetic ids in ``excluded``, or unavailable with a code."""

    def __init__(self, excluded=(), unavailable=None) -> None:
        self.excluded, self.unavailable = set(excluded), unavailable

    def is_excluded(self, value):
        if self.unavailable:
            raise RuntimeError(self.unavailable)
        if value == "undecidable":
            raise RuntimeError("excluded_people_unresolved")
        return value in self.excluded


PEOPLE = People()


def h(oid: str, prop: str = "") -> str:
    return "synth://" + oid.replace(":", "/") + "@1" + (f"#{prop}" if prop else "")


class Store:
    """The primitives as one reader gets them: records in audiences (``sees``), values with
    markings the reader holds (``held``; ``leaky``: values handed back regardless), links
    with tiers (a lead only in ``possibly_related``)."""

    def __init__(self) -> None:
        self.objects: dict[str, dict] = {}
        self.edges: list[tuple[str, str, str, str]] = []
        self.calls: list[tuple[str, dict]] = []
        self.sees, self.held, self.leaky = ALL, frozenset(FIN), False
        self.derived: dict[str, list[dict]] = {}    # plx.object ``derived`` per record

    def add(self, oid: str, label: str, aud: str = "ops", **values) -> str:
        rows = []
        for prop, raw in values.items():
            value, marks = raw if isinstance(raw, tuple) else (raw, [])
            rows.append({"property": prop, "value": {"untrusted_text": str(value)},
                         "markings": marks, "citation": {"l1_handle": h(oid, prop)}})
        self.objects[oid] = {"label": label, "aud": aud, "values": rows}
        return oid

    def link(self, src: str, link_type: str, dst: str, tier: str = "verified") -> None:
        self.edges.append((src, link_type, dst, tier))

    def visible(self, oid: str) -> bool:
        return oid in self.objects and self.objects[oid]["aud"] in self.sees

    def _values(self, oid: str, props=None) -> list[dict]:
        return [v for v in self.objects[oid]["values"]
                if (props is None or v["property"] in props)
                and (self.leaky or set(v["markings"]) <= self.held)]

    def _value(self, oid: str, prop: str):
        for v in self._values(oid):
            if v["property"] == prop:
                return v["value"]["untrusted_text"]
        return None

    def _match(self, oid: str, filters) -> bool:
        for f in filters or ():
            value = self._value(oid, f["property"])
            if value is None:
                return False
            if f["op"] == "gte" and not value >= f["value"]:
                return False
            if f["op"] == "lt" and not value < f["value"]:
                return False
            if f["op"] == "eq" and value != f["value"]:
                return False
            if f["op"] == "contains" and str(f["value"]).casefold() not in value.casefold():
                return False
        return True

    def __call__(self, tool: str, args: dict) -> dict:
        self.calls.append((tool, dict(args)))
        if tool == "plx.object":
            oid = args["object_id"]
            if not self.visible(oid):
                return {"error": {"code": "object_not_found", "message": "no"}}
            return {"object": {"object_id": oid, "object_type": br.type_of(oid), "display": {
                "untrusted_text": self.objects[oid]["label"], "origin": {"citation": h(oid)}}},
                "values": self._values(oid, args.get("properties")),
                **({"derived": self.derived[oid]} if oid in self.derived else {})}
        if tool == "plx.around":
            start, hop = args["from"], args["path"][0]
            if not self.visible(start):
                return {"error": {"code": "object_not_found", "message": "no"}}
            forward = hop["direction"] == "forward"
            found, leads = [], []
            for src, link, dst, tier in self.edges:
                if link != hop["link_type"]:
                    continue
                if (src if forward else dst) != start:
                    continue
                other = dst if forward else src
                if not self.visible(other):
                    continue
                (leads if tier == "lead" else found).append(other)
            offset = int(args.get("cursor") or 0)
            page = found[offset:offset + args.get("limit", 50)]
            nxt = offset + len(page)
            out = {"objects": [{"object_id": o} for o in page],
                   "completeness": {"next_cursor": str(nxt) if nxt < len(found) else None}}
            if leads:
                out["possibly_related"] = {"count": len(leads), "objects": [
                    {"object_id": o} for o in leads]}
            return out
        if tool == "plx.find":
            ids = [o for o in self.objects if br.type_of(o) == args["object_type"]
                   and self.visible(o) and self._match(o, args.get("filters"))]
            offset = int(args.get("cursor") or 0)
            page = ids[offset:offset + args.get("limit", 50)]
            nxt = offset + len(page)
            return {"candidates": [{"object": {"object_id": o}} for o in page],
                    "completeness": {"next_cursor": str(nxt) if nxt < len(ids) else None}}
        if tool == "plx.aggregate":
            if args.get("mode"):
                return {"error": {"code": "not_served", "message": "no forecast here"}}
            ids = [o for o in self.objects if br.type_of(o) == args["object_type"]
                   and self.visible(o) and self._match(o, args.get("filters"))]
            measure = args["measure"]
            if measure["op"] == "count":
                return {"groups": [{"key": {}, "value": str(len(ids)), "inputs": len(ids),
                                    "markings": [], "members_cited": [h(o) for o in ids][:50]}],
                        "partial": False, "gaps": [], "completeness": {}, "meta": {}}
            groups: dict[str, Decimal] = {}
            marks = None
            for o in ids:
                v = next((r for r in self.objects[o]["values"]
                          if r["property"] == measure["property"]), None)
                if v is None:
                    continue
                if not (self.leaky or set(v["markings"]) <= self.held):
                    continue
                marks = v["markings"]
                cur = self._value(o, "currency")
                groups[cur] = groups.get(cur, Decimal(0)) + Decimal(v["value"]["untrusted_text"])
            return {"groups": [{"key": {"currency": {"untrusted_text": c}}, "value": str(v),
                                "inputs": 1, "markings": marks or [],
                                "inputs_citations": [{"l1_handle": h(c)}]}
                               for c, v in groups.items()],
                    "partial": False, "gaps": [], "completeness": {}, "meta": {}}
        return {"error": {"code": "tool_not_configured", "message": tool}}


if __name__ == "__main__":
    unittest.main()


class UpcomingCalendar(unittest.TestCase):
    """The Meetings calendar (``upcoming_meetings``): who, where, agenda and parties of each
    event as the reader may read them; the people exclusion fails closed; a private event
    shows its time only; N=1/10/60 cardinality."""

    SUP = "Supplier:bc.vendors:synth-sup-1"

    def cal(self, n: int = 1, **over) -> Store:
        st = Store()
        st.add(CUS, "Synth Foods")
        st.add(self.SUP, "Synth Packaging", aud="secret")
        for i in range(n):
            oid = f"CalendarEvent:meetings.calendar_events:synth-up-{i}"
            values = dict(
                subject=f"Review {i}", start=f"2026-11-{10 + i % 5:02d}T{8 + i % 9:02d}:{i % 60:02d}:00",
                end=f"2026-11-{10 + i % 5:02d}T{9 + i % 9:02d}:00:00", is_cancelled="false",
                mailbox="me@synth-home.example", location="Room 1",
                body_preview="1. Orders\n2. Quality", content="read", is_online_meeting="true",
                online_meeting=json.dumps({"join_url": "https://teams.microsoft.com/l/x"}),
                organizer=json.dumps({"name": "Org Person", "address": "org@synth-home.example"}),
                attendees=json.dumps([
                    {"name": "Org Person", "address": "org@synth-home.example",
                     "type": "required", "response": "accepted"},
                    {"name": "Out Side", "address": "buyer@synth-foods.example",
                     "type": "optional", "response": "tentativelyAccepted"},
                    {"name": "No Reply", "address": "nr@synth-home.example"}]))
            values.update(over)
            st.add(oid, f"Review {i}", **{k: v for k, v in values.items() if v is not None})
            st.link(oid, "CalendarEvent.with_customer", CUS)
            st.link(oid, "CalendarEvent.with_supplier", self.SUP)
        return st

    def read(self, st: Store, people=PEOPLE, held=frozenset(FIN), reader=None) -> list[dict]:
        st.held = held
        return br.upcoming_meetings(st, held, now=NOW, people=people,
                                    since=datetime(2026, 11, 9, 5, 0, tzinfo=timezone.utc),
                                    reader=reader)

    def test_an_invitations_join_footer_is_never_its_agenda(self):
        footer = ("_" * 80 + " Microsoft Teams meeting Join: https://teams.microsoft.com/meet/1?p=x "
                  "Meeting ID: 269 116 Passcode: abc " + "_" * 16)
        for body, agenda in ((footer, None), ("Q4 volumes\n" + footer, "Q4 volumes"),
                             ("Pricing\nJoin Zoom Meeting https://zoom.us/j/1", "Pricing"),
                             ("1. Orders\n2. Quality", "1. Orders 2. Quality")):
            [e] = self.read(self.cal(body_preview=body))
            self.assertEqual(e["agenda"], agenda, body)

    def test_each_event_names_its_people_place_agenda_and_parties_cited(self):
        st = self.cal()
        st.sees = OPS   # the supplier is in an audience this reader does not hold
        [e] = self.read(st)
        self.assertEqual((e["label"], e["location"], e["online"]), ("Review 0", "Room 1", True))
        self.assertEqual(e["join_url"], "https://teams.microsoft.com/l/x")
        self.assertEqual(e["agenda"], "1. Orders 2. Quality")
        self.assertEqual(e["organizer"]["name"], "Org Person")
        self.assertEqual(e["organizer"]["role"], "organizer")
        # the organizer is not listed again among the attendees
        self.assertEqual([(a["name"], a["role"], a["response"], a["outside"])
                          for a in e["attendees"]],
                         [("Out Side", "optional", "tentativelyaccepted", True),
                          ("No Reply", "required", None, False)])
        self.assertEqual([p["object_id"] for p in e["parties"]], [CUS])   # supplier unseen
        self.assertNotIn("Synth Packaging", json.dumps(e))
        self.assertTrue(e["sources"] and all(s["handle"].startswith("synth://")
                                             for s in e["sources"]))
        self.assertEqual(len({s["handle"] for s in e["sources"]}), len(e["sources"]))

    def test_people_exclusion_fails_closed(self):
        # an excluded or undecidable address drops the whole event
        self.assertEqual(self.read(self.cal(), People({"buyer@synth-foods.example"})), [])
        st = self.cal(attendees=json.dumps([{"name": "U", "address": "undecidable"}]))
        self.assertEqual(self.read(st), [])
        # the exclusion not loaded: the event's time and subject, no people, no agenda
        [e] = self.read(self.cal(), People(unavailable="exclusion_not_loaded"))
        self.assertTrue(e["people_withheld"])
        self.assertEqual((e["organizer"], e["attendees"], e["agenda"]), (None, [], None))
        self.assertNotIn("Out Side", json.dumps(e))
        [e] = self.read(self.cal(), None)
        self.assertTrue(e["people_withheld"])

    def test_private_marked_and_malformed_input_shows_nothing_extra(self):
        [e] = self.read(self.cal(content="withheld_sensitivity"))
        self.assertTrue(e["private"])
        self.assertEqual((e["location"], e["agenda"], e["join_url"], e["organizer"],
                          e["attendees"], e["parties"]), (None, None, None, None, [], []))
        # a join link off Teams, attendees not a list, an organizer not an object
        [e] = self.read(self.cal(
            online_meeting=json.dumps({"join_url": "https://evil.example/teams.microsoft.com"}),
            attendees="{not json", organizer=json.dumps(["x"])))
        self.assertEqual((e["join_url"], e["attendees"], e["organizer"]), (None, [], None))
        # a marked attendees cell the reader does not hold is never shown
        [e] = self.read(self.cal(attendees=(json.dumps([{"name": "Marked", "address":
                                                          "m@synth-home.example"}]), ["hr"])))
        self.assertEqual(e["attendees"], [])
        self.assertNotIn("Marked", json.dumps(e))
        # a cancelled event is not listed
        self.assertEqual(self.read(self.cal(is_cancelled="true")), [])

    def test_only_the_readers_own_meetings_each_once(self):
        """Owner walk 11-17: a reader who may read every calendar was to be shown everyone's
        events; theirs are found by who they are, each shared meeting listed once."""
        me = "nr@synth-home.example"
        st = self.cal(1, ical_uid="uid-0")
        # the same meeting held in a colleague's mailbox: listed once
        st.add("CalendarEvent:meetings.calendar_events:synth-twin", "Review 0",
               subject="Review 0", start="2026-11-10T08:00:00", is_cancelled="false",
               mailbox="boss@synth-home.example", ical_uid="uid-0", content="read",
               organizer=json.dumps({"name": "Org Person", "address": "org@synth-home.example"}),
               attendees=json.dumps([{"name": "No Reply", "address": me}]))
        # a colleague's own lunch, and an address of which the reader's is a part
        st.add("CalendarEvent:meetings.calendar_events:synth-lunch", "Lunch", subject="Lunch",
               start="2026-11-10T12:00:00", is_cancelled="false", content="read",
               mailbox="boss@synth-home.example", ical_uid="uid-lunch",
               organizer=json.dumps({"name": "Boss", "address": "boss@synth-home.example"}),
               attendees=json.dumps([{"name": "Z", "address": "xnr@synth-home.example"}]))
        # in the reader's own mailbox (by its object id), no one else named
        st.add("CalendarEvent:meetings.calendar_events:synth-focus", "Focus", subject="Focus",
               start="2026-11-11T09:00:00", is_cancelled="false", content="read",
               mailbox="0000aaaa-0000-0000-0000-00000000000a", ical_uid="uid-focus",
               organizer=json.dumps({"name": "Me", "address": "someone@synth-home.example"}))
        mine = self.read(st, reader={me, "0000aaaa-0000-0000-0000-00000000000a"})
        self.assertEqual([e["label"] for e in mine], ["Review 0", "Focus"])
        # the shared meeting from the reader's own mailbox when it is there
        both = self.read(st, reader={me, "boss@synth-home.example"})
        self.assertNotIn("Focus", [e["label"] for e in both])
        self.assertEqual([e["object_id"] for e in both if e["label"] == "Review 0"],
                         ["CalendarEvent:meetings.calendar_events:synth-twin"])
        # no reader named: every event the grant shows, each shared meeting once
        self.assertEqual(sorted(e["label"] for e in self.read(st)),
                         ["Focus", "Lunch", "Review 0"])
        # N=1/10/60: none lost, none twice
        for n in (1, 10, 60):
            got = self.read(self.cal(n), reader={me})
            self.assertEqual(len({e["object_id"] for e in got}), n, n)

    def test_cardinality_no_event_lost_or_duplicated(self):
        for n in (1, 10, 60):
            started = time.monotonic()
            got = self.read(self.cal(n))
            self.assertEqual(len(got), n, n)
            self.assertEqual(len({e["object_id"] for e in got}), n, n)
            self.assertEqual([e["start"] for e in got], sorted(e["start"] for e in got))
            self.assertLess(time.monotonic() - started, 5.0, n)


