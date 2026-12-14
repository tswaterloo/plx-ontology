"""The per-item read rules of mail and Teams chats inside ``plx.table``'s one statement
(Teams: ``TeamsRules``).

``plx.table`` counts a captured message (``Email``) only when the mail item gate
(``OntologyTools._item_allowed`` -> ``CaseRuntime.resolve_citation`` ->
``RuntimeCitations.mail_capture``) would serve it to the reader: a message of a mailbox
``visible_mailboxes`` serves this reader (bound as the audience keys ``mail:<mailbox id>``;
the people guard usable, else nothing is served and the call is refused). Who sent,
received or was copied on a message decides nothing:
no participant, undecided address or Bcc is read here.

Attachments, the types derived from mail, SharePoint, Teams channels and files stay
refused: their permissions (item ACLs) are not held in Postgres."""

from __future__ import annotations

from typing import Any, Mapping

from operating.ontology_tools_identity import ToolError

# Record types read through the mail item gate's rules here.
MAIL_TYPES = frozenset({"Email"})
MAIL_SCHEME = "graph-mail"


class MailRules:
    """One reader's mail parts for one ``plx.table`` call (module doc). Raises
    ``ToolError`` when the gate's parts cannot be computed (no capture, no usable people
    guard, no runtime): nothing is then counted from mail, and the caller is told."""

    scheme = MAIL_SCHEME
    columns = ""
    withheld_note = "one this call could not decide"

    def __init__(self, base: Any, actor: Any) -> None:
        runtime = getattr(getattr(base, "item_gate", None), "runtime", None)
        if runtime is None:
            raise ToolError("not_served", "this host decides mail per item through no "
                            "case runtime, so plx.table cannot apply its rules",
                            "use plx.find or plx.documents")
        holds = getattr(runtime, "_holds_mail_capture", None)
        if not callable(holds) or not holds():
            raise ToolError("not_served", "this host holds no mail capture plx.table can "
                            "decide mail with", "use plx.find or plx.documents")
        refusal = runtime.exclusion_refusal()
        if refusal:
            raise ToolError("unavailable", "the people exclusion cannot be read now, so no "
                            "mail is served", None)
        from operating.ontology_tools_evidence import RuntimeCitations
        reader = RuntimeCitations(runtime, mail_capture_dir=runtime.mail_capture_dir)
        try:
            audience = runtime.live.audience
            gated = runtime.employee_gate(actor)
            with reader._mail_store() as store:
                boxes = (reader.visible_mailboxes(store, gated, audience)
                         if audience.may_read_any(gated, "mail:") else frozenset())
        except Exception:  # noqa: BLE001 - the gate would deny: refuse, never guess
            raise ToolError("unavailable", "the mail capture cannot be read now, so no "
                            "mail is served") from None
        self.keys = sorted(f"mail:{box}" for box in boxes)

    def learn(self, probe: Mapping[str, Any], until: float | None = None) -> None:
        """Nothing is left for a second pass: the mailbox decides in SQL."""

    @staticmethod
    def needs_second(got: Mapping[str, Any]) -> bool:
        return False

    def audience_sql(self, alias: str, q: Any) -> str:
        """The record's audience key one of the mailboxes the gate serves this reader."""
        return f"{alias}.audience_key = ANY({q.bind(self.keys)}::text[])"

    def join(self, q: Any, ver: str = "v.ver") -> str:
        """Mail needs no lateral join (no participant is read)."""
        return ""

    def deny_sql(self, q: Any, handle: str = "v.l1_handle") -> str:
        return "false"

    def ok_sql(self, q: Any, handle: str = "r._h") -> str:
        return "true"

    def extras_sql(self, matched: str, q: Any) -> str:
        return ", 'withheld_items', 0"

    def gaps(self) -> list[str]:
        return []


# --------------------------------------------------------------------------- Teams

TEAMS_TYPES = frozenset({"TeamsChatMessage"})
TEAMS_SCHEME = "teams-chat"
TEAMS_MAX = 60_000


