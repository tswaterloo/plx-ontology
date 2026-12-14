"""Card actions at their boundary: the exact Graph request a confirmed send makes (a fake
Graph), the live gate (flag, sender mailbox, token permission), idempotency, people
exclusion, extra confirm for unknown domains, cited figures, and the append-only journal.
No network: every send goes to an injected fake. Evidence: ``injected-transport``."""

from __future__ import annotations

import base64
import hashlib
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from integrations import live_source_guard as guard
from integrations import graph_send
from integrations.graph_send import ActionSender
from integrations.people_exclusion import PeopleExclusion
from operating import card_actions as ca

VINCE = "vince@plx.example"
VINCE_OID = "11111111-1111-4111-8111-111111111111"
EXCLUDED_OID = "22222222-2222-4222-8222-222222222222"
COLLEAGUE_OID = "33333333-3333-4333-8333-333333333333"
MAIL = f"graph-mail://{VINCE_OID}/AAMkAD-msg_1=@ck1"
BC = "bc://demo/purchaseOrders/90388"
LIVE = {"PLX_ACTIONS_LIVE": "1", "PLX_ACTIONS_SENDERS": VINCE}


def token(**claims) -> str:
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"h.{part}.s"


def card(mail: str = MAIL) -> dict:
    src = lambda h: {"system": "BC", "handle": h, "label": "x", "open_url": None}  # noqa: E731
    return {"id": "pe-90388", "kind": "vendor_chase", "headline": "PO 90388 is 5 days late",
            "subject": {"object_id": "PurchaseOrder:demo:90388", "label": "PO 90388"},
            "action": {"text": "Ask the vendor to confirm the delivery date."},
            "draft": {"channel": "email", "audience": "vendor",
                      "to": {"name": "Demo Aromatics", "address": "orders@supplier.example"},
                      "subject": "PO 90388: please confirm the delivery date",
                      "body": "Hello,\n\nOur purchase order PO 90388 was needed by 2026-10-24."
                              "\n\nOpen items:\n- Lavender oil: ordered 200 kg, received 0 kg"
                              "\n\nFollowing up on your message of 2026-10-20.",
                      "facts": [{"fact": "order_number", "value": "PO 90388", "source": src(BC)},
                                {"fact": "need_date", "value": "2026-10-24", "source": src(BC)},
                                {"fact": "ordered_quantity", "value": "200 kg",
                                 "source": src(BC + "/lines/1")},
                                {"fact": "received_quantity", "value": "0 kg",
                                 "source": src(BC + "/lines/1")},
                                {"fact": "last_vendor_message", "value": "2026-10-20",
                                 "source": src(mail)}]}}


def exclusion() -> PeopleExclusion:
    found = PeopleExclusion([EXCLUDED_OID])
    found.attach_directory([(VINCE_OID, VINCE, []),
                            (EXCLUDED_OID, "hidden@plx.example", []),
                            (COLLEAGUE_OID, "ana@plx.example", [])])
    return found


class FakeGraph:
    def __init__(self, status: int = 202) -> None:
        self.status, self.calls = status, []

    def __call__(self, url, bearer, body):
        # the one real check every send passes before I/O, then recorded instead of sent
        guard.check_action_request("POST", url, body, environ=LIVE)
        self.calls.append((url, bearer.reveal(), json.loads(body)))
        return self.status, {}, b""


def desk(env=None, *, roles=("Mail.Send",), scp="", graph=None, journal=None):
    graph = graph if graph is not None else FakeGraph()
    sender = ActionSender(LIVE if env is None else env,
                          bearer=lambda: token(roles=list(roles), scp=scp), post=graph)
    clock = lambda: datetime(2026, 11, 4, 15, 0, tzinfo=timezone.utc)  # noqa: E731
    return ca.ActionDesk(journal or ca.Journal(None), sender, clock=clock), graph


def thread(mailbox, message_id, parties=None):
    return parties if parties is not None else {"from": "orders@supplier.example",
                                                "reply_to": []}


def members(chat):
    return [{"id": VINCE_OID, "email": VINCE}, {"id": COLLEAGUE_OID, "email": "ana@plx.example"}]


def ctx(**over) -> ca.Context:
    base = dict(actor_name="Vince", sender=VINCE, sender_oid=VINCE_OID,
                exclusion=exclusion(), today=date(2026, 11, 4), environ=LIVE,
                thread=thread, chat_members=members)
    return ca.Context(**{**base, **over})


def confirm(d, kind="send_email", edits=None, c=None, key="k" * 20, **kw):
    c = c or ctx()
    shown = d.preview(card(), kind, edits, c)["payload_hash"]
    return d.confirm(card(), kind, edits, c, confirmed=True, idempotency_key=key,
                     shown_hash=kw.pop("shown_hash", shown), **kw)


