"""Indexes of the communications tables that only make reads faster (Fable spec 15.3 step 3,
11-23 Ask run): no column, row or view changes, so no comms fingerprint moves.

Read by the table build (``business_comms.write_table`` creates them on the new table) and by
``generic_records.ensure_indexes`` (adds any the live table lacks, ``CONCURRENTLY``, one at a
time, after the disk check). One list: a second copy would drift."""
from __future__ import annotations

# (table, method, key), as ``generic_records.INDEXES``
INDEXES = (
    # a subject / name / folder found by a word fragment (``ILIKE '%croda%'``, and the OR of
    # it with a party's GIN): a trigram index, never a read of every row in the window
    ("emails", "gin", "subject gin_trgm_ops"),
    ("attachments", "gin", "name gin_trgm_ops"),
    ("sharepoint_files", "gin", "name gin_trgm_ops"),
    ("sharepoint_files", "gin", "path gin_trgm_ops"),
    # the text plx.sql's statements match by a fragment (``said ILIKE '%stork%'``, ``sender
    # ILIKE '%@intuit.com'``, ``said ~* 'PO ?1000\d'``): through the guarded view no such
    # predicate can use an index (not leakproof), so ``ontology_tools_sql_narrow`` narrows the
    # view to the handles ``sql_narrow``'s ``narrow`` finds by these (12-02: 29 of 131 live
    # statements; one read 3.3M mails for 225 s). Sized 12-02: emails said ~1.4 GB, sender
    # ~0.15 GB, the Teams four under 0.1 GB
    ("emails", "gin", "said gin_trgm_ops"),
    ("emails", "gin", "sender gin_trgm_ops"),
    ("teams_messages", "gin", "said gin_trgm_ops"),
    ("teams_messages", "gin", "sender gin_trgm_ops"),
    ("teams_messages", "gin", "author gin_trgm_ops"),
    ("teams_messages", "gin", "chat_topic gin_trgm_ops"),
    # a sender's domain or a mailbox's mail newest first, in a window
    ("emails", "btree", "sender_domain, received_at"),
    ("emails", "btree", "mailbox, received_at"),
    # assist.readings & case-insensitive sender / message-key joins (migration 0107)
    ("emails", "btree", "lower(sender)"),
    ("emails", "btree", "(coalesce(message_id, handle))"),
    # attachment extension (2.26M rows: WHERE extension = 'ics' / '.xlsx' was a 2.9s seq scan)
    ("attachments", "btree", "extension"),
    # SharePoint MIME type filters
    ("sharepoint_files", "btree", "mime_type"),
    # meetings search & iCalendar reconciliation (36k rows: subject/organizer ILIKE and ical_uid)
    ("meetings", "gin", "subject gin_trgm_ops"),
    ("meetings", "gin", "organizer gin_trgm_ops"),
    ("meetings", "btree", "ical_uid"),
    ("meetings", "btree", "mailbox, start_at"),
)


def for_table(table: str) -> tuple[tuple[str, str], ...]:
    """(method, key) of each index ``table`` holds."""
    return tuple((m, k) for t, m, k in INDEXES if t == table)
