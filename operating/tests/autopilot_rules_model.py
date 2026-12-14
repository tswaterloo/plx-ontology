"""A SCRIPTED stand-in for the model's per-person pass (``autopilot_propose``) in tests of
what happens downstream of the decision (handlers, drafts, owners, settling, items): it
decides as the registry's old ``when`` conditions did (removed from the product 12-09), so
those tests keep their fixtures. Test-only: the product has no conditions; a test of WHO
decides uses ``test_autopilot_propose``'s scripted model instead. Evidence label:
isolated-fixture.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from operating import autopilot_agent_io, autopilot_propose as pp

READ_BY_TRIAGE = frozenset(("asks", "closing", "quiet_sender", "engaged_or_asks"))

# the registry's ``when`` per autopilot as it was on 12-09 (before the strip)
OLD_WHEN: dict[str, dict[str, Any]] = {
    "ap_invoice_entry": {
        "object_type_in": [
            "RelSageApIbh"
        ]
    },
    "approval_request": {
        "status_in": [
            "pending"
        ]
    },
    "assistant": {
        "object_type_in": [
            "Email",
            "TeamsChatMessage",
            "TeamsChannelMessage"
        ]
    },
    "assistant_look": {},
    "cash_application": {
        "object_type_in": [
            "Attachment"
        ]
    },
    "chase": {
        "triage_work_in": [
            "reply"
        ]
    },
    "collection_draft": {
        "object_type_in": [
            "RelSageArOpenDocument",
            "SalesInvoice"
        ],
        "status_in": [
            "collection_draft"
        ]
    },
    "customer_po": {
        "intents_any": [
            "customer_po"
        ],
        "intents_none": [
            "payment_question"
        ],
        "side_in": [
            "customer",
            "unknown"
        ]
    },
    "customer_request": {
        "asks": True,
        "intents_any": [
            "status_request",
            "document_request"
        ],
        "intents_none": [
            "customer_po",
            "payment_question"
        ],
        "mailbox_role_none": "owner",
        "side_in": [
            "customer"
        ],
        "triage_none": [
            "fyi",
            "automated",
            "notice"
        ]
    },
    "desk": {
        "addressed_other": False,
        "any_of": [
            {
                "side_in": [
                    "internal",
                    "customer",
                    "supplier"
                ]
            },
            {
                "known_party": True
            },
            {
                "engaged": True
            },
            {
                "correspondent": True
            }
        ],
        "asks": True,
        "intents_none": [
            "customer_po"
        ],
        "mailbox_role": "owner",
        "object_type_in": [
            "Email"
        ],
        "side_in": [
            "internal",
            "customer",
            "supplier",
            "unknown"
        ],
        "triage_none": [
            "fyi",
            "automated",
            "notice"
        ]
    },
    "invoice_entry": {
        "object_type_in": [
            "Shipment"
        ]
    },
    "invoice_send": {
        "object_type_in": [
            "SalesInvoice"
        ],
        "status_in": [
            "invoiced"
        ]
    },
    "job_approval": {
        "status_in": [
            "pending"
        ]
    },
    "job_meeting": {
        "ended": True
    },
    "job_message": {
        "object_type_in": [
            "Email",
            "TeamsChatMessage",
            "TeamsChannelMessage"
        ],
        "triage_work_none": [
            "fyi"
        ]
    },
    "job_recurring": {
        "status_in": [
            "recurring"
        ]
    },
    "mail_approval_request": {
        "intents_any": [
            "approval_request"
        ],
        "mailbox_role_none": "owner",
        "object_type_in": [
            "Email"
        ],
        "side_in": [
            "internal",
            "customer",
            "supplier",
            "unknown"
        ],
        "triage_none": [
            "fyi",
            "automated",
            "notice"
        ]
    },
    "mail_thread_turn": {
        "addressed_other": False,
        "after_own_post": [
            20160,
            2
        ],
        "asks": True,
        "cc_min": 2,
        "closing": False,
        "engaged_or_asks": True,
        "intents_none": [
            "customer_po"
        ],
        "object_type_in": [
            "Email"
        ],
        "quiet_sender": [
            3,
            0.5,
            [
                "internal"
            ]
        ],
        "side_in": [
            "internal",
            "customer",
            "supplier",
            "unknown"
        ],
        "triage_none": [
            "fyi",
            "automated",
            "notice"
        ]
    },
    "mc_question": {
        "open": True
    },
    "meeting_followup": {
        "ended": True,
        "external_or_linked": True,
        "organizer_copy": True
    },
    "message_work": {
        "addressed_other": False,
        "any_of": [
            {
                "side_in": [
                    "internal",
                    "customer",
                    "supplier"
                ]
            },
            {
                "known_party": True
            },
            {
                "engaged": True
            },
            {
                "correspondent": True
            }
        ],
        "object_type_in": [
            "Email",
            "TeamsChatMessage",
            "TeamsChannelMessage"
        ],
        "side_in": [
            "internal",
            "customer",
            "supplier",
            "unknown"
        ],
        "to_me": True,
        "triage_work_in": [
            "fyi"
        ]
    },
    "payment_question": {
        "asks": True,
        "intents_any": [
            "payment_question"
        ],
        "side_in": [
            "customer"
        ],
        "triage_none": [
            "fyi",
            "automated",
            "notice"
        ]
    },
    "po_followup": {
        "object_type_in": [
            "PurchaseOrder"
        ]
    },
    "qc_entry": {
        "object_type_in": [
            "Batch"
        ]
    },
    "qc_hold": {
        "quality_in": [
            "On-Hold",
            "Rejected"
        ],
        "tested": True
    },
    "rd_status_update": {
        "object_type_in": [
            "Email"
        ]
    },
    "reply_prep": {
        "addressed_other": False,
        "closing": False,
        "engaged_or_asks": True,
        "intents_none": [
            "customer_po"
        ],
        "object_type_in": [
            "Email"
        ],
        "quiet_sender": [
            3,
            0.5,
            [
                "internal"
            ]
        ],
        "side_in": [
            "internal",
            "customer",
            "supplier",
            "unknown"
        ],
        "triage_none": [
            "fyi",
            "automated",
            "notice"
        ]
    },
    "routine_update": {
        "object_type_in": [
            "Email"
        ]
    },
    "shipment_posting": {
        "object_type_in": [
            "SalesOrder"
        ]
    },
    "supplier_delay": {
        "intents_any": [
            "supplier_delay"
        ],
        "intents_none": [
            "payment_question"
        ],
        "side_in": [
            "supplier"
        ]
    },
    "supplier_eta": {
        "intents_none": [
            "payment_question",
            "customer_po"
        ],
        "side_in": [
            "supplier"
        ]
    },
    "task_assigned": {
        "assigned": True,
        "open": True
    },
    "teams_group_turn": {
        "any_of": [
            {
                "after_own_post": [
                    60,
                    10
                ]
            },
            {
                "asks": True,
                "closing": False,
                "intents_none": [
                    "customer_po"
                ],
                "usual_answerer": [
                    1,
                    0.5
                ]
            }
        ],
        "object_type_in": [
            "TeamsChatMessage"
        ],
        "to_me": False,
        "triage_none": [
            "fyi",
            "automated",
            "notice"
        ]
    },
    "teams_reply": {
        "asks": True,
        "closing": False,
        "intents_none": [
            "customer_po"
        ],
        "object_type_in": [
            "TeamsChatMessage",
            "TeamsChannelMessage"
        ],
        "to_me": True,
        "triage_none": [
            "fyi",
            "automated",
            "notice"
        ]
    }
}


def matches(when: Mapping[str, Any], event: Mapping[str, Any]) -> bool:
    """Whether an event meets an autopilot's conditions (each a general field test)."""
    intents = set(event.get("intents") or ())
    # the triage model read the message as owed a reply by a real person: its reading
    # stands for the cheap phrase and history guesses (``READ_BY_TRIAGE``): it asks, is no
    # closer, and the guesses standing in for that reading pass
    owed = event.get("triage") == "reply"
    if owed:
        event = {**event, "asks": True, "closing": False}
    for key, want in when.items():
        if owed and key in ("quiet_sender", "engaged_or_asks"):
            # a reply reading still needs a sender who is no stranger (the desk rule's
            # screen): a known customer, supplier or colleague, a known party, a thread the
            # person is in or a correspondent; a model misread never makes an item for a
            # cold sender
            if key == "engaged_or_asks" and not want or key == "engaged_or_asks" and \
                    not _known_sender(event):
                return False
            continue
        if key == "any_of":
            # a list of condition sets, one of which must hold (each tested as a whole
            # ``when``); an empty or unreadable list: no
            if not isinstance(want, list) or not any(
                    isinstance(sub, Mapping) and sub and matches(sub, event) for sub in want):
                return False
            continue
        if key == "intents_any" and not intents & set(want):
            return False
        if key == "intents_none" and intents & set(want):
            return False
        if key == "side_in" and event.get("side") not in want:
            return False
        if key == "status_in" and str(event.get("status") or "").lower() not in \
                {str(w).lower() for w in want}:
            return False
        if key == "quality_in" and event.get("quality") not in want:
            return False
        if key == "object_type_in" and event.get("object_type") not in want:
            return False
        if key in ("assigned", "open", "tested", "ended", "organizer_copy",
                   "external_or_linked", "asks", "engaged", "correspondent", "closing",
                   "addressed_other", "to_me", "known_party") and \
                bool(event.get(key)) != bool(want):
            return False
        if key == "answers_sender":
            # [n, share]: the owner answered at least ``share`` of the sender's last
            # messages, ``n`` or more of them known, each within the answer window the
            # replay judges in (``sender_answered``: working hours, ``answer_window_hours``);
            # an event read without it: no
            n, answered = (list(event.get("sender_answered") or ()) + [0, 0])[:2]
            if not (isinstance(want, list) and len(want) == 2) or n < int(want[0]) or \
                    answered < float(want[1]) * n:
                return False
            continue
        if key == "quiet_sender":
            # [n, share, sides]: not a sender on one of ``sides`` whose last ``n`` or more
            # known messages the owner answered under ``share`` of (measured 2026-10-06..25:
            # a colleague's mail the owner answers elsewhere, in chat or in person, was
            # answered by mail about one time in four; an unknown sender passes)
            n, answered = (list(event.get("sender_history") or ()) + [0, 0])[:2]
            if event.get("side") in want[2] and n >= int(want[0]) and \
                    answered < float(want[1]) * n:
                return False
            continue
        if key == "after_own_post":
            # [minutes, posts]: the owner wrote in this conversation at most ``minutes``
            # before it, and ``posts`` or more times in the last ``OWN_POSTS_DAYS`` (an
            # event read without them, or unreadable: no)
            last, posts = (list(event.get("own_posts") or ()) + [None, 0])[:2]
            if not isinstance(last, (int, float)) or isinstance(last, bool) or \
                    last > want[0] or not isinstance(posts, int) or posts < want[1]:
                return False
            continue
        if key == "usual_answerer":
            # [n, share]: in this conversation, the owner was the first member to write
            # after at least ``share`` of the sender's messages of the last
            # ``OWN_POSTS_DAYS`` (``n`` or more of them known) before this one (an event
            # read without it: no). Measured on group chats 10-12..11-10, a question no one
            # @mentioned: the usual first answerer wrote within 24 h after 26 of 31, any
            # other member after 52 of 125
            n, mine = (list(event.get("answerer") or ()) + [0, 0])[:2]
            if not (isinstance(want, list) and len(want) == 2) or n < int(want[0]) or \
                    mine < float(want[1]) * n:
                return False
            continue
        if key == "cc_min":
            # at least ``want`` addresses copied on the message (an unreadable list: no)
            cc = event.get("cc")
            if not isinstance(cc, list) or len(cc) < want:
                return False
            continue
        if key == "triage_none":
            # the model's triage of the message (``chat_ask_model.KINDS``) is none of
            # ``want``; a message it did not read (no model, a failed call) passes
            if event.get("triage") in want:
                return False
            continue
        if key in ("triage_work_in", "triage_work_none"):
            # the model read the message as one of ``want`` and named work it leaves the
            # reader (``triage_work``): ``_in`` needs that reading (a message it did not
            # read never passes), ``_none`` passes every other message, unread ones too
            worked = event.get("triage") in want and bool(
                str(event.get("triage_work") or "").strip())
            if worked != (key == "triage_work_in"):
                return False
            continue
        if key == "engaged_or_asks" and bool(event.get("engaged") or (
                event.get("asks") and event.get("correspondent"))) != bool(want):
            return False
    return True