class SendShape(unittest.TestCase):
    def test_a_confirmed_email_goes_from_the_senders_mailbox_in_graphs_exact_shape(self):
        d, graph = desk()
        result = confirm(d, edits={"cc": ["ana@plx.example"]})
        self.assertEqual(result["status"], "sent")
        url, bearer, body = graph.calls[0]
        self.assertEqual(url, "https://graph.microsoft.com/v1.0/users/vince@plx.example/sendMail")
        self.assertEqual(body, {"message": {
            "subject": "PO 90388: please confirm the delivery date",
            "body": {"contentType": "Text", "content": card()["draft"]["body"]},
            "toRecipients": [{"emailAddress": {"address": "orders@supplier.example"}}],
            "ccRecipients": [{"emailAddress": {"address": "ana@plx.example"}}]},
            "saveToSentItems": True})
        row = d.journal.rows()[-1]
        self.assertEqual((row["actor"], row["card_id"], row["status"], row["at"]),
                         ({"name": "Vince", "email": VINCE, "oid": VINCE_OID},
                          "pe-90388", "sent",
                          "2026-11-04T15:00:00+00:00"))
        self.assertEqual(len(row["payload_hash"]), 64)
        self.assertIn({"fact": "need_date", "value": "2026-10-24", "handle": BC},
                      row["citations"])
        self.assertNotIn("Lavender", json.dumps(d.journal.rows()))   # no body in the journal

    def test_a_reply_keeps_the_thread_and_needs_the_message_in_the_senders_mailbox(self):
        d, graph = desk()
        self.assertEqual(confirm(d, "reply_in_thread")["status"], "sent")
        url, _, body = graph.calls[0]
        self.assertEqual(url, "https://graph.microsoft.com/v1.0/users/vince@plx.example/"
                              "messages/AAMkAD-msg_1=/reply")
        self.assertEqual(set(body), {"message", "comment"})
        other = ctx(sender_oid=COLLEAGUE_OID, sender="ana@plx.example")
        found = d.preview(card(), "reply_in_thread", None, other)
        self.assertIn("not in your mailbox", " ".join(found["problems"]))

    def test_a_reply_carries_the_threads_subject_with_one_tag_never_stacked(self):
        for subject, sent in [("PO 90388 delivery", "Re: PO 90388 delivery"),
                              ("RE: RE: PO 90388 delivery", "RE: PO 90388 delivery"),
                              ("Re: FW: PO 90388", "Re: PO 90388"),
                              ("aw: Re[2]: sv: PO 90388", "aw: PO 90388"),
                              ("Fwd: PO 90388", "Fwd: PO 90388"), (None, None)]:
            d, graph = desk()
            reader = lambda m, i, s=subject: {"from": "orders@supplier.example",  # noqa: E731
                                              "reply_to": [], "subject": s}
            # the thread's own subject (its date and number) is cited, never "uncited"
            self.assertEqual(confirm(d, "reply_in_thread", c=ctx(thread=reader))["status"],
                             "sent", subject)
            message = graph.calls[0][2]["message"]
            self.assertEqual(message.get("subject"), sent, subject)


FILE = b"PK\x03\x04 the filled questionnaire"
UPLOAD = {"upload_id": "up_1", "name": "Questionnaire (filled).xlsx", "kind": "xlsx",
          "size": len(FILE), "digest": hashlib.sha256(FILE).hexdigest(), "people": [],
          "data": FILE}


def filed(**over) -> dict:
    found = card()
    found["attachments"] = ["up_1"]
    return {**found, **over}


