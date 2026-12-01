-- plx_aead 1.0 (deploy/pg/plx_aead): installed by deploy/pg/plx_aead/install.sh, never by a
-- migration. Grants are the setup's (python3 -m operating.crypto.comms_setup): EXECUTE on the
-- session functions for the API's and the build's roles only, on the opening functions for
-- the readers' roles.
\echo Use "CREATE EXTENSION plx_aead" to load this file. \quit

CREATE FUNCTION plx_crypto_set_session(bytea) RETURNS integer
  AS 'MODULE_PATHNAME', 'plx_crypto_set_session' LANGUAGE C STRICT VOLATILE PARALLEL UNSAFE;
-- a reader's key pack: (16-byte key id || 32-byte key || 25-byte scope)*, the data keys of the
-- scopes that reader may read, unwrapped by the API through KMS; never a master key. The tag
-- (16-64 hex): the pack opens values only in a transaction whose plx_aead.reader is that tag
CREATE FUNCTION plx_crypto_set_keys(bytea, text) RETURNS integer
  AS 'MODULE_PATHNAME', 'plx_crypto_set_keys' LANGUAGE C STRICT VOLATILE PARALLEL UNSAFE;
-- NULL when this session may load keys, else why not (standby, not the key host, a log that
-- could keep bind parameters): asked before any key is sent
CREATE FUNCTION plx_crypto_may_load() RETURNS text
  AS 'MODULE_PATHNAME', 'plx_crypto_may_load' LANGUAGE C VOLATILE PARALLEL UNSAFE;
CREATE FUNCTION plx_crypto_clear() RETURNS void
  AS 'MODULE_PATHNAME', 'plx_crypto_clear' LANGUAGE C VOLATILE PARALLEL UNSAFE;
CREATE FUNCTION plx_crypto_loaded() RETURNS integer
  AS 'MODULE_PATHNAME', 'plx_crypto_loaded' LANGUAGE C VOLATILE PARALLEL SAFE;
-- table, column, row key: where the value lives (the AAD); a value moved elsewhere fails.
-- COST 25 (~0.5 us a value, measured): the planner tests cheaper conditions first and opens
-- after a sort and limit where it can
CREATE FUNCTION plx_open(bytea, text, text, text) RETURNS bytea
  AS 'MODULE_PATHNAME', 'plx_open' LANGUAGE C STRICT STABLE PARALLEL SAFE COST 25;
CREATE FUNCTION plx_open_body(bytea, text, text, text) RETURNS bytea
  AS 'MODULE_PATHNAME', 'plx_open_body' LANGUAGE C STRICT STABLE PARALLEL SAFE COST 25;
CREATE FUNCTION plx_open_text(text, text, text, text) RETURNS text
  AS 'MODULE_PATHNAME', 'plx_open_text' LANGUAGE C STRICT STABLE PARALLEL SAFE COST 25;
-- the id a sealed candidate set names a row by (first 8 bytes of SHA-256 of its handle): the
-- door view's table carries an expression index on it (operating/pg/comms_indexes.py); it
-- cannot fail on any input, so it may stand inside the door's security barrier (LEAKPROOF);
-- a hash of a row key the reader already sees: EXECUTE stays with PUBLIC
CREATE FUNCTION plx_handle_id(text) RETURNS bigint
  AS 'MODULE_PATHNAME', 'plx_handle_id' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE LEAKPROOF;
-- + scope (an opaque crypto.comms_scopes id) and period ('YYYY-MM'): the data key it is
-- sealed under; a fresh random nonce each call
CREATE FUNCTION plx_seal_text(text, text, text, text, text, text) RETURNS text
  AS 'MODULE_PATHNAME', 'plx_seal_text' LANGUAGE C VOLATILE PARALLEL RESTRICTED;
CREATE FUNCTION plx_seal(bytea, text, text, text, text, text) RETURNS bytea
  AS 'MODULE_PATHNAME', 'plx_seal' LANGUAGE C VOLATILE PARALLEL RESTRICTED;

REVOKE ALL ON FUNCTION plx_crypto_set_session(bytea), plx_crypto_set_keys(bytea, text),
  plx_crypto_may_load(), plx_crypto_clear(),
  plx_open(bytea, text, text, text), plx_open_body(bytea, text, text, text),
  plx_open_text(text, text, text, text), plx_seal_text(text, text, text, text, text, text),
  plx_seal(bytea, text, text, text, text, text) FROM PUBLIC;

-- a sealed cell keyed (src, field) (ontology.value_cells): its row key made in C from the two
-- integers (operating/crypto/cells.py); STRICT, COST 25 as plx_open; EXECUTE as plx_open's
CREATE FUNCTION plx_open_cell(bytea, text, text, bigint, integer) RETURNS text
  AS 'MODULE_PATHNAME', 'plx_open_cell' LANGUAGE C STRICT STABLE PARALLEL SAFE COST 25;
REVOKE ALL ON FUNCTION plx_open_cell(bytea, text, text, bigint, integer) FROM PUBLIC;
