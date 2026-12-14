-- 0126_document_readings: what a captured document IS, who issued it and to whom, read by a
-- model from the document's own text and its carrier (``operating/document_readings.py``;
-- code audit B 12-08, findings 2 and 10; audit D 12-08, finding 5), attached to every object
-- holding it. HIDE NOTHING (owner 12-09): no object, value or link is withheld, superseded or
-- removed; the store's own type stays beside the reading with its origin.
-- * ``ontology.document_readings``: one row per document (``doc_key``: its content digest,
--   plus the member path for a member of a container), the reading's kind in the model's own
--   words, the record type the model mapped it to (a document type of
--   ``ontology/schema/document_fields.json``, another kind such as ``FormulaSheet``, or
--   ``none``), issuer, recipient, parties and the records it is about, each with the words
--   that show them, the model's reason, route (local or escalated) and status. Written only by
--   ``python3 -m operating.document_readings load``.
-- * ``ontology.document_object_types``: one row per live object holding a read document: the
--   type the store holds it as (``held_as``, the title rule's), the type the reading maps it to
--   (``read_as``), the reading (``doc_key``) and its confidence. Written only by ``apply``.
-- * ``ontology.document_reading_of``: each object with its reading, and ``supersedes``: where a
--   reader names one type, the reading's (read at high confidence, never for a file's own
--   type), the stored type beside it.
-- * ``ontology.document_reading_undo``: what each ``apply`` replaced (``undo --run``): the
--   object-type rows it changed and the rows of ``ontology.own_issued_documents`` it retired.
-- * ``ontology.own_issued_documents`` (0038, the retired Sage record-line rule's list of PLX's
--   own invoices and confirmations) is NOT touched here: ``apply`` retires a row of it only
--   once that object carries an ok reading (kept in the undo table, what =
--   'own_issued_retired'), so nothing the list kept out is let in before the model has read it.
-- No objects, value or link row changes here: no digest moves.
-- Undo: DROP VIEW ontology.document_reading_of; INSERT the 'own_issued_retired' rows of
-- ontology.document_reading_undo back into ontology.own_issued_documents
-- (jsonb_populate_record); DROP TABLE ontology.document_readings,
-- ontology.document_object_types, ontology.document_reading_undo.
CREATE TABLE IF NOT EXISTS ontology.document_readings (
    doc_key       text PRIMARY KEY,
    read_ver      integer NOT NULL,
    status        text NOT NULL CHECK (status IN ('ok', 'failed')),
    reason        text,
    model         text NOT NULL,
    route         text NOT NULL CHECK (route IN ('local', 'escalated')),
    kind          text,
    record_type   text,
    issuer        jsonb,
    recipient     jsonb,
    parties       jsonb,
    about         jsonb,
    confidence    text CHECK (confidence IN ('high', 'medium', 'low')),
    why           text,
    held_as       text[] NOT NULL,
    text_chars    integer NOT NULL,
    local_reading jsonb,
    read_at       timestamptz NOT NULL,
    CHECK (status <> 'ok' OR (record_type IS NOT NULL AND kind IS NOT NULL
                              AND confidence IS NOT NULL)));
CREATE TABLE IF NOT EXISTS ontology.document_object_types (
    object_id  text PRIMARY KEY,
    held_as    text NOT NULL,
    read_as    text NOT NULL,
    doc_key    text NOT NULL,
    confidence text NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
    run_id     text NOT NULL,
    at         timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS document_object_types_by_doc
    ON ontology.document_object_types (doc_key);
CREATE INDEX IF NOT EXISTS document_object_types_by_run
    ON ontology.document_object_types (run_id);
CREATE TABLE IF NOT EXISTS ontology.document_reading_undo (
    run_id     text NOT NULL,
    what       text NOT NULL CHECK (what IN ('object_type', 'own_issued_retired')),
    row_data   jsonb NOT NULL,
    at         timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS document_reading_undo_by_run
    ON ontology.document_reading_undo (run_id, what);

CREATE OR REPLACE VIEW ontology.document_reading_of AS
SELECT t.object_id, t.held_as, t.read_as,
       (t.confidence = 'high' AND r.status = 'ok'
        AND t.held_as NOT IN ('Attachment', 'ContainerMember', 'SharePointFile')) AS supersedes,
       t.confidence, r.kind, r.issuer, r.recipient, r.parties, r.about, r.why, r.model,
       r.route, r.read_at, t.doc_key
FROM ontology.document_object_types t
JOIN ontology.document_readings r ON r.doc_key = t.doc_key;

COMMENT ON TABLE ontology.document_readings IS
    'One model reading per captured document: what it is (kind, in the model''s words), the '
    'record type it maps to, issuer, recipient, parties and the records it is about, each with '
    'a quote that stands in the document. Failed readings are kept with their reason.';
COMMENT ON VIEW ontology.document_reading_of IS
    'Each object holding a read document: held_as (the store''s title-rule type), read_as (the '
    'model reading''s type), supersedes (the reading''s type is the one to name, high '
    'confidence), and the reading. Nothing is hidden: both types stay.';


DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['plx_api', 'plx_eval', 'plx_ask_full'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('GRANT SELECT ON ontology.document_readings, '
                           'ontology.document_object_types, ontology.document_reading_of TO %I',
                           r);
        END IF;
    END LOOP;
END
$$;