class Attachments(unittest.TestCase):
    """A filled form sent back (AUDIT4-06): the card's file goes with the message only as the
    reader's own kept file, re-hashed at confirm, in Graph's exact fileAttachment shape."""

    def send(self, kind="send_email", upload=None, edits=None, d=None):
        d, graph = d or desk()
        row = dict(UPLOAD if upload is None else upload)
        c = ctx(attachment=lambda uid: row if uid == row["upload_id"] else None)
        found = d.preview(filed(), kind, edits, c)
        if found["problems"]:
            return found, None, graph, d
        done = d.confirm(filed(), kind, edits, c, confirmed=True, idempotency_key="a" * 20,
                         shown_hash=found["payload_hash"])
        return found, done, graph, d

    def test_the_file_goes_with_a_new_email_and_a_reply_in_graphs_exact_shape(self):
        for kind in ("send_email", "reply_in_thread"):
            found, done, graph, d = self.send(kind)
            self.assertEqual(done["status"], "sent", kind)
            [(_url, _bearer, body)] = graph.calls
            self.assertEqual(body["message"]["attachments"], [{
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": "Questionnaire (filled).xlsx",
                "contentType": "application/vnd.openxmlformats-officedocument."
                               "spreadsheetml.sheet",
                "contentBytes": base64.b64encode(FILE).decode()}], kind)
            # the preview and the result name the file and its size, never its bytes
            shown = found["request"]["body"]["message"]["attachments"]
            self.assertEqual([("contentBytes" in a, a["size"]) for a in shown],
                             [(False, len(FILE))])
            self.assertNotIn(base64.b64encode(FILE).decode(), json.dumps(done))
            row = d.journal.rows()[-1]
            self.assertEqual(row["attachments"], [{"name": "Questionnaire (filled).xlsx",
                                                   "size": len(FILE),
                                                   "sha256": UPLOAD["digest"]}])
            self.assertNotIn(base64.b64encode(FILE).decode(), json.dumps(d.journal.rows()))

    def test_taking_the_file_off_changes_the_hash_and_a_forward_or_note_carries_none(self):
        on, _, _, _ = self.send()
        off, done, graph, _ = self.send(edits={"attachments": []})
        self.assertNotEqual(on["payload_hash"], off["payload_hash"])
        self.assertNotIn("attachments", graph.calls[0][2]["message"])
        for kind in ("forward", "teams_message"):
            with self.assertRaises(ca.ActionRefused):
                self.send(kind, edits={"attachments": ["up_1"]})
        with self.assertRaises(ValueError):
            from integrations.graph_send import request_for
            request_for("forward", VINCE, {"message_id": "m", "body": "x", "to": [],
                                           "attachments": [{"name": "a", "content": b"x"}]})

    def test_a_file_not_the_readers_changed_too_big_or_naming_an_excluded_person_is_refused(
            self):
        cases = [
            ({**UPLOAD, "upload_id": "up_2"}, "could not be read as yours"),
            ({**UPLOAD, "data": FILE + b"!"}, "changed since it was prepared"),
            ({**UPLOAD, "kind": "html"}, "is not one the Workbench sends"),
            ({**UPLOAD, "name": "../evil.xlsx"}, "is not one the Workbench sends"),
            ({**UPLOAD, "people": ["hidden@plx.example"]}, "names someone whose data"),
            ({**UPLOAD, "people": ["nobody@plx.example"]}, "could not be checked"),
        ]
        big = b"x" * (ca.MAX_ATTACHMENT_BYTES + 1)
        cases.append(({**UPLOAD, "data": big, "size": len(big),
                       "digest": hashlib.sha256(big).hexdigest()}, "at most"))
        for upload, said in cases:
            found, done, graph, _ = self.send(upload=upload)
            self.assertIn(said, " ".join(found["problems"]), said)
            self.assertIsNone(done)
            self.assertEqual(graph.calls, [])
        # an edit adds no other file
        found, _, _, _ = self.send(edits={"attachments": [{"upload_id": "up_9"}]})
        self.assertIn("Only the file prepared", " ".join(found["problems"]))
        # the people exclusion unavailable: refused for everyone
        d, graph = desk()
        c = ctx(exclusion=PeopleExclusion(unavailable="excluded_people_oids_absent"),
                attachment=lambda uid: UPLOAD)
        self.assertTrue(d.preview(filed(), "send_email", None, c)["problems"])

    def test_the_file_changed_between_preview_and_confirm_is_never_sent(self):
        d, graph = desk()
        row = dict(UPLOAD)
        c = ctx(attachment=lambda uid: row)
        found = d.preview(filed(), "send_email", None, c)
        row["data"] = FILE + b"!"
        with self.assertRaises(ca.ActionRefused):
            d.confirm(filed(), "send_email", None, c, confirmed=True,
                      idempotency_key="b" * 20, shown_hash=found["payload_hash"])
        self.assertEqual(graph.calls, [])
        self.assertEqual(d.journal.rows(), [])
        # changed at the very last moment (after review, before the bytes are read)
        reads = []

        def late(uid):
            reads.append(uid)
            return UPLOAD if len(reads) == 1 else {**UPLOAD, "data": FILE + b"?"}
        c = ctx(attachment=late)
        found = d.preview(filed(), "send_email", None, ctx(attachment=lambda u: UPLOAD))
        with self.assertRaises(ca.ActionRefused) as refused:
            d.confirm(filed(), "send_email", None, c, confirmed=True,
                      idempotency_key="c" * 20, shown_hash=found["payload_hash"])
        self.assertEqual(refused.exception.status, 409)
        self.assertEqual(graph.calls, [])

    def test_the_guard_takes_only_approved_file_attachments_on_a_new_email_or_reply(self):
        url = f"https://graph.microsoft.com/v1.0/users/{VINCE}/sendMail"
        reply = f"https://graph.microsoft.com/v1.0/users/{VINCE}/messages/m1/reply"
        forward = f"https://graph.microsoft.com/v1.0/users/{VINCE}/messages/m1/forward"
        good = {"@odata.type": "#microsoft.graph.fileAttachment", "name": "Form (filled).pdf",
                "contentType": "application/pdf",
                "contentBytes": base64.b64encode(b"%PDF-1.4").decode()}

        def body(files, text="x", key="message"):
            return json.dumps({key: {"subject": "s", "body": {"contentType": "Text",
                                                              "content": text},
                                     "toRecipients": [], "attachments": files}}).encode()
        guard.check_action_request("POST", url, body([good]), environ=LIVE)
        guard.check_action_request("POST", reply, body([good]), environ=LIVE)
        huge = base64.b64encode(b"x" * (guard.MAX_ACTION_ATTACHMENT_BYTES + 1)).decode()
        refused = [
            (forward, json.dumps({"comment": "c", "toRecipients": [],
                                  "message": {"attachments": [good]}}).encode()),
            (url, body([{**good, "@odata.type": "#microsoft.graph.referenceAttachment"}])),
            (url, body([{**good, "@odata.type": "#microsoft.graph.itemAttachment"}])),
            (url, body([{**good, "contentType": "text/html"}])),
            (url, body([{**good, "name": "../x.pdf"}])),
            (url, body([{**good, "contentId": "cid1"}])),
            (url, body([{**good, "contentBytes": "not base64!"}])),
            (url, body([{**good, "contentBytes": huge}])),
            (url, body([good] * (guard.MAX_ACTION_ATTACHMENTS + 1))),
            (url, body([])),
            (url, body("x")),
            # a file does not lift the text's own cap
            (url, body([good], text="y" * guard.MAX_ACTION_BODY_BYTES)),
        ]
        for target, raw in refused:
            with self.assertRaises(guard.ReadOnlyGuardError, msg=raw[:160]):
                guard.check_action_request("POST", target, raw, environ=LIVE)
        # without a file the plain cap holds as before
        with self.assertRaises(guard.ReadOnlyGuardError):
            guard.check_action_request(
                "POST", url, body(None, text="y" * guard.MAX_ACTION_BODY_BYTES).replace(
                    b',"attachments":null', b""), environ=LIVE)