def known_sender(event: Mapping[str, Any]) -> bool:
    """Whether a message's sender is no stranger to its reader: a colleague, a known
    customer or supplier, a known party, or someone they wrote to or in whose thread they
    wrote (``engagement``)."""
    return event.get("side") in ("internal", "customer", "supplier") or bool(
        event.get("known_party") or event.get("engaged") or event.get("correspondent"))

def _known_sender(event: Mapping[str, Any]) -> bool:
    return event.get("side") in ("internal", "customer", "supplier") or bool(
        event.get("known_party") or event.get("engaged") or event.get("correspondent"))


def owed_by_old_rules(ap: Mapping[str, Any], event: Mapping[str, Any]) -> bool:
    """Whether the old rules gave ``ap`` this event: its conditions, the old group-message
    turn rule and the old Cc rule (copied: only when the message asks the person by name)."""
    when = OLD_WHEN.get(ap["id"], {})
    if event.get("unaddressed") and not (
            ap.get("draft") == "agent" and autopilot_agent_io.in_exchange(event)
            or {"after_own_post", "usual_answerer"} & _conditions(when)):
        return False
    if ap.get("owner") == "recipient" and event.get("event_type") in (
            "message.received", "message.waiting") and not event.get("to_me") and \
            not event.get("unaddressed") and not (event.get("named_me") and event.get("asks")):
        return False
    return matches(when, event)


