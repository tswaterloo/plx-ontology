"""One definition of "a customer's mail is waiting on us", shared by every statement that
asks it (the Home panel's ``customers_waiting``, ``customers_reply_unknown``, and any
catalogue measure or Ask statement that writes ``WITH RECURSIVE {customer_conversations}``).

The mail is captured per mailbox, and a mailbox's copy of a message carries that mailbox's own
conversation id (``email_copies.thread``): 10,959 of 48,383 messages of 30 days (12-05) sat
under different ids in different mailboxes. A conversation is therefore not one thread id. Its
key is read from the data: thread ids that hold copies of the same Internet Message-ID
(``message_id``, the one identity of a message) are the same conversation, joined to a fixed
point (a recursive reach over the threads that share a message id, so a chain of any length
is one conversation). A copy with no message id keeps its own thread id. The
mail capture stores no In-Reply-To or References header, so the Message-ID is the only
cross-mailbox identity the data offers; no subject is matched.

The conversation's latest message (any copy, any mailbox) decides: from outside our domains
(the staff directory's, as ``customers_waiting`` always read "ours") and asking something (the
model reading of that message, joined on any copy of it), it is waiting on us; a later message
from our side in ANY mailbox makes it the latest, so it is answered.

Whether we could see an answer is a fact of the capture: a mailbox is read for our outgoing
mail only when some message in it was sent by its owner (their directory address, or one the
capture saw them reply from: ``owner_replied_at``). A conversation held only by mailboxes with
none of that cannot show a reply, so it is ``reply_unknown``: not counted as waiting, reported
on its own with that reason.

Ends with the CTE ``named``: one row per conversation waiting or unknown (``reply_unknown``),
with the customer, the latest message's time, ask and mailboxes (``people``)."""
from __future__ import annotations

from typing import Any, Sequence

_SQL = r"""ours AS (SELECT DISTINCT lower(split_part(email, '@', 2)) AS d FROM staff WHERE email LIKE '%@%'),
fx AS MATERIALIZED (SELECT f.handle, f.kind, f.summary FROM comms_findings f WHERE f.said_at >= now() - interval '31 days' AND f.kind IN ('request', 'complaint')),
cp AS MATERIALIZED (SELECT c.mailbox, c.thread, nullif(c.message_id, '') AS message_id, c.handle, c.sender, c.sender_domain, c.received_at, c.customers, c.subject, c.is_bulk, c.bulk_sender, c.owner_replied_at FROM email_copies c WHERE c.thread IS NOT NULL AND c.received_at >= now() - interval '30 days'),
edges AS MATERIALIZED (SELECT DISTINCT a.thread AS a, b.thread AS b FROM cp a JOIN cp b ON b.message_id = a.message_id WHERE a.message_id IS NOT NULL),
reach(a, b) AS (SELECT a, b FROM edges UNION SELECT r.a, e.b FROM reach r JOIN edges e ON e.a = r.b),
k3 AS MATERIALIZED (SELECT a AS thread, min(b) AS k FROM reach GROUP BY a),
msgs AS MATERIALIZED (SELECT cp.*, coalesce(k3.k, cp.thread) AS conv FROM cp LEFT JOIN k3 ON k3.thread = cp.thread),
holders AS MATERIALIZED (SELECT conv, array_agg(DISTINCT mailbox) AS mailboxes FROM msgs GROUP BY conv),
sent AS MATERIALIZED (SELECT DISTINCT m.mailbox FROM msgs m JOIN staff s ON s.person_id = m.mailbox WHERE m.sender = s.email OR m.owner_replied_at IS NOT NULL),
hd AS MATERIALIZED (SELECT x.conv, x.message_id, array_agg(x.handle) AS handles FROM msgs x GROUP BY x.conv, x.message_id),
last AS (SELECT DISTINCT ON (l.conv) l.conv, l.handle, l.message_id, l.sender, l.sender_domain, l.received_at, l.customers, l.subject, l.is_bulk, l.bulk_sender, h.mailboxes FROM msgs l JOIN holders h ON h.conv = l.conv ORDER BY l.conv, l.received_at DESC, l.message_id DESC NULLS LAST, l.handle DESC),
asked AS (SELECT l.*, f.summary, NOT EXISTS (SELECT 1 FROM sent s WHERE s.mailbox = ANY(l.mailboxes)) AS reply_unknown FROM last l LEFT JOIN hd ON hd.conv = l.conv AND hd.message_id = l.message_id JOIN LATERAL (SELECT f.summary FROM fx f WHERE f.handle = ANY(coalesce(hd.handles, ARRAY[l.handle])) ORDER BY f.kind DESC, f.summary LIMIT 1) f ON true WHERE cardinality(l.customers) > 0 AND l.sender LIKE '%@%' AND {not_automated:l} AND NOT (lower(coalesce(l.sender_domain, '')) IN (SELECT d FROM ours)) AND l.received_at < now() - interval '1 day'),
named AS (SELECT a.*, coalesce(nullif(btrim(c.chain), ''), c.name) AS customer, c.customer_code, c.handle AS customer_handle, nullif(btrim(c.chain), '') AS customer_chain FROM asked a LEFT JOIN LATERAL (SELECT c.chain, c.name, c.customer_code, c.handle FROM customers c WHERE c.handle = ANY(a.customers) AND {not_retired:c.name} ORDER BY c.handle LIMIT 1) c ON true)"""