class Gate(unittest.TestCase):
    def test_without_flag_sender_or_scope_the_confirm_is_a_dry_run_naming_what_is_missing(self):
        cases = [({}, ("Mail.Send",), "PLX_ACTIONS_LIVE=1 not set"),
                 ({"PLX_ACTIONS_LIVE": "1"}, ("Mail.Send",), "PLX_ACTIONS_SENDERS"),
                 (LIVE, ("Mail.Read",), "Mail.Send not granted")]
        for n, (env, roles, missing) in enumerate(cases):
            d, graph = desk(env, roles=roles)
            result = confirm(d, key=f"key-{n}".ljust(20, "x"))
            self.assertEqual(result["status"], "dry_run")
            self.assertIn(missing, " ".join(result["missing"]))
            self.assertEqual(result["request"]["url"].rsplit("/", 1)[1], "sendMail")
            self.assertEqual(graph.calls, [])
        with self.assertRaises(guard.ReadOnlyGuardError):   # the guard itself, flag off
            guard.check_action_request("POST", result["request"]["url"],
                                       json.dumps(result["request"]["body"]).encode(),
                                       environ={})

    def test_teams_needs_a_delegated_chat_scope_and_a_configured_chat(self):
        chat = "19:abc_def@thread.v2"
        env = {**LIVE, "PLX_ACTIONS_TEAMS_CHATS": f"Purchasing={chat}"}
        d, graph = desk(env, roles=("Mail.Send", "Chat.ReadWrite.All"))
        result = confirm(d, "teams_message", c=ctx(environ=env))
        self.assertEqual(result["status"], "dry_run")
        self.assertIn("ChatMessage.Send not granted", result["missing"][0])
        d, graph = desk(env, scp="ChatMessage.Send")
        self.assertEqual(confirm(d, "teams_message", c=ctx(environ=env))["status"], "sent")
        self.assertEqual(graph.calls[0][0], "https://graph.microsoft.com/v1.0/chats/"
                                            "19:abc_def@thread.v2/messages")
        found = d.preview(card(), "teams_message", {"chat_id": "19:other@thread.v2"},
                          ctx(environ=env))
        self.assertIn("Pick a Teams chat", " ".join(found["problems"]))

    def test_the_one_sender_refuses_a_graph_write_without_the_flag_or_off_the_shapes(self):
        url = "https://graph.microsoft.com/v1.0/users/vince@plx.example/sendMail"
        body = json.dumps({"message": {}, "saveToSentItems": True}).encode()
        guard.check_action_request("POST", url, body, environ=LIVE)        # the shape passes
        with self.assertRaises(guard.ReadOnlyGuardError):
            guard._refuse_non_read_send("POST", url, body)          # flag unset here
        chat = "https://graph.microsoft.com/v1.0/chats/19:abc@thread.v2/messages"
        for bad_url, bad_body in [(url.replace("sendMail", "messages/x/move"), body),
                                  (url, json.dumps({"message": {}, "x": 1}).encode()),
                                  (url.replace("@", "%40"), body),          # encoded parts
                                  (url.replace("vince@", "vince%2F..%2F@"), body),
                                  (chat.replace(":", "%3A"), b'{"body": {}}'),
                                  (url.replace("sendMail", "messages/a%2Fb/reply"),
                                   b'{"comment": "x"}')]:
            with self.assertRaises(guard.ReadOnlyGuardError):
                guard.check_action_request("POST", bad_url, bad_body, environ=LIVE)
        with self.assertRaises(guard.ReadOnlyGuardError):
            guard.check_action_request("PATCH", url, body, environ=LIVE)