def _conditions(when: Mapping[str, Any]) -> set[str]:
    out = set(when)
    for branch in when.get("any_of") or ():
        if isinstance(branch, Mapping):
            out |= set(branch)
    return out


class RulesModel:
    """``Proposer``-shaped: per candidate, the first offered capability (registry order) the
    old rules gave the event, else none; kept as the model's decisions are. ``calls``: the
    candidates it was asked (a test can see nothing reached it)."""

    def __init__(self) -> None:
        self.context = None
        self.calls: list[tuple[str, str]] = []

    def decide(self, queue: Any, candidates: Sequence[pp.Candidate],
               registry: Mapping[str, Any], people: Mapping[str, Any], now: datetime
               ) -> pp.Pass:
        out = pp.Pass()
        by_id = {a["id"]: a for a in registry["autopilots"]}
        order = [a["id"] for a in registry["autopilots"]]
        for c in candidates:
            eid = str(c.event.get("event_id"))
            if c.owner in pp.decided(queue, eid):
                continue
            self.calls.append((eid, c.owner))
            out.events += 1
            pick = next((cap for cap in sorted(c.offered, key=order.index)
                         if owed_by_old_rules(by_id[cap], c.event)), pp.NONE)
            d = pp.Decision(pick, "the old rules (scripted)", (), "rules-script")
            pp.Proposer(None)._keep(queue, c.owner, {"k": c}, {"k": d}, now)
            out.decided += 1
            out.proposed += pick != pp.NONE
        return out