class TeamsRules:
    """One reader's Teams chat rules for one ``plx.table`` call. A captured chat message
    counts only when the item gate would serve it to the reader, decided by the gate's
    own function over the host's Teams capture (``CaseRuntime.capture_resolve_many``: the
    live audience, the employee's own item ACL check over the message's and the chat's
    latest captured membership with its visible-history start and capture-age bound, the
    people rule over the sender, the participants and the membership, object ids only),
    read in batches:

    * the first pass returns the matching messages' handles (at most ``TEAMS_MAX``); each
      is decided by that function and bound for the second pass. A message the gate
      refuses is not there (never counted, never withheld); one not decided (past the cap,
      or past the time the call leaves its second pass) is ``withheld``;
    Raises ``ToolError`` when the gate's parts are not there (no runtime, no live audience,
    no Teams capture) or the people guard is not usable: nothing is counted from Teams."""

    scheme = TEAMS_SCHEME
    columns = ""
    withheld_note = "one this call could not decide"

    def __init__(self, base: Any, actor: Any) -> None:
        runtime = getattr(getattr(base, "item_gate", None), "runtime", None)
        if runtime is None or not callable(getattr(runtime, "capture_resolve_many", None)) \
                or not callable(getattr(runtime, "teams_chat_units", None)):
            raise ToolError("not_served", "this host decides Teams messages per item "
                            "through no case runtime, so plx.table cannot apply its rules",
                            "use plx.find or plx.documents")
        from integrations.capture_teams import DB_FILE, STORE_DIR
        if getattr(runtime, "live", None) is None or not (
                runtime.state_dir / STORE_DIR / DB_FILE).is_file():
            raise ToolError("not_served", "this host holds no Teams capture plx.table can "
                            "decide messages with", "use plx.find or plx.documents")
        if runtime.exclusion_refusal():
            raise ToolError("unavailable", "the people exclusion cannot be read now, so no "
                            "Teams message is served", None)
        self.runtime, self.actor = runtime, actor
        # the chats whose membership admits the reader at all: no message of another chat
        # is read, counted or withheld (``CaseRuntime.teams_chat_units``)
        self.keys = sorted(runtime.teams_chat_units(actor))
        self.ok: set[str] = set()
        self.deny: set[str] = set()
        self.capped = False

    def learn(self, probe: Mapping[str, Any], until: float | None = None) -> None:
        """Decide the handles a first pass returned (``probe['teams']``) with the gate's
        function; those not decided by ``until`` stay undecided (withheld)."""
        handles = [h for h in probe.get("teams") or () if isinstance(h, str)
                   and h not in self.ok and h not in self.deny]
        if len(handles) > TEAMS_MAX:
            self.capped = True
            handles = handles[:TEAMS_MAX]
        try:
            got = self.runtime.capture_resolve_many(handles, self.actor, until=until)
        except Exception:  # noqa: BLE001 - undecided: withheld, never counted
            got = {}
        if len(got) < len(handles):
            self.capped = True
        for handle, result in got.items():
            if result is None:
                self.deny.add(handle)
                continue
            self.ok.add(handle)

    @staticmethod
    def needs_second(got: Mapping[str, Any]) -> bool:
        return bool(got.get("teams"))

    def audience_sql(self, alias: str, q: Any) -> str:
        return f"{alias}.audience_key = ANY({q.bind(self.keys)}::text[])"

    def join(self, q: Any, ver: str = "v.ver") -> str:
        """Teams messages need no lateral join."""
        return ""

    def deny_sql(self, q: Any, handle: str = "v.l1_handle") -> str:
        """True for a message the gate refuses this reader (not there)."""
        return f"({handle} = ANY({q.bind(sorted(self.deny))}::text[]))"

    def ok_sql(self, q: Any, handle: str = "r._h") -> str:
        """True for a kept message the gate serves."""
        return f"({handle} = ANY({q.bind(sorted(self.ok))}::text[]))"

    def extras_sql(self, matched: str, q: Any) -> str:
        """The matching messages not decided yet, and how many the rules withheld."""
        decided = q.bind(sorted(self.ok | self.deny))
        return (", 'teams', (SELECT json_agg(x.h) FROM (SELECT DISTINCT r._h AS h FROM kept r "
                f"WHERE r._fok AND ({matched}) AND NOT (r._h = ANY({decided}::text[])) "
                f"ORDER BY 1 LIMIT {TEAMS_MAX + 1}) x), "
                "'withheld_items', (SELECT count(*) FROM kept r WHERE r._fok AND NOT r._ok)")

    def gaps(self) -> list[str]:
        if not self.capped:
            return []
        return [f"more Teams messages matched than this call could decide (at most "
                f"{TEAMS_MAX}, within its time): the rest are withheld (narrow the request)"]


def item_family(otype: str) -> str | None:
    if otype in MAIL_TYPES:
        return "mail"
    return "teams" if otype in TEAMS_TYPES else None


def item_rules(family: str, base: Any, actor: Any) -> Any:
    """The rules of ``family`` (``item_family``) for one reader and call."""
    return (MailRules if family == "mail" else TeamsRules)(base, actor)


__all__ = ["MAIL_TYPES", "TEAMS_TYPES", "MailRules", "TeamsRules", "item_family",
           "item_rules"]