class SendApp(unittest.TestCase):
    """The send token comes from the app ``PLX_ACTIONS_GRAPH_CREDENTIALS`` names (a fake
    token issuer: no token request leaves); every other path keeps ``MICROSOFT_GRAPH_*``."""

    READ_ID, SEND_ID = "aaaaaaaa-0000-4000-8000-00000000000a", "bbbbbbbb-0000-4000-8000-00000000000b"
    TENANT = "cccccccc-0000-4000-8000-00000000000c"

    def env(self, prefix=None):
        env = {**LIVE, "MICROSOFT_GRAPH_TENANT_ID": self.TENANT,
               "MICROSOFT_GRAPH_CLIENT_ID": self.READ_ID, "MICROSOFT_GRAPH_CLIENT_SECRET": "r",
               "AZURE_TENANT_ID": self.TENANT, "AZURE_CLIENT_ID": self.SEND_ID,
               "AZURE_CLIENT_SECRET": "s"}
        if prefix is not None:
            env[graph_send.CREDENTIALS_ENV] = prefix
        return env

    def send(self, env, roles):
        issued = []

        class Issuer:   # stands in for the token POST; records whose credentials asked
            def __init__(self, credentials, scope, transport):
                issued.append(credentials.client_id)

            def bearer(self):
                return token(roles=list(roles))
        graph = FakeGraph()
        with mock.patch.object(graph_send.guard, "TokenProvider", Issuer):
            result = ActionSender(env, post=graph).dispatch(
                "send_email", VINCE, {"subject": "s", "body": "b", "to": ["a@b.example"]})
        return result, issued, graph.calls

    def test_the_send_token_comes_from_the_named_app_and_must_carry_mail_send(self):
        result, issued, calls = self.send(self.env("AZURE"), ["Mail.Send"])
        self.assertEqual((result["status"], issued, len(calls)), ("sent", [self.SEND_ID], 1))
        result, issued, calls = self.send(self.env(), ["Mail.Send"])           # default
        self.assertEqual((result["status"], issued), ("sent", [self.READ_ID]))
        result, issued, calls = self.send(self.env("AZURE"), ["Mail.Read", "User.Read.All"])
        self.assertEqual((result["status"], result["missing"], calls),
                         ("dry_run", ["Mail.Send not granted on AZURE app"], []))
        for unknown in ("BC", "azure", "MICROSOFT_GRAPH_X", "AWS"):        # fails closed
            result, issued, calls = self.send(self.env(unknown), ["Mail.Send"])
            self.assertEqual((result["status"], issued, calls), ("dry_run", [], []))
            self.assertIn("PLX_ACTIONS_GRAPH_CREDENTIALS names no known send app",
                          result["missing"])
        env = self.env("AZURE")
        del env["AZURE_CLIENT_SECRET"]
        with mock.patch.object(graph_send.guard.GuardedTransport, "request",
                               side_effect=AssertionError("no request")):
            result = ActionSender(env, post=FakeGraph()).dispatch(
                "send_email", VINCE, {"subject": "s", "body": "b", "to": ["a@b.example"]})
        self.assertEqual(result["missing"], ["AZURE app credentials did not give a token"])
        self.assertEqual(graph_send.probe(self.env("BC"))["token"], "refused")

    def test_no_path_but_the_approved_send_reads_the_send_app_credentials(self):
        with self.assertRaises(guard.ReadOnlyGuardError):
            guard.ClientCredentials.from_env("AZURE", self.env("AZURE"))
        self.assertEqual(guard.ClientCredentials.from_env(
            "MICROSOFT_GRAPH", self.env("AZURE")).client_id, self.READ_ID)
        root = Path(__file__).resolve().parents[2]
        pattern = __import__("re").compile(
            r"AZURE_(?:CLIENT|TENANT)|[\"']AZURE[\"']|action_credentials|_read_env"
            r"|_default_bearer|PLX_ACTIONS_GRAPH_CREDENTIALS|ACTION_CREDENTIALS_ENV")
        # The meetings capture reads with the admin application by its own issuer
        # (live_source_guard.meetings_read_credentials, GET-only transport); ingest mode
        # hands its secret to the meetings child alone. No other path names it.
        allowed = {"integrations/live_source_guard.py", "integrations/graph_send.py",
                   "integrations/capture_meetings.py", "operating/ingest_forever.py",
                   # The ops alarm mailer (e4f7af6db3): alarm mail to the recipients of
                   # the root disk's /etc/plx/ops-notify.json (default the owner alone),
                   # with the AZURE app's own token; off until it is enabled with a sender.
                   "operating/ops_notify.py",
                   # Entra secret expiry (e4f7af6db3): each app's own token reads that
                   # app's passwordCredentials end dates (GET /applications), never a send.
                   "deploy/ops/host/expiry.py",
                   # Write readiness (cfaddaca7f): names the approved-action app's env
                   # keys to load them from the setup env files, and takes its token from
                   # graph_send.action_bearer (the approved path's own provider).
                   "operating/autopilot_write_readiness.py",
                   # Graph subscription renewer (f36ed20077, fb278c4cc5; default off): the
                   # AZURE app's token from its own unit environment, requests only through
                   # the pinned graph_subscription_sender (token URL and /subscriptions,
                   # no DELETE), never a send.
                   "integrations/graph_subscriptions.py",
                   # Change-notification receiver: names AZURE_TENANT_ID only, to check an
                   # incoming notification's tenantId; it reads no client id or secret.
                   "integrations/graph_notifications.py",
                   # Automatic Teams transcription (default off: the ``onlinemeeting`` write
                   # switch): asks the approved-write transport for the AZURE app's token and
                   # sends only PATCH /users/{id}/onlineMeetings/{id} with allowRecording,
                   # allowTranscription and recordAutomatically as Booleans
                   # (live_source_guard.WRITE_SHAPES); no mail or any other shape can pass
                   # (tests: test_meeting_autotranscribe, the transport refuses sendMail).
                   "integrations/meeting_autotranscribe.py"}
        found = set()
        for path in root.rglob("*.py"):
            rel = path.relative_to(root).as_posix()
            if (rel in allowed or "/tests/" in f"/{rel}" or rel.startswith((".", "docs/"))
                    or "/." in rel):
                continue
            if pattern.search(path.read_text(encoding="utf-8", errors="replace")):
                found.add(rel)
        self.assertEqual(found, set())