def rules_decide() -> tuple[Any, Any]:
    """(setUpModule, tearDownModule) for a test module of what happens downstream of the
    decision: every cycle (``autopilot.run_cycle`` with no proposer, and the follow, fast,
    replay and dry-drafts paths that read ``autopilot_propose.from_environ``) is decided by a
    fresh ``RulesModel``. Without it a cycle with no model prepares nothing (the product's
    rule, tested in ``test_autopilot_propose``)."""
    from unittest import mock
    from operating import autopilot as ap
    real = ap.run_cycle
    patches: list[Any] = []

    def run_cycle(*args: Any, **kw: Any) -> Any:
        if kw.get("proposer") is None:
            kw["proposer"] = RulesModel()
        return real(*args, **kw)

    def setup() -> None:
        patches[:] = [mock.patch.object(ap, "run_cycle", run_cycle),
                      mock.patch.object(pp, "from_environ",
                                        lambda *a, **k: RulesModel())]
        for p in patches:
            p.start()

    def teardown() -> None:
        for p in reversed(patches):
            p.stop()
    return setup, teardown


class ReadingModel:
    """``Proposer``-shaped SCRIPTED pass for tests of the work a message leaves: ``kinds``
    maps a message's text to (kind, work) as a model would read it; "reply" -> the reply
    capability offered (``reply_prep``/``teams_reply``), "fyi" with work named ->
    ``message_work``; a waiting mail of the person's own with work named -> ``chase``;
    anything else none.
    The work named is the decision's ``why`` (what the handler works from). ``asked``: the
    texts it was given."""

    REPLY = ("reply_prep", "teams_reply")

    def __init__(self, kinds: Mapping[str, tuple[str, str]]) -> None:
        self.kinds = dict(kinds)
        self.context = None
        self.asked: list[str] = []

    def decide(self, queue: Any, candidates: Sequence[pp.Candidate],
               registry: Mapping[str, Any], people: Mapping[str, Any], now: datetime
               ) -> pp.Pass:
        out = pp.Pass()
        for c in candidates:
            eid = str(c.event.get("event_id"))
            if c.owner in pp.decided(queue, eid):
                continue
            text = str(c.event.get("text") or "").strip()
            self.asked.append(text)
            kind, work = self.kinds.get(text, ("fyi", ""))
            if "chase" in c.offered and kind in ("reply", "fyi") and work.strip():
                pick = "chase"                 # the person's own mail, still owed
            elif kind == "reply":
                pick = next((x for x in self.REPLY if x in c.offered), pp.NONE)
            elif kind == "fyi" and work.strip() and "message_work" in c.offered:
                pick = "message_work"
            else:
                pick = pp.NONE
            pp.Proposer(None)._keep(queue, c.owner, {"k": c},
                                    {"k": pp.Decision(pick, work, (), "script")}, now)
            out.decided += 1
            out.proposed += pick != pp.NONE
        return out