def customer_conversations_sql() -> str:
    """The CTE list a statement writes after ``WITH`` (``{customer_conversations}``), ending
    in ``named``."""
    return _SQL



def conversation_of(conn: Any, relation: str, handle: str, own: Sequence[str]) -> list[tuple]:
    """ONE message's conversation, by the same rule as ``customer_conversations_sql``: its
    mailbox's thread and every thread that shares a Message-ID with a thread reached (a fixed
    point, any chain length), read from ``relation`` (an email view; a reader's guarded one
    admits only their rows). Each round is two indexed lookups (``thread = ANY``, ``message_id
    = ANY``): a join of the guarded view with itself defeats its indexes (60 s on 3.3M rows).

    Returns one row per message (``message_id``, else the copy's own handle), oldest first:
    ``(handle, at, sender, to, cc, subject, said, attachments, mailbox, is_cited)``; the cited
    copy for the cited message, else a copy in one of ``own`` (the reader's mailboxes), else
    the one in the cited copy's mailbox, first.
    Empty when ``relation`` does not hold the cited handle (or a newer version of its copy)."""
    base = handle.split("@", 1)[0]
    cited = conn.execute(
        f"SELECT handle, thread, nullif(message_id, '') FROM {relation} WHERE handle = %(h)s "
        f"OR (handle >= %(b_at)s AND handle < %(b_hi)s) ORDER BY (handle = %(h)s) DESC, handle DESC "
        f"LIMIT 1", {"h": handle, "b_at": base + "@", "b_hi": base + "A"}).fetchone()
    if cited is None:
        return []
    cited_handle, thread, message = cited
    cited_box = conn.execute(f"SELECT mailbox FROM {relation} WHERE handle = %(c)s LIMIT 1",
                             {"c": cited_handle}).fetchone()
    threads: set[str] = set()
    ids: set[str] = set()
    next_threads = {thread} if thread else set()
    next_ids = {message} if message else set()
    while next_threads or next_ids:
        threads |= next_threads
        if next_threads:
            next_ids |= {r[0] for r in conn.execute(
                f"SELECT DISTINCT message_id FROM {relation} WHERE thread = ANY(%(t)s) "
                "AND nullif(message_id, '') IS NOT NULL", {"t": sorted(next_threads)})}
        next_ids -= ids
        ids |= next_ids
        next_threads = ({r[0] for r in conn.execute(
            f"SELECT DISTINCT thread FROM {relation} WHERE message_id = ANY(%(m)s) "
            "AND thread IS NOT NULL", {"m": sorted(next_ids)})} if next_ids else set()) - threads
        next_ids = set()
    key = "coalesce(nullif(message_id, ''), handle)"
    return conn.execute(
        f"SELECT * FROM (SELECT DISTINCT ON ({key}) handle, coalesce(sent_at, received_at) AS at, "
        f"sender, to_addresses, cc_addresses, subject, said, attachments, mailbox, "
        f"{key} = %(ck)s AS is_cited FROM {relation} "
        f"WHERE thread = ANY(%(t)s) OR handle = %(c)s "
        f"ORDER BY {key}, (handle = %(c)s) DESC, (mailbox = ANY(%(own)s)) DESC, "
        f"(mailbox = %(cm)s) DESC, handle) x "
        f"ORDER BY at NULLS FIRST, handle",
        {"t": sorted(threads), "c": cited_handle, "ck": message or cited_handle,
         "own": list(own), "cm": cited_box[0] if cited_box else None}).fetchall()