class RejectedSend(unittest.TestCase):
    def test_a_send_graph_rejects_is_failed_once_says_so_and_a_replay_sends_nothing(self):
        d, graph = desk(graph=FakeGraph(status=400))
        first = confirm(d)
        self.assertEqual((first["status"], len(graph.calls)), ("failed", 1))
        row = d.journal.rows()[-1]
        self.assertEqual((row["status"], row["http_status"]), ("failed", 400))
        self.assertEqual(ca._state_text(row), "Send failed (HTTP 400): nothing is retried")
        again = confirm(d)                       # the same dialog pressed again
        self.assertTrue(again["replayed"])
        self.assertEqual(len(graph.calls), 1)


class OnceOnly(unittest.TestCase):
    def test_a_double_click_sends_once_and_a_reused_key_never_sends_another_payload(self):
        d, graph = desk()
        first = confirm(d)
        again = confirm(d)
        self.assertEqual((again["replayed"], again["seq"]), (True, first["seq"]))
        self.assertEqual(len(graph.calls), 1)
        with self.assertRaises(ca.ActionRefused) as refused:
            confirm(d, edits={"cc": ["ana@plx.example"]})
        self.assertEqual(refused.exception.status, 409)
        with self.assertRaises(ca.ActionRefused) as refused:   # a second dialog, new key
            confirm(d, key="n" * 20)
        self.assertIn("already sent", refused.exception.problems[0])
        self.assertEqual(len(graph.calls), 1)

    def test_a_send_that_never_recorded_its_outcome_is_not_sent_again(self):
        d, graph = desk()

        def crash(*_a):
            raise KeyboardInterrupt
        d.sender.dispatch = crash
        with self.assertRaises(KeyboardInterrupt):
            confirm(d)
        d.sender.dispatch = ActionSender(LIVE, bearer=lambda: token(roles=["Mail.Send"]),
                                         post=graph).dispatch
        self.assertEqual(confirm(d)["status"], "pending")      # same key: still going out
        with self.assertRaises(ca.ActionRefused):
            confirm(d, key="m" * 20)
        # its pending row is young: maybe still going out, so no check sends it again
        with self.assertRaises(ca.ActionRefused) as refused:
            confirm(d, key="c" * 20, checked_sent_items=True)
        self.assertIn("still going out", refused.exception.problems[0])
        self.assertEqual(graph.calls, [])
        # past the send timeouts its outcome is unknown: Sent Items checked, it is sent
        later = d.clock() + timedelta(seconds=ca.IN_FLIGHT_SECONDS)
        d.clock = lambda: later
        self.assertEqual(confirm(d)["status"], "unknown")
        self.assertEqual(confirm(d, key="c" * 20, checked_sent_items=True)["status"], "sent")
        self.assertTrue(d.journal.rows()[-1]["checked_sent_items"])

    def test_an_active_send_cannot_be_dispatched_again_through_recovery(self):
        # ACT-001 invariant: while the first dispatch is out, a second confirm (new key,
        # "I checked Sent Items" ticked) is refused and nothing else is dispatched.
        d, graph = desk()
        started, release = threading.Event(), threading.Event()
        send = d.sender.dispatch

        def slow(*a):
            started.set()
            release.wait(5)
            return send(*a)
        d.sender.dispatch = slow
        first: list = []
        worker = threading.Thread(target=lambda: first.append(confirm(d)))
        worker.start()
        self.assertTrue(started.wait(5))
        shown = d.states(VINCE, "Vince", date(2026, 11, 4), oid=VINCE_OID)["pe-90388"]
        self.assertEqual(shown["status"], "pending")   # shown as sending, no check offered
        for late in (0, ca.IN_FLIGHT_SECONDS):   # in this process: whatever the row's age
            moved = d.clock() + timedelta(seconds=late)
            d.clock = lambda moved=moved: moved
            with self.assertRaises(ca.ActionRefused) as refused:
                confirm(d, key="r" * 20, checked_sent_items=True)
            self.assertEqual(refused.exception.status, 409)
        release.set()
        worker.join(5)
        self.assertEqual(first[0]["status"], "sent")
        self.assertEqual(len(graph.calls), 1)

    def test_a_5xx_is_an_unknown_outcome_that_blocks_a_resend_until_sent_items_is_checked(self):
        d, graph = desk(graph=FakeGraph(503))
        result = confirm(d)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("check Sent Items", result["text"])
        with self.assertRaises(ca.ActionRefused) as refused:
            confirm(d, key="r" * 20)
        self.assertIn("Sent Items", refused.exception.problems[0])
        graph.status = 202
        self.assertEqual(confirm(d, key="r" * 20, checked_sent_items=True)["status"], "sent")
        self.assertEqual(len(graph.calls), 2)
        with self.assertRaises(ca.ActionRefused):   # once sent, never again
            confirm(d, key="q" * 20, checked_sent_items=True)


