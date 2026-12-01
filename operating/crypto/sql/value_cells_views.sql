-- The views over ontology.value_cells once its declared personal cells are sealed
-- (operating/crypto/cells.py; run by tools/crypto_convert.py at the swap as the manifest's
-- views_sql, inside the swap's transaction; the rollback puts the saved definitions back).
-- object_values_typed reads a sealed cell's value opened in the session (plx_aead: the
-- reader's key pack, comms.attach_reader): every reader of the view gets the same value as
-- before; a session without the cell's key raises, never reads NULL. The other cells keep
-- their stored value (coalesce: plx_open is not called for them). value_words reads the
-- stored value: a sealed cell's words are not in the word index (open decision
-- devloop/DECISIONS/open-cells-1201-readers.md 2). Definitions as migrations 0008 and 0011,
-- the opened value the only change (plx_open_cell: the row key made in C from src and field) (operating/tests/test_crypto_cells.py compares them).
CREATE OR REPLACE VIEW ontology.object_values_typed AS SELECT
    v.object_id, f.property, k.value_type,
    coalesce(c.value, plx_open_cell(c.value_enc, 'ontology.value_cells', 'value_enc', c.src, c.field)) AS value,
    k.unit, k.quantity_role, c.currency,
    k.tax_basis, c.currency_citation, v.l1_handle, f.field_path,
    coalesce(s.digest, v.digest) AS digest, coalesce(s.lineage, v.lineage) AS lineage,
    s.binding_id, k.parser, k.authority_rank, k.markings, s.recorded_at, s.superseded_at,
    c.value_num,
    CASE WHEN k.value_type IN ('date', 'timestamp') THEN c.value END AS value_time,
    c.src, c.field, c.kind, s.ver
  FROM ontology.value_cells c
  JOIN ontology.value_sources s ON s.src = c.src
  JOIN ontology.object_versions v ON v.ver = s.ver
  JOIN ontology.value_fields f ON f.field = c.field
  JOIN ontology.value_kinds k ON k.kind = c.kind;

CREATE OR REPLACE VIEW ontology.value_words AS SELECT
    (c.src << 20) | o.ord AS row_no, c.src, c.field, ontology.sq_words(c.value) AS words
  FROM ontology.value_cells c
  JOIN ontology.value_field_order o ON o.field = c.field
 WHERE c.value_num IS NULL AND c.value IS NOT NULL
   AND c.kind IN (SELECT kind FROM ontology.value_kinds
                   WHERE value_type IN ('text', 'identifier', 'enum'))
   AND NOT EXISTS (SELECT 1 FROM ontology.packed_sources p WHERE p.src = c.src);