class Reach(unittest.TestCase):
    """Everyone an action reaches, as Graph addresses it, is checked: a reply's Reply-To
    or sender, a tenant alias on any domain, a Teams chat's members."""

    def test_a_reply_lists_and_checks_who_graph_sends_it_to(self):
        d, graph = desk()
        found = d.preview(card(), "reply_in_thread", None, ctx(thread=lambda m, i: thread(
            m, i, {"from": "orders@supplier.example", "reply_to": ["sales@supplier.example"]})))
        self.assertEqual(found["payload"]["thread_recipients"], ["sales@supplier.example"])
        self.assertEqual(found["problems"], [])
        for parties, why in [({"from": "x@supplier.example", "reply_to": ["hidden@plx.example"]},
                              "hidden@plx.example cannot receive"),
                             ({"from": "x@supplier.example", "reply_to": None}, "unknown"),
                             (None, "could not be read")]:
            reader = (lambda m, i, p=parties: p) if parties is not None else (lambda m, i: None)
            found = d.preview(card(), "reply_in_thread", None, ctx(thread=reader))
            self.assertIn(why, " ".join(found["problems"]))
        with self.assertRaises(ca.ActionRefused):
            confirm(d, "reply_in_thread", c=ctx(thread=None))
        self.assertEqual(graph.calls, [])

    def test_a_tenant_alias_on_another_domain_is_decided_never_taken_for_external(self):
        guard = exclusion()
        guard.attach_directory([(VINCE_OID, VINCE, []),
                                (EXCLUDED_OID, "hidden@plx.example", ["h@plx-alias.example"]),
                                (COLLEAGUE_OID, "ana@plx.example", [])])
        d, graph = desk()
        for address, why in [("hidden@plxtenant.onmicrosoft.com", "could not be checked"),
                             ("h@plx-alias.example", "cannot receive"),
                             ("other@plx-alias.example", "could not be checked")]:
            found = d.preview(card(), "send_email", {"cc": [address]}, ctx(exclusion=guard))
            self.assertIn(f"{address} {why}", " ".join(found["problems"]))
        self.assertEqual(graph.calls, [])

    def test_a_teams_note_reaches_only_a_chat_whose_members_are_all_cleared(self):
        chat = "19:abc_def@thread.v2"
        env = {**LIVE, "PLX_ACTIONS_TEAMS_CHATS": f"Purchasing={chat}"}
        d, graph = desk(env, scp="ChatMessage.Send")
        bad = [lambda c: [*members(c), {"id": EXCLUDED_OID, "email": None}],
               lambda c: [*members(c), {"id": None, "email": "hidden@plx.example"}],
               lambda c: None, lambda c: []]
        for reader in bad:
            found = d.preview(card(), "teams_message", None,
                              ctx(environ=env, chat_members=reader))
            self.assertTrue(found["problems"], reader)
            with self.assertRaises(ca.ActionRefused):
                confirm(d, "teams_message", c=ctx(environ=env, chat_members=reader))
        self.assertEqual(graph.calls, [])


class Recipients(unittest.TestCase):
    def test_excluded_people_are_never_sender_or_recipient_and_no_guard_refuses_all(self):
        d, graph = desk()
        found = d.preview(card(), "send_email", {"cc": ["hidden@plx.example"]}, ctx())
        self.assertIn("hidden@plx.example cannot receive", " ".join(found["problems"]))
        found = d.preview(card(), "send_email", {"cc": ["nobody@plx.example"]}, ctx())
        self.assertIn("could not be checked", " ".join(found["problems"]))  # undecided
        found = d.preview(card(), "send_email", None,
                          ctx(sender="hidden@plx.example", sender_oid=EXCLUDED_OID))
        self.assertIn("cannot send from this mailbox", " ".join(found["problems"]))
        for guard_state in (PeopleExclusion([]), None):
            found = d.preview(card(), "send_email", None, ctx(exclusion=guard_state))
            self.assertIn("exclusion list is not available", " ".join(found["problems"]))
            with self.assertRaises(ca.ActionRefused):
                confirm(d, c=ctx(exclusion=guard_state))
        self.assertEqual(graph.calls, [])

    def test_an_unknown_domain_needs_one_more_confirm_and_a_forward_stays_inside(self):
        d, graph = desk()
        edits = {"to": ["someone@elsewhere.example"]}
        self.assertEqual(d.preview(card(), "send_email", edits, ctx())["unknown_domains"],
                         ["elsewhere.example"])
        with self.assertRaises(ca.ActionRefused) as refused:
            confirm(d, edits=edits)
        self.assertIn("elsewhere.example", refused.exception.problems[0])
        self.assertEqual(confirm(d, edits=edits, confirm_unknown_domains=True)["status"],
                         "sent")
        found = d.preview(card(), "forward", {"to": ["orders@supplier.example"]}, ctx())
        self.assertIn("colleagues only", " ".join(found["problems"]))

    def test_a_domain_with_real_mail_history_is_known_a_never_seen_one_still_needs_the_confirm(self):
        d, graph = desk()
        seen = {}

        def history(internal):
            seen["internal"] = set(internal)
            return {"multimoldplastics.com"}
        edits = {"to": ["orders@multimoldplastics.com", "new@never-seen.example"]}
        found = d.preview(card(), "send_email", edits, ctx(history_domains=history))
        self.assertEqual(found["unknown_domains"], ["never-seen.example"])
        self.assertIn("plx.example", seen["internal"])
        # history unreadable or absent: nothing is known from it (fail closed)
        def broken(internal):
            raise RuntimeError("db down")
        for hist in (None, broken):
            found = d.preview(card(), "send_email", edits, ctx(history_domains=hist))
            self.assertIn("multimoldplastics.com", found["unknown_domains"])
        # hard refusals are untouched by history: an excluded person stays refused
        found = d.preview(card(), "send_email", {"to": ["nobody@multimoldplastics.com"]},
                          ctx(history_domains=history, exclusion=PeopleExclusion([])))
        self.assertIn("exclusion list is not available", " ".join(found["problems"]))


class WhatIsSent(unittest.TestCase):
    def test_every_date_and_quantity_stays_cited_and_the_previewed_payload_is_what_goes(self):
        d, graph = desk()
        body = card()["draft"]["body"].replace("2026-10-24", "2026-12-01")
        found = d.preview(card(), "send_email", {"body": body}, ctx())
        self.assertEqual(found["uncited"], ["2026-12-01"])
        self.assertFalse(next(c for c in found["citations"] if c["fact"] == "need_date")
                         ["present"])
        with self.assertRaises(ca.ActionRefused):
            confirm(d, edits={"body": body})
        with self.assertRaises(ca.ActionRefused) as refused:
            confirm(d, shown_hash="0" * 64)
        self.assertEqual(refused.exception.status, 409)
        for bad in [dict(confirmed=False), dict(idempotency_key="short")]:
            with self.assertRaises(ca.ActionRefused):
                d.confirm(card(), "send_email", None, ctx(), **{
                    "confirmed": True, "idempotency_key": "k" * 20,
                    "shown_hash": found["payload_hash"], **bad})
        draft = card()["draft"]["body"]
        for edited, term in [(draft + "\nWe need ten thousand more.", "ten"),
                             (draft + "\nPlease ship tomorrow.", "tomorrow"),
                             (draft + "\nWe can wait until next week.", "next week"),
                             (draft + "\nSend 3 drums.", "3")]:
            found = d.preview(card(), "send_email", {"body": edited}, ctx())
            self.assertIn(term, found["uncited"], edited)
        swapped = draft.replace("ordered 200 kg, received 0 kg", "ordered 0 kg, received 200 kg")
        found = d.preview(card(), "send_email", {"body": swapped}, ctx())
        self.assertEqual(found["uncited"], [])
        self.assertIn("moved to another label", " ".join(found["problems"]))
        reworded = draft.replace("Hello,", "Hi team, one quick follow-up:").replace(
            "Open items:", "Still open:")
        found = d.preview(card(), "send_email", {"body": reworded}, ctx())
        self.assertIn("one", found["uncited"])     # spelled-out numbers need a citation too
        found = d.preview(card(), "send_email", {"body": draft.replace("Hello,", "Hi team,")},
                          ctx())
        self.assertEqual(found["problems"], [])
        with self.assertRaises(ca.ActionRefused):
            d.preview(card(), "post_to_portal", None, ctx())
        with self.assertRaises(ca.ActionRefused):
            d.preview(card(), "send_email", {"in_reply_to": "graph-mail://x/y@z"}, ctx())
        self.assertEqual(graph.calls, [])


class JournalAndState(unittest.TestCase):
    def test_local_actions_are_journalled_states_follow_and_a_tampered_journal_stops_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = ca.Journal.for_state_dir(Path(tmp))
            d, graph = desk(journal=journal)
            with self.assertRaises(ca.ActionRefused):
                confirm(d, "dismiss", key="d" * 20)               # a reason is required
            confirm(d, "snooze", {"until": "2026-11-06"}, key="s" * 20)
            self.assertEqual(d.states(VINCE, "Vince", date(2026, 11, 5), oid=VINCE_OID)
                             ["pe-90388"]["status"], "snoozed")
            self.assertEqual(d.states(VINCE, "Vince", date(2026, 11, 7), oid=VINCE_OID), {})
            self.assertEqual(d.states("ana@plx.example", "Ana", date(2026, 11, 5)), {})
            confirm(d)
            self.assertEqual([r["status"] for r in d.log(VINCE, "Vince", oid=VINCE_OID)],
                             ["sent", "snoozed"])
            self.assertEqual(d.log("ana@plx.example", "Ana"), [])
            # ACT-006: rows that recorded the actor's object id are theirs by that id only:
            # the next holder of the same mailbox (another id, or none) sees none of them;
            # the same person under a renamed mailbox sees them all
            self.assertEqual(d.log(VINCE, "Vince", oid=COLLEAGUE_OID), [])
            self.assertEqual(d.log(VINCE, "Vince"), [])
            self.assertEqual(d.states(VINCE, "Vince", date(2026, 11, 5), oid=COLLEAGUE_OID), {})
            self.assertEqual(len(d.log("renamed@plx.example", "V", oid=VINCE_OID.upper())), 2)
            # a row journalled before ids were kept stays its mailbox's
            legacy = {"actor": {"name": "Old", "email": "old@plx.example"}}
            journal.rows = lambda: [legacy]
            self.assertEqual(d._own("old@plx.example", "Old", oid=COLLEAGUE_OID), [legacy])
            self.assertEqual(d._own("x@plx.example", "Old", oid=COLLEAGUE_OID), [])
            del journal.rows
            lines = journal.path.read_text().splitlines()
            journal.path.write_text("\n".join([lines[0].replace("2026-11-06", "2026-12-06"),
                                               *lines[1:]]) + "\n")
            with self.assertRaises(ca.ActionRefused) as refused:
                confirm(d, "mark_done", key="z" * 20)
            self.assertEqual(refused.exception.status, 503)
            self.assertEqual(len(graph.calls), 1)


if __name__ == "__main__":
    unittest.main()
