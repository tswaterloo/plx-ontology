/*
 * plx_aead: open and seal operating/crypto envelope-v1 values (class comms) inside Postgres,
 * for sessions the API has loaded the comms database-open key into.
 *
 * Why in the database: Ask's model-written SQL (plx.sql) and every SQL reader filter, join and
 * group on message text (ILIKE, =, GROUP BY). The guarded views open the text in place, so the
 * SQL a reader or the model writes is unchanged; a dump, a backup, a replica, the disk, or any
 * session without the key reads ciphertext. Design and limits: docs/data-protection.md 9 and 13.
 *
 * Keys
 *   The API, after KMS unwraps it, loads the comms database-open key (DOK, a comms-class data
 *   key of scope "db-open") into the session: SELECT plx_crypto_set_session($1), $1 = packed
 *   (16-byte key id || 32-byte key)*, a bind parameter, never statement text. It is held in
 *   the custom setting plx_aead.session (superuser-only to read or set, hidden from SHOW ALL,
 *   kept through RESET ALL, never in a file), so parallel workers receive it with the other
 *   settings and decrypting scans keep their workers. A comms data key (DEK) is opened on
 *   first use from crypto.data_keys.db_wrapped (AES-256-GCM under the DOK, AAD binding key id,
 *   scope and period) through crypto.comms_dek() and cached in this backend's memory; a
 *   backend that misses many keys loads them all at once (crypto.comms_deks()).
 *
 * Values
 *   bytea: the envelope itself (version 1, class 1, key id, nonce, ciphertext, tag).
 *   text:  U+FDD0 (a Unicode noncharacter, reserved for internal use) + base64(envelope).
 *   AAD = "plx-envelope-v1\0" + header + length-prefixed table, column, row key, scope; the
 *   scope is the data key's own (crypto.data_keys.scope).
 *   plx_open_text / plx_open_body return a value that is not ours (no marker; a zlib body)
 *   unchanged: rows written before the switch read as before. A marked value that does not
 *   open raises an ERROR (never NULL, never the ciphertext).
 */
#include "postgres.h"
#include "fmgr.h"
#include "executor/spi.h"
#include "access/genam.h"
#include "access/parallel.h"
#include "access/xlog.h"
#include "access/htup_details.h"
#include "access/stratnum.h"
#include "access/table.h"
#include "utils/rel.h"
#include "utils/relcache.h"
#include "mb/pg_wchar.h"
#include "miscadmin.h"
#include "utils/builtins.h"
#include "utils/guc.h"
#include "utils/hsearch.h"
#include "utils/memutils.h"
#include "varatt.h"
#include "catalog/pg_type_d.h"
#include "catalog/pg_collation_d.h"
#include "catalog/pg_operator_d.h"
#include "funcapi.h"
#include "nodes/makefuncs.h"
#include "nodes/nodeFuncs.h"
#include "optimizer/optimizer.h"
#include "optimizer/planner.h"
#include "parser/parse_func.h"
#include "catalog/namespace.h"
#include "parser/parsetree.h"
#include "utils/array.h"
#include "utils/fmgroids.h"
#include "utils/jsonb.h"
#include "utils/lsyscache.h"
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>
#include <openssl/evp.h>
#include <openssl/rand.h>
#include <string.h>

PG_MODULE_MAGIC;

#define ID_LEN 16
#define KEY_LEN 32
#define NONCE_LEN 12
#define TAG_LEN 16
#define HDR_LEN (2 + ID_LEN + NONCE_LEN)
#define CLASS_COMMS 1
#define ENV_LABEL "plx-envelope-v1"     /* + NUL: 16 bytes, as envelope.py */
#define ENV_LABEL_LEN 16
#define DOK_LABEL "plx-dok-v1"          /* + NUL: 11 bytes, as comms.py */
#define DOK_LABEL_LEN 11
#define WRAPPED_LEN (NONCE_LEN + KEY_LEN + TAG_LEN)
#define MARK "\xEF\xB7\x90"             /* U+FDD0 in UTF-8 */
#define MARK_LEN 3
#define MAX_TEXT 64                     /* scope and period are short opaque ids */
#define BULK_AFTER 2048                 /* misses in one backend before every key is loaded
                                         * (a miss reads one row, ~10 us; loading all ~30 ms) */

typedef struct { unsigned char id[ID_LEN]; unsigned char key[KEY_LEN]; } Dok;
typedef struct
{
	unsigned char id[ID_LEN];           /* hash key */
	unsigned char key[KEY_LEN];
	char scope[MAX_TEXT + 1];
	bool destroyed;
	EVP_CIPHER_CTX *dec;                /* AES-256-GCM with this key set: only the nonce per value */
} Dek;
typedef struct { char slot[2 * MAX_TEXT + 2]; unsigned char id[ID_LEN]; } WriteSlot;

static char *session_guc = NULL;
static char *keys_guc = NULL;           /* the reader's pack, hex (plx_aead.keys) */
static size_t nkeys = 0;
/* The pack is usable only inside a transaction of the reader it was loaded for: the API loads
 * it with a tag (plx_aead.keys_tag) and the permission door's transaction sets the same tag as
 * a transaction-local plx_aead.reader (operating.ontology_tools_sql.scoped_read). A pooled
 * connection that keeps one reader's pack therefore opens nothing for any other statement on
 * it (another borrower, a read outside the door): ``pack_open`` false, every value refused. */
static char *keys_tag_guc = NULL;
static char *reader_guc = NULL;
static bool pack_open = false;
static bool tag_matches(const char *tag, const char *reader);
/* keys are loaded only where the server's own configuration file says this is the primary
 * (plx_aead.key_host), never on a hot standby (RecoveryInProgress) */
static bool key_host = false;
static Dok *doks = NULL;
static int ndoks = 0;
static HTAB *deks = NULL;
static HTAB *writes = NULL;
static int misses = 0;
static bool bulk_loaded = false;
static SPIPlanPtr plan_write = NULL;
static Dek *last_dek = NULL;

void _PG_init(void);
static char *cand_socket = NULL;
static planner_hook_type prev_planner = NULL;
static PlannedStmt *plx_planner(Query *parse, const char *query_string, int cursorOptions,
								ParamListInfo boundParams);
static void assign_session(const char *newval, void *extra);
static const char *show_session(void);

static void forget_deks(void);
static Dek *keep_dek(const unsigned char *id, const unsigned char *key, const char *scope,
					 bool destroyed);

static void
forget_keys(void)
{
	if (doks)
	{
		explicit_bzero(doks, sizeof(Dok) * ndoks);
		pfree(doks);
	}
	doks = NULL;
	ndoks = 0;
	forget_deks();
}

/* the data keys this backend has opened (cipher contexts, key bytes): dropped */
static void
forget_deks(void)
{
	if (deks)
	{
		HASH_SEQ_STATUS st;
		Dek *d;

		hash_seq_init(&st, deks);
		while ((d = hash_seq_search(&st)) != NULL)
		{
			explicit_bzero(d->key, KEY_LEN);
			if (d->dec)
				EVP_CIPHER_CTX_free(d->dec);    /* frees (and clears) its key schedule */
		}
		hash_destroy(deks);
	}
	if (writes)
		hash_destroy(writes);
	deks = NULL;
	writes = NULL;
	last_dek = NULL;
	misses = 0;
	bulk_loaded = false;
}

static int
hexval(char c)
{
	if (c >= '0' && c <= '9')
		return c - '0';
	if (c >= 'a' && c <= 'f')
		return c - 'a' + 10;
	return -1;
}

/* the setting holds lower-case hex of the pack; parsed into DOKs whenever it is assigned
 * (this backend, or a parallel worker restoring the leader's settings) */
static void
assign_session(const char *newval, void *extra)
{
	size_t n, i;

	forget_keys();
	if (newval == NULL || newval[0] == '\0')
		return;
	n = strlen(newval);
	if (n % (2 * sizeof(Dok)) != 0)
		return;                         /* refused by the check hook; never reached */
	doks = MemoryContextAllocZero(TopMemoryContext, n / 2);
	for (i = 0; i < n / 2; i++)
		((unsigned char *) doks)[i] = (hexval(newval[2 * i]) << 4) | hexval(newval[2 * i + 1]);
	ndoks = (int) (n / (2 * sizeof(Dok)));
}

static bool
check_session(char **newval, void **extra, GucSource source)
{
	size_t n, i;

	if (*newval == NULL || (*newval)[0] == '\0')
		return true;
	n = strlen(*newval);
	if (n % (2 * sizeof(Dok)) != 0)
		return false;
	for (i = 0; i < n; i++)
		if (hexval((*newval)[i]) < 0)
			return false;
	return true;
}

/* A reader's key pack: the data keys of the scopes this reader may read, and nothing else
 * (the API unwraps them through KMS for that reader and loads them once per pooled
 * connection). Held as the hidden setting plx_aead.keys: lower-case hex of records sorted by
 * key id, each key id (16) || key (32) || scope (25 bytes, 'c' + 24 hex, crypto.comms_scopes).
 * A parallel worker receives it with the other settings and finds a key by binary search in
 * the text itself: nothing is parsed or copied per worker. */
#define PACK_SCOPE 25
#define PACK_REC (ID_LEN + KEY_LEN + PACK_SCOPE)
#define PACK_HEX (2 * PACK_REC)

static bool
check_keys(char **newval, void **extra, GucSource source)
{
	size_t n, i;

	if (*newval == NULL || (*newval)[0] == '\0')
		return true;
	n = strlen(*newval);
	if (n % PACK_HEX != 0)
		return false;
	if (IsParallelWorker())
		return true;                    /* the leader checked it */
	for (i = 0; i < n; i++)
		if (hexval((*newval)[i]) < 0)
			return false;
	for (i = PACK_HEX; i < n; i += PACK_HEX)   /* sorted, each key once */
		if (memcmp(*newval + i - PACK_HEX, *newval + i, 2 * ID_LEN) >= 0)
			return false;
	return true;
}

static void
assign_keys(const char *newval, void *extra)
{
	forget_deks();
	nkeys = (newval == NULL) ? 0 : strlen(newval) / PACK_HEX;
	pack_open = tag_matches(keys_tag_guc, reader_guc);
}

static bool
tag_matches(const char *tag, const char *reader)
{
	return nkeys > 0 && tag != NULL && tag[0] != '\0' && reader != NULL
		&& strcmp(tag, reader) == 0;
}

static void
assign_keys_tag(const char *newval, void *extra)
{
	pack_open = tag_matches(newval, reader_guc);
}

static void
assign_reader(const char *newval, void *extra)
{
	pack_open = tag_matches(keys_tag_guc, newval);
}

/* plx_aead.key_host: only from a configuration file (the primary's own conf.d, which a base
 * backup does not copy) or a superuser's session (tests, a rehearsal on a copy); never from
 * ALTER ROLE / ALTER DATABASE, which live in the catalog and so reach every standby and copy */
static bool
check_key_host(bool *newval, void **extra, GucSource source)
{
	if (*newval && (source == PGC_S_DATABASE || source == PGC_S_USER ||
					source == PGC_S_DATABASE_USER || source == PGC_S_GLOBAL))
	{
		GUC_check_errdetail("plx_aead.key_host is set in the primary's configuration file only.");
		return false;
	}
	return true;
}

static const char *
show_keys(void)
{
	return nkeys > 0 ? "(loaded)" : "(none)";
}

static void
unhex(const char *h, unsigned char *out, size_t n)
{
	size_t i;

	for (i = 0; i < n; i++)
		out[i] = (hexval(h[2 * i]) << 4) | hexval(h[2 * i + 1]);
}

/* the reader pack's key ``id``, or NULL (not one of this reader's keys) */
static Dek *
pack_dek(const unsigned char *id)
{
	char want[2 * ID_LEN];
	static const char digits[] = "0123456789abcdef";
	size_t lo = 0, hi = nkeys;
	int i;

	for (i = 0; i < ID_LEN; i++)
	{
		want[2 * i] = digits[id[i] >> 4];
		want[2 * i + 1] = digits[id[i] & 15];
	}
	while (lo < hi)
	{
		size_t mid = lo + (hi - lo) / 2;
		const char *rec = keys_guc + mid * PACK_HEX;
		int c = memcmp(rec, want, 2 * ID_LEN);

		if (c == 0)
		{
			unsigned char key[KEY_LEN];
			char scope[PACK_SCOPE + 1];
			Dek *d;

			unhex(rec + 2 * ID_LEN, key, KEY_LEN);
			unhex(rec + 2 * (ID_LEN + KEY_LEN), (unsigned char *) scope, PACK_SCOPE);
			scope[PACK_SCOPE] = '\0';
			d = keep_dek(id, key, scope, false);
			explicit_bzero(key, KEY_LEN);
			return d;
		}
		if (c < 0)
			lo = mid + 1;
		else
			hi = mid;
	}
	return NULL;
}

static const char *
show_session(void)
{
	return (ndoks > 0) ? "(loaded)" : "(none)";
}

void
_PG_init(void)
{
	DefineCustomStringVariable("plx_aead.session",
							   "comms database-open key of this session (loaded by the API)",
							   NULL, &session_guc, "", PGC_SUSET,
							   GUC_SUPERUSER_ONLY | GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE |
							   GUC_NO_RESET_ALL | GUC_DISALLOW_IN_FILE |
							   GUC_DISALLOW_IN_AUTO_FILE,
							   check_session, assign_session, show_session);
	DefineCustomStringVariable("plx_aead.keys",
							   "the data keys of the scopes this session's reader may read (loaded by the API)",
							   NULL, &keys_guc, "", PGC_SUSET,
							   GUC_SUPERUSER_ONLY | GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE |
							   GUC_NO_RESET_ALL | GUC_DISALLOW_IN_FILE |
							   GUC_DISALLOW_IN_AUTO_FILE,
							   check_keys, assign_keys, show_keys);
	DefineCustomStringVariable("plx_aead.keys_tag",
							   "which reader's transactions may use the loaded key pack (loaded with it)",
							   NULL, &keys_tag_guc, "", PGC_SUSET,
							   GUC_SUPERUSER_ONLY | GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE |
							   GUC_NO_RESET_ALL | GUC_DISALLOW_IN_FILE |
							   GUC_DISALLOW_IN_AUTO_FILE,
							   NULL, assign_keys_tag, NULL);
	DefineCustomStringVariable("plx_aead.reader",
							   "the reader of this transaction (set locally by the permission door)",
							   NULL, &reader_guc, "", PGC_USERSET,
							   GUC_NOT_IN_SAMPLE | GUC_DISALLOW_IN_FILE | GUC_DISALLOW_IN_AUTO_FILE,
							   NULL, assign_reader, NULL);
	DefineCustomBoolVariable("plx_aead.key_host",
							 "this server is the primary: sessions may load comms keys",
							 NULL, &key_host, false, PGC_SUSET, GUC_NOT_IN_SAMPLE,
							 check_key_host, NULL, NULL);
	DefineCustomStringVariable("plx_aead.candidate_socket",
							   "local socket of the sealed candidate index (docs/sealed-candidates-api.md)",
							   NULL, &cand_socket, "", PGC_SUSET, GUC_NOT_IN_SAMPLE,
							   NULL, NULL, NULL);
	MarkGUCPrefixReserved("plx_aead");
	prev_planner = planner_hook;
	planner_hook = plx_planner;
}

static void
need_session(void)
{
	if (ndoks == 0 && nkeys == 0)
		ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
						errmsg("plx_crypto: this session holds no comms key"),
						errhint("The API loads it on every connection (operating.crypto.comms.attach).")));
}

static void
need_tables(void)
{
	HASHCTL ctl;

	if (deks == NULL)
	{
		memset(&ctl, 0, sizeof(ctl));
		ctl.keysize = ID_LEN;
		ctl.entrysize = sizeof(Dek);
		ctl.hcxt = TopMemoryContext;
		deks = hash_create("plx_aead deks", 1024, &ctl, HASH_ELEM | HASH_BLOBS | HASH_CONTEXT);
	}
	if (writes == NULL)
	{
		memset(&ctl, 0, sizeof(ctl));
		ctl.keysize = 2 * MAX_TEXT + 2;
		ctl.entrysize = sizeof(WriteSlot);
		ctl.hcxt = TopMemoryContext;
		writes = hash_create("plx_aead writes", 256, &ctl, HASH_ELEM | HASH_STRINGS | HASH_CONTEXT);
	}
}

static void
put_len(unsigned char *p, uint32 n)
{
	p[0] = n >> 24; p[1] = n >> 16; p[2] = n >> 8; p[3] = n;
}

/* AES-256-GCM, fetched once: with OpenSSL 3 every init through gcm_cipher() fetches the
 * algorithm again (tens of microseconds a key) */
static const EVP_CIPHER *
gcm_cipher(void)
{
	static EVP_CIPHER *c = NULL;

	if (c == NULL && (c = EVP_CIPHER_fetch(NULL, "AES-256-GCM", NULL)) == NULL)
		ereport(ERROR, (errcode(ERRCODE_INTERNAL_ERROR), errmsg("plx_crypto: AES-256-GCM unavailable")));
	return c;
}

/* AES-256-GCM decrypt; false when authentication fails */
static bool
gcm_open(const unsigned char *key, const unsigned char *nonce, const unsigned char *aad,
		 int aad_len, const unsigned char *ct, int ct_len, const unsigned char *tag,
		 unsigned char *out, int *out_len)
{
	EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
	int len = 0, fin = 0;
	bool ok = ctx != NULL
		&& EVP_DecryptInit_ex(ctx, gcm_cipher(), NULL, NULL, NULL) == 1
		&& EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, NONCE_LEN, NULL) == 1
		&& EVP_DecryptInit_ex(ctx, NULL, NULL, key, nonce) == 1
		&& EVP_DecryptUpdate(ctx, NULL, &len, aad, aad_len) == 1
		&& EVP_DecryptUpdate(ctx, out, &len, ct, ct_len) == 1
		&& EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_TAG, TAG_LEN, (void *) tag) == 1
		&& EVP_DecryptFinal_ex(ctx, out + len, &fin) == 1;

	if (ctx)
		EVP_CIPHER_CTX_free(ctx);
	*out_len = len + fin;
	return ok;
}

static void
gcm_seal(const unsigned char *key, const unsigned char *nonce, const unsigned char *aad,
		 int aad_len, const unsigned char *pt, int pt_len, unsigned char *out)
{
	EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
	int len = 0, fin = 0;
	bool ok = ctx != NULL
		&& EVP_EncryptInit_ex(ctx, gcm_cipher(), NULL, NULL, NULL) == 1
		&& EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, NONCE_LEN, NULL) == 1
		&& EVP_EncryptInit_ex(ctx, NULL, NULL, key, nonce) == 1
		&& EVP_EncryptUpdate(ctx, NULL, &len, aad, aad_len) == 1
		&& EVP_EncryptUpdate(ctx, out, &len, pt, pt_len) == 1
		&& EVP_EncryptFinal_ex(ctx, out + len, &fin) == 1
		&& EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_GET_TAG, TAG_LEN, out + pt_len) == 1;

	if (ctx)
		EVP_CIPHER_CTX_free(ctx);
	if (!ok || len + fin != pt_len)
		ereport(ERROR, (errcode(ERRCODE_INTERNAL_ERROR), errmsg("plx_crypto: encryption failed")));
}

/* one key-table row (scope, period, state, dok_id, db_wrapped) -> the cache */
static Dek *
remember(const unsigned char *id, const char *scope, const char *period, const char *state,
		 bytea *dok_id, bytea *wrapped)
{
	Dok *dok = NULL;
	unsigned char aad[DOK_LABEL_LEN + ID_LEN + 8 + 2 * MAX_TEXT];
	unsigned char *p = aad, *w;
	size_t ls = strlen(scope), lp = strlen(period);
	int i, outl;
	Dek *d;
	unsigned char key[KEY_LEN];

	if (ls > MAX_TEXT || lp > MAX_TEXT)
		ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("plx_crypto: key scope too long")));
	if (dok_id == NULL || wrapped == NULL || VARSIZE_ANY_EXHDR(dok_id) != ID_LEN
		|| VARSIZE_ANY_EXHDR(wrapped) != WRAPPED_LEN)
		ereport(ERROR, (errcode(ERRCODE_UNDEFINED_OBJECT),
						errmsg("plx_crypto: data key is not open-able in the database (no db_wrapped)")));
	for (i = 0; i < ndoks; i++)
		if (memcmp(doks[i].id, VARDATA_ANY(dok_id), ID_LEN) == 0)
			dok = &doks[i];
	if (dok == NULL)
		ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
						errmsg("plx_crypto: this session holds no key for that data key's wrapping")));
	memcpy(p, DOK_LABEL, DOK_LABEL_LEN); p += DOK_LABEL_LEN;
	memcpy(p, id, ID_LEN); p += ID_LEN;
	put_len(p, ls); p += 4; memcpy(p, scope, ls); p += ls;
	put_len(p, lp); p += 4; memcpy(p, period, lp); p += lp;
	w = (unsigned char *) VARDATA_ANY(wrapped);
	if (!gcm_open(dok->key, w, aad, (int) (p - aad), w + NONCE_LEN, KEY_LEN, w + NONCE_LEN + KEY_LEN,
				  key, &outl) || outl != KEY_LEN)
	{
		explicit_bzero(key, KEY_LEN);
		ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
						errmsg("plx_crypto: data key does not open (tampered, or moved)")));
	}
	d = keep_dek(id, key, scope, strcmp(state, "destroyed") == 0);
	explicit_bzero(key, KEY_LEN);
	return d;
}

/* a data key in this backend's cache, with its cipher context ready */
static Dek *
keep_dek(const unsigned char *id, const unsigned char *key, const char *scope, bool destroyed)
{
	bool found;
	Dek *d;

	need_tables();
	last_dek = NULL;
	d = hash_search(deks, id, HASH_ENTER, &found);
	if (found && d->dec)
		EVP_CIPHER_CTX_free(d->dec);
	memcpy(d->key, key, KEY_LEN);
	d->dec = EVP_CIPHER_CTX_new();
	if (d->dec == NULL
		|| EVP_DecryptInit_ex(d->dec, gcm_cipher(), NULL, NULL, NULL) != 1
		|| EVP_CIPHER_CTX_ctrl(d->dec, EVP_CTRL_GCM_SET_IVLEN, NONCE_LEN, NULL) != 1
		|| EVP_DecryptInit_ex(d->dec, NULL, NULL, d->key, NULL) != 1)
		ereport(ERROR, (errcode(ERRCODE_INTERNAL_ERROR), errmsg("plx_crypto: cipher setup failed")));
	strlcpy(d->scope, scope, sizeof(d->scope));
	d->destroyed = destroyed;
	return d;
}

static char *
col_text(HeapTuple t, TupleDesc td, int n)
{
	char *v = SPI_getvalue(t, td, n);

	return v ? v : "";
}

static bytea *
col_bytea(HeapTuple t, TupleDesc td, int n)
{
	bool isnull;
	Datum v = SPI_getbinval(t, td, n, &isnull);

	return isnull ? NULL : DatumGetByteaPCopy(v);
}

static void
load_all(void)
{
	uint64 i;

	if (SPI_connect() != SPI_OK_CONNECT)
		elog(ERROR, "plx_crypto: SPI_connect failed");
	if (SPI_execute("SELECT dek_id, scope, period, state, dok_id, db_wrapped FROM crypto.comms_deks()",
					true, 0) != SPI_OK_SELECT)
		elog(ERROR, "plx_crypto: crypto.comms_deks() failed");
	for (i = 0; i < SPI_processed; i++)
	{
		HeapTuple t = SPI_tuptable->vals[i];
		TupleDesc td = SPI_tuptable->tupdesc;
		bytea *id = col_bytea(t, td, 1);

		if (id == NULL || VARSIZE_ANY_EXHDR(id) != ID_LEN)
			continue;
		remember((unsigned char *) VARDATA_ANY(id), col_text(t, td, 2), col_text(t, td, 3),
				 col_text(t, td, 4), col_bytea(t, td, 5), col_bytea(t, td, 6));
	}
	SPI_finish();
	bulk_loaded = true;
}

static AttrNumber
attnum_of(TupleDesc td, const char *name)
{
	int i;

	for (i = 0; i < td->natts; i++)
		if (!TupleDescAttr(td, i)->attisdropped && strcmp(NameStr(TupleDescAttr(td, i)->attname), name) == 0)
			return i + 1;
	ereport(ERROR, (errcode(ERRCODE_UNDEFINED_COLUMN),
					errmsg("plx_crypto: crypto.data_keys has no column %s", name)));
	return InvalidAttrNumber;
}

/* crypto.data_keys and its primary key, found once per backend (a parallel worker too) */
static Oid dk_rel = InvalidOid, dk_idx = InvalidOid;

/* One data key's row read straight through the key table's primary key: no SPI, no plan, so
 * a parallel worker's first value of each key costs microseconds (through SPI it cost 0.1 ms,
 * and 0.7 ms for the first; 30 ms when a worker met 33 keys and loaded every one). The key
 * table is read as the extension's own (as crypto.comms_dek, security definer, does): what it
 * holds is wrapped under the database-open key, which this session must hold to use it. */
static Dek *
fetch_dek(const unsigned char *id)
{
	Relation rel;
	SysScanDesc scan;
	ScanKeyData key;
	HeapTuple tup;
	TupleDesc td;
	bytea *b = palloc(VARHDRSZ + ID_LEN);
	Dek *d = NULL;
	bool isnull;
	Datum v;
	text *scope = NULL, *period = NULL, *state = NULL;
	bytea *dok_id = NULL, *wrapped = NULL;

	if (!OidIsValid(dk_rel) || (rel = try_table_open(dk_rel, AccessShareLock)) == NULL)
	{
		Oid nsp = get_namespace_oid("crypto", true);

		dk_rel = OidIsValid(nsp) ? get_relname_relid("data_keys", nsp) : InvalidOid;
		if (!OidIsValid(dk_rel))
			ereport(ERROR, (errcode(ERRCODE_UNDEFINED_OBJECT),
							errmsg("plx_crypto: crypto.data_keys does not exist")));
		rel = table_open(dk_rel, AccessShareLock);
		dk_idx = RelationGetPrimaryKeyIndex(rel);
		if (!OidIsValid(dk_idx))
			ereport(ERROR, (errcode(ERRCODE_UNDEFINED_OBJECT),
							errmsg("plx_crypto: crypto.data_keys has no primary key")));
	}
	td = RelationGetDescr(rel);
	SET_VARSIZE(b, VARHDRSZ + ID_LEN);
	memcpy(VARDATA(b), id, ID_LEN);
	ScanKeyInit(&key, attnum_of(td, "dek_id"), BTEqualStrategyNumber, F_BYTEAEQ, PointerGetDatum(b));
	scan = systable_beginscan(rel, dk_idx, true, NULL, 1, &key);
	if ((tup = systable_getnext(scan)) != NULL)
	{
		v = heap_getattr(tup, attnum_of(td, "db_wrapped"), td, &isnull);
		if (!isnull)
		{
			wrapped = DatumGetByteaPCopy(v);
			v = heap_getattr(tup, attnum_of(td, "dok_id"), td, &isnull);
			dok_id = isnull ? NULL : DatumGetByteaPCopy(v);
			v = heap_getattr(tup, attnum_of(td, "scope"), td, &isnull);
			scope = isnull ? NULL : DatumGetTextPCopy(v);
			v = heap_getattr(tup, attnum_of(td, "period"), td, &isnull);
			period = isnull ? NULL : DatumGetTextPCopy(v);
			v = heap_getattr(tup, attnum_of(td, "state"), td, &isnull);
			state = isnull ? NULL : DatumGetTextPCopy(v);
		}
	}
	systable_endscan(scan);
	table_close(rel, AccessShareLock);
	if (wrapped == NULL || scope == NULL || period == NULL || state == NULL)
		ereport(ERROR, (errcode(ERRCODE_UNDEFINED_OBJECT),
						errmsg("plx_crypto: the value names a data key the key table does not hold")));
	d = remember(id, text_to_cstring(scope), text_to_cstring(period), text_to_cstring(state),
				 dok_id, wrapped);
	return d;
}

static Dek *
find_dek(const unsigned char *id)
{
	Dek *d;

	/* a session holding a reader's pack opens with that pack only, and only inside that
	 * reader's transaction: never the database-open key, never another reader's statement
	 * (design review 12-01: a pack plus a DOK fell back to the DOK for other scopes) */
	if (nkeys > 0 && !pack_open)
		ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
						errmsg("plx_crypto: this session's key pack is not open to this transaction"),
						errhint("Sealed text is read through the permission door (scoped_read), which names its reader.")));
	if (last_dek && memcmp(last_dek->id, id, ID_LEN) == 0)
		return last_dek;                /* rows of one scope and month come together */
	need_session();
	need_tables();
	d = hash_search(deks, id, HASH_FIND, NULL);
	if (d)
		return (last_dek = d);
	if (nkeys > 0)
	{
		if ((d = pack_dek(id)) != NULL)
			return (last_dek = d);
		ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
						errmsg("plx_crypto: this session holds no key for that value")));
	}
	if (ndoks == 0)
		ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
						errmsg("plx_crypto: this session holds no key for that value")));
	if (++misses > BULK_AFTER && !bulk_loaded)
	{
		load_all();
		d = hash_search(deks, id, HASH_FIND, NULL);
		if (d)
			return d;
	}
	return fetch_dek(id);
}

static Dek *
write_dek(const char *scope, const char *period)
{
	char slot[2 * MAX_TEXT + 2];
	WriteSlot *w;
	bool found;
	Datum args[2];
	Oid types[2] = {TEXTOID, TEXTOID};
	Dek *d;
	bytea *id;
	unsigned char dek_id[ID_LEN];

	need_session();
	need_tables();
	if (strlen(scope) > MAX_TEXT || strlen(period) > MAX_TEXT)
		ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE), errmsg("plx_crypto: scope too long")));
	snprintf(slot, sizeof(slot), "%s|%s", scope, period);
	w = hash_search(writes, slot, HASH_FIND, NULL);
	if (w)
		return find_dek(w->id);
	args[0] = CStringGetTextDatum(scope);
	args[1] = CStringGetTextDatum(period);
	if (SPI_connect() != SPI_OK_CONNECT)
		elog(ERROR, "plx_crypto: SPI_connect failed");
	if (plan_write == NULL)
	{
		SPIPlanPtr p = SPI_prepare("SELECT dek_id FROM crypto.comms_write_dek($1, $2)", 2, types);

		if (p == NULL)
			elog(ERROR, "plx_crypto: crypto.comms_write_dek() cannot be prepared");
		SPI_keepplan(p);
		plan_write = p;
	}
	if (SPI_execute_plan(plan_write, args, NULL, true, 1) != SPI_OK_SELECT)
		elog(ERROR, "plx_crypto: crypto.comms_write_dek() failed");
	if (SPI_processed == 0)
	{
		SPI_finish();
		ereport(ERROR, (errcode(ERRCODE_UNDEFINED_OBJECT),
						errmsg("plx_crypto: no active data key for this scope and period"),
						errhint("The writer creates its keys before the statement (operating.crypto.comms.prepare_writes).")));
	}
	id = col_bytea(SPI_tuptable->vals[0], SPI_tuptable->tupdesc, 1);
	if (id == NULL || VARSIZE_ANY_EXHDR(id) != ID_LEN)
	{
		SPI_finish();
		ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("plx_crypto: bad data key id")));
	}
	memcpy(dek_id, VARDATA_ANY(id), ID_LEN);   /* SPI's memory is gone after SPI_finish */
	SPI_finish();
	d = find_dek(dek_id);
	w = hash_search(writes, slot, HASH_ENTER, &found);
	memcpy(w->id, dek_id, ID_LEN);
	return d;
}

/* AAD of a value: label, header, then table, column, row key and scope, each length-prefixed */
#define AAD_STACK 512
static unsigned char *
value_aad(const unsigned char *hdr, text *tbl, text *col, text *rowkey, const char *scope, int *len,
		  unsigned char *buf)
{
	text *parts[3] = {tbl, col, rowkey};
	size_t ls = strlen(scope), n = ENV_LABEL_LEN + HDR_LEN + 16 + ls;
	unsigned char *aad, *p;
	int i;

	for (i = 0; i < 3; i++)
		n += VARSIZE_ANY_EXHDR(parts[i]);
	aad = (buf != NULL && n <= AAD_STACK) ? buf : palloc(n);
	p = aad;
	memcpy(p, ENV_LABEL, ENV_LABEL_LEN); p += ENV_LABEL_LEN;
	memcpy(p, hdr, HDR_LEN); p += HDR_LEN;
	for (i = 0; i < 3; i++)
	{
		uint32 m = VARSIZE_ANY_EXHDR(parts[i]);

		put_len(p, m); p += 4;
		memcpy(p, VARDATA_ANY(parts[i]), m); p += m;
	}
	put_len(p, ls); p += 4;
	memcpy(p, scope, ls); p += ls;
	*len = (int) (p - aad);
	return aad;
}

/* the plaintext of envelope ``b`` (``len`` bytes) into ``out`` (room for len bytes); its length */
static int
open_envelope_into(const unsigned char *b, int len, text *tbl, text *col, text *rowkey,
				   unsigned char *out)
{
	Dek *d;
	unsigned char *aad, stack[AAD_STACK];
	int aad_len, ct_len, n = 0, fin = 0;
	bool ok;

	if (len < HDR_LEN + TAG_LEN || b[0] != 1)
		ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("plx_crypto: not an envelope-v1 value")));
	if (b[1] != CLASS_COMMS)
		ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("plx_crypto: not a comms value")));
	d = find_dek(b + 2);
	if (d->destroyed)
		ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE), errmsg("plx_crypto: data key destroyed")));
	aad = value_aad(b, tbl, col, rowkey, d->scope, &aad_len, stack);
	ct_len = len - HDR_LEN - TAG_LEN;
	ok = EVP_DecryptInit_ex(d->dec, NULL, NULL, NULL, b + 2 + ID_LEN) == 1
		&& EVP_DecryptUpdate(d->dec, NULL, &n, aad, aad_len) == 1
		&& EVP_DecryptUpdate(d->dec, out, &n, b + HDR_LEN, ct_len) == 1
		&& EVP_CIPHER_CTX_ctrl(d->dec, EVP_CTRL_GCM_SET_TAG, TAG_LEN, (void *) (b + len - TAG_LEN)) == 1
		&& EVP_DecryptFinal_ex(d->dec, out + n, &fin) == 1;
	if (aad != stack)
		pfree(aad);
	if (!ok || n + fin != ct_len)
		ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
						errmsg("plx_crypto: authentication failed (tampered, wrong key or wrong place)")));
	return ct_len;
}

static unsigned char *
open_envelope(const unsigned char *b, int len, text *tbl, text *col, text *rowkey, int *out_len)
{
	unsigned char *out = palloc(len + 1);

	*out_len = open_envelope_into(b, len, tbl, col, rowkey, out);
	return out;
}

static unsigned char *
seal_envelope(const unsigned char *pt, int pt_len, text *tbl, text *col, text *rowkey,
			  const char *scope, const char *period, int *out_len)
{
	Dek *d = write_dek(scope, period);
	unsigned char *out = palloc(HDR_LEN + pt_len + TAG_LEN);
	unsigned char *aad;
	int aad_len;

	if (strcmp(d->scope, scope) != 0)
		ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("plx_crypto: key scope mismatch")));
	out[0] = 1;
	out[1] = CLASS_COMMS;
	memcpy(out + 2, d->id, ID_LEN);
	if (RAND_bytes(out + 2 + ID_LEN, NONCE_LEN) != 1)
		ereport(ERROR, (errcode(ERRCODE_INTERNAL_ERROR), errmsg("plx_crypto: no random nonce")));
	aad = value_aad(out, tbl, col, rowkey, scope, &aad_len, NULL);
	gcm_seal(d->key, out + 2 + ID_LEN, aad, aad_len, pt, pt_len, out + HDR_LEN);
	pfree(aad);
	*out_len = HDR_LEN + pt_len + TAG_LEN;
	return out;
}

static const char B64[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static signed char b64tab[256];
static bool b64ready = false;

static void
b64_init(void)
{
	int i;

	memset(b64tab, -1, sizeof(b64tab));
	for (i = 0; i < 64; i++)
		b64tab[(unsigned char) B64[i]] = (signed char) i;
	b64ready = true;
}

#define b64val(c) (b64tab[(unsigned char) (c)])

/* standard base64 with padding (Python base64.b64encode), strict */
static unsigned char *
b64_decode(const char *s, int n, int *out_len)
{
	unsigned char *out;
	int i, o = 0;

	if (n % 4 != 0)
		ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("plx_crypto: marked text is not base64")));
	if (!b64ready)
		b64_init();
	out = palloc(n / 4 * 3 + 1);
	for (i = 0; i < n; i += 4)
	{
		int a = b64val(s[i]), b = b64val(s[i + 1]);
		int c = s[i + 2] == '=' ? 0 : b64val(s[i + 2]);
		int d = s[i + 3] == '=' ? 0 : b64val(s[i + 3]);
		bool pad2 = s[i + 2] == '=', pad3 = s[i + 3] == '=';

		if (a < 0 || b < 0 || c < 0 || d < 0 || (pad2 && !pad3) || ((pad2 || pad3) && i + 4 != n))
			ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("plx_crypto: marked text is not base64")));
		out[o++] = (a << 2) | (b >> 4);
		if (!pad2)
			out[o++] = ((b & 15) << 4) | (c >> 2);
		if (!pad3)
			out[o++] = ((c & 3) << 6) | d;
	}
	*out_len = o;
	return out;
}

static text *
b64_marked(const unsigned char *b, int n)
{
	int m = MARK_LEN + (n + 2) / 3 * 4, i, o = MARK_LEN;
	text *t = palloc(VARHDRSZ + m);
	char *p = VARDATA(t);

	memcpy(p, MARK, MARK_LEN);
	for (i = 0; i < n; i += 3)
	{
		uint32 v = b[i] << 16 | (i + 1 < n ? b[i + 1] << 8 : 0) | (i + 2 < n ? b[i + 2] : 0);

		p[o++] = B64[(v >> 18) & 63];
		p[o++] = B64[(v >> 12) & 63];
		p[o++] = i + 1 < n ? B64[(v >> 6) & 63] : '=';
		p[o++] = i + 2 < n ? B64[v & 63] : '=';
	}
	SET_VARSIZE(t, VARHDRSZ + m);
	return t;
}

static bool
is_marked(text *v)
{
	return VARSIZE_ANY_EXHDR(v) >= MARK_LEN && memcmp(VARDATA_ANY(v), MARK, MARK_LEN) == 0;
}

static char *
arg_cstring(FunctionCallInfo fcinfo, int n, const char *what)
{
	if (PG_ARGISNULL(n))
		ereport(ERROR, (errcode(ERRCODE_NULL_VALUE_NOT_ALLOWED),
						errmsg("plx_crypto: %s is null for a value being sealed", what)));
	return text_to_cstring(PG_GETARG_TEXT_PP(n));
}

static bool
setting_is_zero(const char *name)
{
	const char *v = GetConfigOption(name, true, false);

	return v == NULL || strcmp(v, "0") == 0;    /* NULL: not defined (auto_explain absent) */
}

static const char *
may_load_refusal(void)
{
	if (RecoveryInProgress())
		return "this server is a hot standby: comms keys are loaded only on the primary";
	if (!key_host)
		return "plx_aead.key_host is off: only the primary, in its own configuration file, allows comms keys";
	if (!setting_is_zero("log_parameter_max_length") ||
		!setting_is_zero("log_parameter_max_length_on_error") ||
		!setting_is_zero("auto_explain.log_parameter_max_length"))
		return "a key sent as a bind parameter could reach the server log: log_parameter_max_length, "
			"log_parameter_max_length_on_error (and auto_explain's) must be 0 for this role";
	return NULL;
}

/* the loaders' own check (the API asked plx_crypto_may_load first and sent nothing on a
 * refusal); the key bytes received are wiped before the error */
static void
refuse_unless_may_load(char *data, int len)
{
	const char *why = may_load_refusal();

	if (why != NULL)
	{
		if (len > 0)
			explicit_bzero(data, len);
		ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
						errmsg("plx_crypto: %s", why)));
	}
}

PG_FUNCTION_INFO_V1(plx_crypto_set_session);
Datum
plx_crypto_set_session(PG_FUNCTION_ARGS)
{
	bytea *pack = PG_GETARG_BYTEA_P_COPY(0);
	int len = VARSIZE(pack) - VARHDRSZ, i;
	char *hex;
	static const char digits[] = "0123456789abcdef";

	refuse_unless_may_load(VARDATA(pack), len);
	/* a writer's session: the database-open key alone (no reader pack beside it) */
	(void) set_config_option("plx_aead.keys", "", PGC_SUSET, PGC_S_SESSION,
							 GUC_ACTION_SET, true, ERROR, false);
	(void) set_config_option("plx_aead.keys_tag", "", PGC_SUSET, PGC_S_SESSION,
							 GUC_ACTION_SET, true, ERROR, false);
	if (len <= 0 || len % (int) sizeof(Dok) != 0)
		ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
						errmsg("plx_crypto: key pack is not a whole number of keys")));
	hex = palloc(2 * len + 1);
	for (i = 0; i < len; i++)
	{
		hex[2 * i] = digits[((unsigned char *) VARDATA(pack))[i] >> 4];
		hex[2 * i + 1] = digits[((unsigned char *) VARDATA(pack))[i] & 15];
	}
	hex[2 * len] = '\0';
	explicit_bzero(VARDATA(pack), len);
	(void) set_config_option("plx_aead.session", hex, PGC_SUSET, PGC_S_SESSION,
							 GUC_ACTION_SET, true, ERROR, false);
	explicit_bzero(hex, 2 * len);
	PG_RETURN_INT32(ndoks);
}

static int
cmp_rec(const void *a, const void *b)
{
	return memcmp(a, b, ID_LEN);
}

/* plx_crypto_set_keys(pack, tag): a reader's key pack (records of key id || key || scope, any
 * order), a bind parameter; replaces the previous pack and drops any database-open key from
 * the session. ``tag``: the reader it is for; the pack opens values only in a transaction that
 * sets plx_aead.reader to it. Returns the number of keys. */
PG_FUNCTION_INFO_V1(plx_crypto_set_keys);
Datum
plx_crypto_set_keys(PG_FUNCTION_ARGS)
{
	bytea *pack = PG_GETARG_BYTEA_P_COPY(0);
	char *tag = text_to_cstring(PG_GETARG_TEXT_PP(1));
	int len = VARSIZE(pack) - VARHDRSZ, i;
	char *hex;
	unsigned char *b = (unsigned char *) VARDATA(pack);
	static const char digits[] = "0123456789abcdef";

	refuse_unless_may_load(VARDATA(pack), len);
	for (i = 0; tag[i] != '\0'; i++)
		if (!((tag[i] >= '0' && tag[i] <= '9') || (tag[i] >= 'a' && tag[i] <= 'f')))
			break;
	if (i < 16 || i > 64 || tag[i] != '\0')
	{
		explicit_bzero(b, len);
		ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
						errmsg("plx_crypto: a key pack's tag is 16 to 64 lower-case hex digits")));
	}
	/* a reader's session never holds the database-open key */
	(void) set_config_option("plx_aead.session", "", PGC_SUSET, PGC_S_SESSION,
							 GUC_ACTION_SET, true, ERROR, false);
	if (len <= 0 || len % PACK_REC != 0)
		ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
						errmsg("plx_crypto: key pack is not a whole number of keys")));
	qsort(b, len / PACK_REC, PACK_REC, cmp_rec);
	hex = palloc(2 * len + 1);
	for (i = 0; i < len; i++)
	{
		hex[2 * i] = digits[b[i] >> 4];
		hex[2 * i + 1] = digits[b[i] & 15];
	}
	hex[2 * len] = '\0';
	explicit_bzero(b, len);
	(void) set_config_option("plx_aead.keys", hex, PGC_SUSET, PGC_S_SESSION,
							 GUC_ACTION_SET, true, ERROR, false);
	explicit_bzero(hex, 2 * len);
	(void) set_config_option("plx_aead.keys_tag", tag, PGC_SUSET, PGC_S_SESSION,
							 GUC_ACTION_SET, true, ERROR, false);
	PG_RETURN_INT32((int32) nkeys);
}

PG_FUNCTION_INFO_V1(plx_crypto_clear);
Datum
plx_crypto_clear(PG_FUNCTION_ARGS)
{
	(void) set_config_option("plx_aead.session", "", PGC_SUSET, PGC_S_SESSION,
							 GUC_ACTION_SET, true, ERROR, false);
	(void) set_config_option("plx_aead.keys", "", PGC_SUSET, PGC_S_SESSION,
							 GUC_ACTION_SET, true, ERROR, false);
	(void) set_config_option("plx_aead.keys_tag", "", PGC_SUSET, PGC_S_SESSION,
							 GUC_ACTION_SET, true, ERROR, false);
	forget_keys();
	PG_RETURN_VOID();
}

/* plx_crypto_may_load(): NULL when this session may load comms keys, else why not. The API asks
 * before it sends any key (operating.crypto.comms), and the loaders check again: a hot standby
 * never (keys only on the primary), a server whose own configuration does not name it the key
 * host never, and never where a key sent as a bind parameter could reach the server log. */
PG_FUNCTION_INFO_V1(plx_crypto_may_load);
Datum
plx_crypto_may_load(PG_FUNCTION_ARGS)
{
	const char *why = may_load_refusal();

	if (why == NULL)
		PG_RETURN_NULL();
	PG_RETURN_TEXT_P(cstring_to_text(why));
}

PG_FUNCTION_INFO_V1(plx_crypto_loaded);
Datum
plx_crypto_loaded(PG_FUNCTION_ARGS)
{
	PG_RETURN_INT32(ndoks + (int) nkeys);
}

/* plx_open(envelope bytea, table, column, row key) -> plaintext bytea */
PG_FUNCTION_INFO_V1(plx_open);
Datum
plx_open(PG_FUNCTION_ARGS)
{
	bytea *b = PG_GETARG_BYTEA_PP(0);
	int n;
	unsigned char *pt = open_envelope((unsigned char *) VARDATA_ANY(b), VARSIZE_ANY_EXHDR(b),
									  PG_GETARG_TEXT_PP(1), PG_GETARG_TEXT_PP(2),
									  PG_GETARG_TEXT_PP(3), &n);
	bytea *out = palloc(VARHDRSZ + n);

	memcpy(VARDATA(out), pt, n);
	SET_VARSIZE(out, VARHDRSZ + n);
	PG_RETURN_BYTEA_P(out);
}

/* plx_open_body(body, ...): an envelope opened; any other body (a zlib stream: its first byte
 * has compression method 8, never 0x01) returned as stored */
PG_FUNCTION_INFO_V1(plx_open_body);
Datum
plx_open_body(PG_FUNCTION_ARGS)
{
	bytea *b = PG_GETARG_BYTEA_PP(0);

	if (VARSIZE_ANY_EXHDR(b) == 0 || ((unsigned char *) VARDATA_ANY(b))[0] != 1)
		PG_RETURN_BYTEA_P(b);
	return plx_open(fcinfo);
}

/* plx_open_text(value, ...): a marked value opened (UTF-8 checked); any other value as stored */
PG_FUNCTION_INFO_V1(plx_open_text);
Datum
plx_open_text(PG_FUNCTION_ARGS)
{
	text *v = PG_GETARG_TEXT_PP(0);
	unsigned char *env, *pt;
	int env_len, n;
	text *out;

	if (!is_marked(v))
		PG_RETURN_TEXT_P(v);
	env = b64_decode(VARDATA_ANY(v) + MARK_LEN, VARSIZE_ANY_EXHDR(v) - MARK_LEN, &env_len);
	out = palloc(VARHDRSZ + env_len);
	pt = (unsigned char *) VARDATA(out);
	n = open_envelope_into(env, env_len, PG_GETARG_TEXT_PP(1), PG_GETARG_TEXT_PP(2),
						   PG_GETARG_TEXT_PP(3), pt);
	pfree(env);
	/* no encoding re-check: the tag proves these are the bytes plx_seal_text or
	 * comms_keys.seal_text sealed, and both seal only text the database or Python held */
	SET_VARSIZE(out, VARHDRSZ + n);
	PG_RETURN_TEXT_P(out);
}

/* plx_seal_text(value, table, column, row key, scope, period) -> marked text; NULL stays NULL */
PG_FUNCTION_INFO_V1(plx_seal_text);
Datum
plx_seal_text(PG_FUNCTION_ARGS)
{
	text *v;
	unsigned char *env;
	int n, i;

	if (PG_ARGISNULL(0))
		PG_RETURN_NULL();
	for (i = 1; i < 4; i++)
		if (PG_ARGISNULL(i))
			ereport(ERROR, (errcode(ERRCODE_NULL_VALUE_NOT_ALLOWED),
							errmsg("plx_crypto: table, column and row key are required")));
	v = PG_GETARG_TEXT_PP(0);
	if (is_marked(v))
		ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE), errmsg("plx_crypto: value is sealed already")));
	env = seal_envelope((unsigned char *) VARDATA_ANY(v), VARSIZE_ANY_EXHDR(v),
						PG_GETARG_TEXT_PP(1), PG_GETARG_TEXT_PP(2), PG_GETARG_TEXT_PP(3),
						arg_cstring(fcinfo, 4, "scope"), arg_cstring(fcinfo, 5, "period"), &n);
	PG_RETURN_TEXT_P(b64_marked(env, n));
}

/* plx_seal(body bytea, ...) -> envelope bytea; NULL stays NULL */
PG_FUNCTION_INFO_V1(plx_seal);
Datum
plx_seal(PG_FUNCTION_ARGS)
{
	bytea *v, *out;
	unsigned char *env;
	int n, i;

	if (PG_ARGISNULL(0))
		PG_RETURN_NULL();
	for (i = 1; i < 4; i++)
		if (PG_ARGISNULL(i))
			ereport(ERROR, (errcode(ERRCODE_NULL_VALUE_NOT_ALLOWED),
							errmsg("plx_crypto: table, column and row key are required")));
	v = PG_GETARG_BYTEA_PP(0);
	if (VARSIZE_ANY_EXHDR(v) > 0 && ((unsigned char *) VARDATA_ANY(v))[0] == 1)
		ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE), errmsg("plx_crypto: value is sealed already")));
	env = seal_envelope((unsigned char *) VARDATA_ANY(v), VARSIZE_ANY_EXHDR(v),
						PG_GETARG_TEXT_PP(1), PG_GETARG_TEXT_PP(2), PG_GETARG_TEXT_PP(3),
						arg_cstring(fcinfo, 4, "scope"), arg_cstring(fcinfo, 5, "period"), &n);
	out = palloc(VARHDRSZ + n);
	memcpy(VARDATA(out), env, n);
	SET_VARSIZE(out, VARHDRSZ + n);
	PG_RETURN_BYTEA_P(out);
}


/* ------------------------------------------------------------------ sealed candidates
 *
 * A text condition on an opened column (the views' plx_open_text(col, table, column, row key))
 * cannot use an index: every scanned value would be opened. With plx_aead.candidate_socket
 * set, the planner hook asks the sealed candidate index (the search process, a local socket,
 * docs/sealed-search-candidates-api.md) for a superset of the handles whose text may match and
 * adds   <the view's handle> = ANY('{candidates}')   beside the condition. The condition itself
 * stays, so only the candidates are opened and rechecked: the result is exactly the
 * statement's. The index says "all" (it cannot narrow) or does not answer: the condition runs
 * as written (a WARNING names the fallback). Asked while planning: a plan kept and run again
 * later (a prepared statement's) keeps those candidates. Rewritten:
 * col ~~ / ~~* const (LIKE / ILIKE) with a literal run of 3+ characters, col = const,
 * col ~~* ANY(const array) and an OR of these over one view. Anything else is left as written
 * (exact, unnarrowed). docs/sealed-candidates-api.md is the socket's contract.
 */

typedef struct
{
	Index		varno;
	AttrNumber	handle;
	char	   *table;
	List	   *cols, *ops, *pats;     /* of char * */
	Oid			nsp;
	Var		   *handle_var;
} Cand;

static bool
literal_run3(const char *p)
{
	int run = 0;

	for (; *p; p++)
	{
		if (*p == '%' || *p == '_')
			run = 0;
		else
		{
			if (*p == '\\' && p[1])
				p++;
			if (++run >= 3)
				return true;
		}
	}
	return false;
}

static bool
is_open_fn(Oid fn)
{
	char *name = get_func_name(fn);

	return name && strcmp(name, "plx_open_text") == 0;
}

/* the opened column ``e`` names (a Var of a view whose output is plx_open_text): into c */
static bool
resolve(Query *q, Node *e, Cand *c, char **column)
{
	Var *v;
	RangeTblEntry *rte;
	TargetEntry *tle;
	FuncExpr *f;
	ListCell *lc;
	Const *t, *col;

	while (e && IsA(e, RelabelType))
		e = (Node *) ((RelabelType *) e)->arg;
	if (!e || !IsA(e, Var))
		return false;
	v = (Var *) e;
	if (v->varlevelsup != 0 || v->varattno <= 0 || v->varno > list_length(q->rtable))
		return false;
	rte = rt_fetch(v->varno, q->rtable);
	if (rte->rtekind != RTE_SUBQUERY || rte->subquery == NULL)
		return false;
	tle = get_tle_by_resno(rte->subquery->targetList, v->varattno);
	if (tle == NULL || !IsA(tle->expr, FuncExpr))
		return false;
	f = (FuncExpr *) tle->expr;
	if (!is_open_fn(f->funcid) || list_length(f->args) != 4)
		return false;
	t = (Const *) lsecond(f->args);     /* plx_open_text(value, table, column, row key) */
	col = (Const *) lthird(f->args);
	if (!IsA(t, Const) || !IsA(col, Const) || t->constisnull || col->constisnull)
		return false;
	if (c->table != NULL && (c->varno != v->varno || strcmp(c->table, TextDatumGetCString(t->constvalue)) != 0))
		return false;                   /* an OR over two views: not narrowed */
	if (c->table == NULL)
	{
		AttrNumber h = 0;

		foreach(lc, rte->subquery->targetList)
		{
			TargetEntry *x = lfirst(lc);

			if (!x->resjunk && equal(x->expr, lfourth(f->args)))
				h = x->resno;
		}
		if (h == 0)
			foreach(lc, rte->subquery->targetList)
			{
				TargetEntry *x = lfirst(lc);

				if (!x->resjunk && x->resname && strcmp(x->resname, "handle") == 0)
					h = x->resno;
			}
		if (h == 0 || exprType((Node *) get_tle_by_resno(rte->subquery->targetList, h)->expr) != TEXTOID)
			return false;
		c->varno = v->varno;
		c->handle = h;
		c->table = TextDatumGetCString(t->constvalue);
		c->nsp = get_func_namespace(f->funcid);
		c->handle_var = makeVar(v->varno, h, TEXTOID, -1, DEFAULT_COLLATION_OID, 0);
	}
	*column = TextDatumGetCString(col->constvalue);
	return true;
}

static bool
add_term(Cand *c, const char *column, const char *op, const char *pat)
{
	if (strcmp(op, "eq") != 0 && !literal_run3(pat))
		return false;
	c->cols = lappend(c->cols, pstrdup(column));
	c->ops = lappend(c->ops, pstrdup(op));
	c->pats = lappend(c->pats, pstrdup(pat));
	return true;
}

static const char *
op_kind(Oid opno)
{
	char *n = get_opname(opno);

	if (n == NULL)
		return NULL;
	if (strcmp(n, "~~*") == 0)
		return "ilike";
	if (strcmp(n, "~~") == 0)
		return "like";
	if (strcmp(n, "=") == 0)
		return "eq";
	return NULL;
}

/* the terms of one conjunct; false: it is not narrowed (left exactly as written) */
static bool
collect(Query *q, Node *n, Cand *c)
{
	char *column;
	const char *op;

	if (IsA(n, BoolExpr) && ((BoolExpr *) n)->boolop == OR_EXPR)
	{
		ListCell *lc;

		foreach(lc, ((BoolExpr *) n)->args)
			if (!collect(q, lfirst(lc), c))
				return false;
		return true;
	}
	if (IsA(n, OpExpr) && list_length(((OpExpr *) n)->args) == 2)
	{
		OpExpr *o = (OpExpr *) n;
		Const *k = (Const *) lsecond(o->args);

		if ((op = op_kind(o->opno)) == NULL || !IsA(k, Const) || k->constisnull
			|| k->consttype != TEXTOID || !resolve(q, linitial(o->args), c, &column))
			return false;
		return add_term(c, column, op, TextDatumGetCString(k->constvalue));
	}
	if (IsA(n, ScalarArrayOpExpr) && ((ScalarArrayOpExpr *) n)->useOr)
	{
		ScalarArrayOpExpr *o = (ScalarArrayOpExpr *) n;
		Node *k = (Node *) lsecond(o->args);
		Datum *items;
		bool *nulls;
		int nitems, i;
		ListCell *e;

		if ((op = op_kind(o->opno)) == NULL || !resolve(q, linitial(o->args), c, &column))
			return false;
		if (IsA(k, ArrayExpr))          /* ARRAY['a', 'b'] as written (folded later) */
		{
			foreach(e, ((ArrayExpr *) k)->elements)
			{
				Const *x = (Const *) lfirst(e);

				if (!IsA(x, Const) || x->constisnull || x->consttype != TEXTOID
					|| !add_term(c, column, op, TextDatumGetCString(x->constvalue)))
					return false;
			}
			return ((ArrayExpr *) k)->elements != NIL;
		}
		if (!IsA(k, Const) || ((Const *) k)->constisnull || ((Const *) k)->consttype != TEXTARRAYOID)
			return false;
		deconstruct_array_builtin(DatumGetArrayTypeP(((Const *) k)->constvalue), TEXTOID, &items,
								  &nulls, &nitems);
		for (i = 0; i < nitems; i++)
			if (nulls[i] || !add_term(c, column, op, TextDatumGetCString(items[i])))
				return false;
		return nitems > 0;
	}
	return false;
}

static void
json_str(StringInfo b, const char *s)
{
	appendStringInfoChar(b, '"');
	for (; *s; s++)
	{
		if (*s == '"' || *s == '\\')
			appendStringInfoChar(b, '\\');
		if ((unsigned char) *s < 0x20)
			appendStringInfo(b, "\\u%04x", (unsigned char) *s);
		else
			appendStringInfoChar(b, *s);
	}
	appendStringInfoChar(b, '"');
}

/* write all of ``buf``; false on error */
static bool
write_all(int fd, const char *buf, size_t n)
{
	while (n > 0)
	{
		ssize_t w = write(fd, buf, n);

		if (w <= 0)
			return false;
		buf += w;
		n -= w;
	}
	return true;
}

static bool
read_all(int fd, char *buf, size_t n)
{
	while (n > 0)
	{
		ssize_t r = read(fd, buf, n);

		if (r <= 0)
			return false;
		buf += r;
		n -= r;
	}
	return true;
}

/* The id a candidate set names a row by: the first 8 bytes of SHA-256 of its handle (UTF-8),
 * big-endian, as int8. The index answers ids (8 bytes a row; a handle is ~160) and the door
 * view's table carries an expression index on plx_handle_id(handle), so a short set drives the
 * read and a long one is a hashed filter. Two handles sharing an id only add a candidate: the
 * condition itself is always rechecked. Immutable, and it cannot fail on any input (leakproof:
 * it may stand inside the door's barrier). */
static int64
handle_id(const char *p, size_t n)
{
	unsigned char md[EVP_MAX_MD_SIZE];
	unsigned int mdl = 0;
	uint64 v = 0;
	int i;

	if (EVP_Digest(p, n, md, &mdl, EVP_sha256(), NULL) != 1 || mdl < 8)
		ereport(ERROR, (errcode(ERRCODE_INTERNAL_ERROR), errmsg("plx_crypto: sha256 failed")));
	for (i = 0; i < 8; i++)
		v = (v << 8) | md[i];
	return (int64) v;
}

PG_FUNCTION_INFO_V1(plx_handle_id);
Datum
plx_handle_id(PG_FUNCTION_ARGS)
{
	static char last[256];
	static size_t last_len = 0;
	static int64 last_id;
	text *h = PG_GETARG_TEXT_PP(0);
	size_t n = VARSIZE_ANY_EXHDR(h);

	/* one row's conditions ask for its id more than once: the last one is kept */
	if (n == last_len && n > 0 && memcmp(last, VARDATA_ANY(h), n) == 0)
		PG_RETURN_INT64(last_id);
	last_id = handle_id(VARDATA_ANY(h), n);
	last_len = 0;
	if (n <= sizeof(last))
	{
		memcpy(last, VARDATA_ANY(h), n);
		last_len = n;
	}
	PG_RETURN_INT64(last_id);
}

/* one answer of the candidate index (docs/sealed-search-candidates-api.md) */
typedef struct
{
	const char *status;         /* "some", "none", "all"; NULL: no usable answer */
	int64	   *ids;
	int			nids;
	char	   *wm_column;      /* as_of: rows past it are not covered (rechecked) */
	char	   *wm_value;
} Answer;

static int
cmp_int64(const void *a, const void *b)
{
	int64 x = *(const int64 *) a, y = *(const int64 *) b;

	return x < y ? -1 : x > y;
}

/* send one question (4-byte big-endian length + JSON); the open socket, or -1 */
static int
ask_send(const char *table, const char *column, const char *op, const char *pattern)
{
	StringInfoData req, lit;
	struct sockaddr_un addr;
	struct timeval tv = {60, 0};    /* a hung socket only: lookups take milliseconds */
	unsigned char len4[4];
	int fd;

	initStringInfo(&req);
	appendStringInfoString(&req, "{\"op\": \"candidates\", \"want\": \"ids\", \"table\": ");
	json_str(&req, table);
	appendStringInfoString(&req, ", \"column\": ");
	json_str(&req, column);
	appendStringInfoString(&req, ", \"pattern\": ");
	if (strcmp(op, "eq") == 0)
	{
		const char *p;

		initStringInfo(&lit);       /* the whole value, as a LIKE pattern */
		for (p = pattern; *p; p++)
		{
			if (*p == '%' || *p == '_' || *p == '\\')
				appendStringInfoChar(&lit, '\\');
			appendStringInfoChar(&lit, *p);
		}
		json_str(&req, lit.data);
	}
	else
		json_str(&req, pattern);
	appendStringInfo(&req, ", \"escape\": \"\\\\\", \"case\": \"%s\"}",
					 strcmp(op, "ilike") == 0 ? "insensitive" : "sensitive");
	if (strlen(cand_socket) >= sizeof(addr.sun_path))
		return -1;
	memset(&addr, 0, sizeof(addr));
	addr.sun_family = AF_UNIX;
	strlcpy(addr.sun_path, cand_socket, sizeof(addr.sun_path));
	fd = socket(AF_UNIX, SOCK_STREAM, 0);
	len4[0] = req.len >> 24; len4[1] = req.len >> 16; len4[2] = req.len >> 8; len4[3] = req.len;
	if (fd < 0 || connect(fd, (struct sockaddr *) &addr, sizeof(addr)) != 0
		|| setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv)) != 0
		|| !write_all(fd, (char *) len4, 4) || !write_all(fd, req.data, req.len))
	{
		if (fd >= 0)
			close(fd);
		return -1;
	}
	return fd;
}

static char *
jstr(JsonbValue *v)
{
	return v->type == jbvString ? pnstrdup(v->val.string.val, v->val.string.len) : NULL;
}

/* read the answer on ``fd`` (closed here) into ``a``; a->status NULL when unusable */
static void
ask_recv(int fd, Answer *a)
{
	unsigned char len4[4];
	uint32 n;
	char *body;
	Jsonb *jb;
	JsonbValue v, w;
	const char *st;

	memset(a, 0, sizeof(*a));
	if (fd < 0)
		return;
	if (!read_all(fd, (char *) len4, 4))
	{
		close(fd);
		return;
	}
	n = ((uint32) len4[0] << 24) | ((uint32) len4[1] << 16) | ((uint32) len4[2] << 8) | len4[3];
	if (n > 512 * 1024 * 1024)
	{
		close(fd);
		return;
	}
	body = palloc(n + 1);
	if (!read_all(fd, body, n))
	{
		close(fd);
		return;
	}
	close(fd);
	body[n] = '\0';
	jb = DatumGetJsonbP(DirectFunctionCall1(jsonb_in, CStringGetDatum(body)));
	if (!getKeyJsonValueFromContainer(&jb->root, "ok", 2, &v) || v.type != jbvBool || !v.val.boolean
		|| !getKeyJsonValueFromContainer(&jb->root, "status", 6, &v) || v.type != jbvString)
		return;
	st = jstr(&v);
	if (strcmp(st, "all") == 0)
	{
		a->status = "all";
		return;
	}
	if (strcmp(st, "some") != 0 && strcmp(st, "none") != 0)
		return;
	/* rows past the watermark are not covered: without one named, nothing is narrowed */
	if (!getKeyJsonValueFromContainer(&jb->root, "as_of", 5, &v) || v.type != jbvBinary
		|| !getKeyJsonValueFromContainer(v.val.binary.data, "column", 6, &w)
		|| (a->wm_column = jstr(&w)) == NULL
		|| !getKeyJsonValueFromContainer(v.val.binary.data, "value", 5, &w)
		|| (a->wm_value = jstr(&w)) == NULL)
		return;
	if (strcmp(st, "some") == 0)
	{
		if (getKeyJsonValueFromContainer(&jb->root, "ids", 3, &v) && v.type == jbvString)
		{                               /* base64 of big-endian 8-byte ids */
			const char *s = v.val.string.val;
			int len = v.val.string.len, i, k;
			unsigned char *raw;
			int o = 0;

			if (len % 4 != 0)
				return;
			if (!b64ready)
				b64_init();
			raw = palloc(len / 4 * 3 + 1);
			for (i = 0; i < len; i += 4)
			{
				int q0 = b64val(s[i]), q1 = b64val(s[i + 1]);
				int q2 = s[i + 2] == '=' ? 0 : b64val(s[i + 2]);
				int q3 = s[i + 3] == '=' ? 0 : b64val(s[i + 3]);

				if (q0 < 0 || q1 < 0 || q2 < 0 || q3 < 0)
					return;
				raw[o++] = (q0 << 2) | (q1 >> 4);
				if (s[i + 2] != '=')
					raw[o++] = ((q1 & 15) << 4) | (q2 >> 2);
				if (s[i + 3] != '=')
					raw[o++] = ((q2 & 3) << 6) | q3;
			}
			if (o % 8 != 0)
				return;
			a->nids = o / 8;
			a->ids = palloc(sizeof(int64) * Max(a->nids, 1));
			for (i = 0; i < a->nids; i++)
			{
				uint64 x = 0;

				for (k = 0; k < 8; k++)
					x = (x << 8) | raw[i * 8 + k];
				a->ids[i] = (int64) x;
			}
		}
		else if (getKeyJsonValueFromContainer(&jb->root, "handles", 7, &v) && v.type == jbvBinary)
		{                               /* contract v1: handles; their ids made here */
			JsonbIterator *it = JsonbIteratorInit(v.val.binary.data);
			JsonbIteratorToken tok;
			JsonbValue e;
			int cap = 64;

			a->ids = palloc(sizeof(int64) * cap);
			while ((tok = JsonbIteratorNext(&it, &e, true)) != WJB_DONE)
				if (tok == WJB_ELEM)
				{
					if (e.type != jbvString)
						return;
					if (a->nids == cap)
						a->ids = repalloc(a->ids, sizeof(int64) * (cap *= 2));
					a->ids[a->nids++] = handle_id(e.val.string.val, e.val.string.len);
				}
		}
		else
			return;
	}
	a->status = st;
}

/* Answers of this planning (one statement): a pattern named twice is asked once. */
#define ANSWER_KEY 1024
typedef struct
{
	char		key[ANSWER_KEY];
	Answer		a;
	bool		warned;
} Kept;

static HTAB *answers = NULL;

/* the kept answer of one term (NULL: a pattern too long to key: it is not asked) */
static Kept *
kept_for(Cand *c, ListCell *col, ListCell *op, ListCell *pat, bool *found)
{
	char key[ANSWER_KEY];

	*found = false;
	if (snprintf(key, sizeof(key), "%s\x1f%s\x1f%s\x1f%s", c->table, (char *) lfirst(col),
				 (char *) lfirst(op), (char *) lfirst(pat)) >= (int) sizeof(key))
		return NULL;
	return hash_search(answers, key, HASH_ENTER, found);
}

#define ASK_AT_ONCE 64                  /* connections open at once (a batch, then the next) */

/* every term of every candidate in ``cands`` asked side by side (one connection each, a batch
 * sent before any of it is read: the index answers them together); the answers are kept */
static void
ask_many(List *cands)
{
	List *open = NIL, *slots = NIL;
	ListCell *lc, *a, *b, *d, *f, *k;

	foreach(lc, cands)
	{
		Cand *c = lfirst(lc);

		forthree(a, c->cols, b, c->ops, d, c->pats)
		{
			bool found;
			Kept *kp = kept_for(c, a, b, d, &found);

			if (kp == NULL || found)
				continue;
			memset(&kp->a, 0, sizeof(Answer));
			kp->warned = false;
			open = lappend_int(open, ask_send(c->table, lfirst(a), lfirst(b), lfirst(d)));
			slots = lappend(slots, kp);
			if (list_length(open) == ASK_AT_ONCE)
			{
				forboth(f, open, k, slots)
					ask_recv(lfirst_int(f), &((Kept *) lfirst(k))->a);
				open = slots = NIL;
			}
		}
	}
	forboth(f, open, k, slots)
		ask_recv(lfirst_int(f), &((Kept *) lfirst(k))->a);
}

/* A candidate set: rows (by id) of one view that may satisfy a condition, and the watermarks
 * past which the index covers nothing (those rows are always rechecked). */
typedef struct
{
	Cand	   *base;           /* the view (varno, handle) and table */
	int64	   *ids;            /* sorted, each once */
	int			n;
	List	   *wm;             /* "column\x1fvalue" */
} Set;

static Set *
set_union(Set *x, Set *y)
{
	Set *u;
	int i = 0, j = 0;
	ListCell *lc;

	if (x == NULL || y == NULL || x->base->varno != y->base->varno
		|| strcmp(x->base->table, y->base->table) != 0)
		return NULL;
	u = palloc0(sizeof(Set));
	u->base = x->base;
	u->ids = palloc(sizeof(int64) * Max(x->n + y->n, 1));
	while (i < x->n || j < y->n)
	{
		int64 v = (j >= y->n || (i < x->n && x->ids[i] < y->ids[j])) ? x->ids[i++] : y->ids[j++];

		if (u->n == 0 || u->ids[u->n - 1] != v)
			u->ids[u->n++] = v;
	}
	u->wm = list_copy(x->wm);
	foreach(lc, y->wm)
	{
		ListCell *m;
		bool dup = false;

		foreach(m, u->wm)
			dup = dup || strcmp(lfirst(m), lfirst(lc)) == 0;
		if (!dup)
			u->wm = lappend(u->wm, lfirst(lc));
	}
	return u;
}

/* the set of one leaf's terms (their union); NULL: the index cannot narrow it (says all) or
 * gave no usable answer (a WARNING names the fallback, once a term) */
static Set *
leaf_set(Cand *c)
{
	ListCell *a, *b, *d;
	Set *s = NULL;

	forthree(a, c->cols, b, c->ops, d, c->pats)
	{
		bool found;
		Kept *kp = kept_for(c, a, b, d, &found);
		Set *t;
		int i;

		if (kp == NULL)
		{
			ereport(WARNING, (errmsg("sealed_search_fallback: a pattern on %s.%s too long to ask "
									 "the candidate index; the condition reads every row",
									 c->table, (char *) lfirst(a))));
			return NULL;
		}
		if (!found)
			ask_many(list_make1(c));
		if (kp->a.status == NULL)
		{
			if (!kp->warned)
				ereport(WARNING, (errmsg("sealed_search_fallback: no usable candidate answer for "
										 "%s.%s; the condition reads every row", c->table,
										 (char *) lfirst(a))));
			kp->warned = true;
			return NULL;
		}
		if (strcmp(kp->a.status, "all") == 0)
			return NULL;
		t = palloc0(sizeof(Set));
		t->base = c;
		t->ids = palloc(sizeof(int64) * Max(kp->a.nids, 1));
		memcpy(t->ids, kp->a.ids, sizeof(int64) * kp->a.nids);
		qsort(t->ids, kp->a.nids, sizeof(int64), cmp_int64);
		for (i = 0; i < kp->a.nids; i++)
			if (t->n == 0 || t->ids[t->n - 1] != t->ids[i])
				t->ids[t->n++] = t->ids[i];
		t->wm = list_make1(psprintf("%s\x1f%s", kp->a.wm_column, kp->a.wm_value));
		s = s == NULL ? t : set_union(s, t);
	}
	return s;
}

/* a leaf (one condition on an opened column) as a candidate, or false */
static bool
leaf_cand(Query *q, Node *n, Cand *c)
{
	memset(c, 0, sizeof(*c));
	if (!IsA(n, OpExpr) && !IsA(n, ScalarArrayOpExpr))
		return false;
	return collect(q, n, c) && c->cols != NIL;
}

/* the leaves under AND / OR (never under NOT) */
static void
leaves(Query *q, Node *n, List **out)
{
	Cand *c;

	if (n == NULL)
		return;
	if (IsA(n, BoolExpr) && ((BoolExpr *) n)->boolop != NOT_EXPR)
	{
		ListCell *lc;

		foreach(lc, ((BoolExpr *) n)->args)
			leaves(q, lfirst(lc), out);
		return;
	}
	c = palloc(sizeof(Cand));
	if (leaf_cand(q, n, c))
		*out = lappend(*out, c);
}

/* A set every row satisfying ``n`` is in (NULL: none known). OR: the union of its arms (each
 * must have one); AND: the smallest of its arms' sets; a leaf: its candidates. */
static Set *
cover(Query *q, Node *n)
{
	Cand c;

	if (IsA(n, BoolExpr) && ((BoolExpr *) n)->boolop == OR_EXPR)
	{
		Set *u = NULL;
		ListCell *lc;

		foreach(lc, ((BoolExpr *) n)->args)
		{
			Set *x = cover(q, lfirst(lc));

			if (x == NULL)
				return NULL;
			u = u == NULL ? x : set_union(u, x);
			if (u == NULL)
				return NULL;
		}
		return u;
	}
	if (IsA(n, BoolExpr) && ((BoolExpr *) n)->boolop == AND_EXPR)
	{
		Set *best = NULL;
		ListCell *lc;

		foreach(lc, ((BoolExpr *) n)->args)
		{
			Set *x = cover(q, lfirst(lc));

			if (x != NULL && (best == NULL || x->n < best->n))
				best = x;
		}
		return best;
	}
	if (!leaf_cand(q, n, &c))
		return NULL;
	return leaf_set(memcpy(palloc(sizeof(Cand)), &c, sizeof(Cand)));
}

/* (plx_handle_id(handle) = ANY('{the set's ids}') OR <watermark column> > <value> ...): rows
 * the index covers only where it says they may match, every row past a watermark. Leakproof
 * parts with constants: it goes into the door view's barrier, where the expression index on
 * plx_handle_id(handle) can drive it, or the planner hashes it as a filter. NULL: a watermark
 * column the view lacks (said: the condition reads every row). */
static Node *
set_clause(Query *q, Set *s)
{
	Cand *c = s->base;
	Datum *items = palloc(sizeof(Datum) * Max(s->n, 1));
	List *ors = NIL;
	ScalarArrayOpExpr *sa;
	FuncExpr *hid;
	Oid fn, argt = TEXTOID;
	RangeTblEntry *rte = rt_fetch(c->varno, q->rtable);
	ListCell *lc, *t;
	int i;

	foreach(lc, s->wm)
	{
		char *col = pstrdup(lfirst(lc)), *val = strchr(col, '\x1f');
		TargetEntry *tle = NULL;
		Oid typ, opno, infn, ioparam, coll;

		*val++ = '\0';
		foreach(t, rte->subquery->targetList)
		{
			TargetEntry *x = lfirst(t);

			if (!x->resjunk && x->resname && strcmp(x->resname, col) == 0)
				tle = x;
		}
		typ = tle ? exprType((Node *) tle->expr) : InvalidOid;
		opno = tle ? OpernameGetOprid(list_make2(makeString("pg_catalog"), makeString(">")), typ, typ)
			: InvalidOid;
		if (!OidIsValid(opno))
		{
			ereport(WARNING, (errmsg("sealed_search_fallback: %s has no watermark column %s; "
									 "the condition reads every row", c->table, col)));
			return NULL;
		}
		coll = exprCollation((Node *) tle->expr);
		getTypeInputInfo(typ, &infn, &ioparam);
		ors = lappend(ors, make_opclause(opno, BOOLOID, false,
										 (Expr *) makeVar(c->varno, tle->resno, typ,
														  exprTypmod((Node *) tle->expr), coll, 0),
										 (Expr *) makeConst(typ, -1, coll, get_typlen(typ),
															OidInputFunctionCall(infn, val, ioparam, -1),
															false, get_typbyval(typ)),
										 InvalidOid, coll));
		set_opfuncid((OpExpr *) llast(ors));
	}
	for (i = 0; i < s->n; i++)
		items[i] = Int64GetDatum(s->ids[i]);
	fn = LookupFuncName(list_make2(makeString(get_namespace_name(c->nsp)),
								   makeString("plx_handle_id")), 1, &argt, false);
	hid = makeFuncExpr(fn, INT8OID, list_make1(copyObject(c->handle_var)), InvalidOid,
					   DEFAULT_COLLATION_OID, COERCE_EXPLICIT_CALL);
	sa = makeNode(ScalarArrayOpExpr);
	sa->opno = OpernameGetOprid(list_make2(makeString("pg_catalog"), makeString("=")), INT8OID, INT8OID);
	sa->opfuncid = F_INT8EQ;
	sa->useOr = true;
	sa->inputcollid = InvalidOid;
	sa->args = list_make2(hid, makeConst(INT8ARRAYOID, -1, InvalidOid, -1,
										 PointerGetDatum(construct_array_builtin(items, s->n, INT8OID)),
										 false, false));
	sa->location = -1;
	return (Node *) makeBoolExpr(OR_EXPR, lcons(sa, ors), -1);
}

static void rewrite_query(Query *q);

static bool
sublink_walker(Node *n, void *ctx)
{
	if (n == NULL)
		return false;
	if (IsA(n, SubLink) && IsA(((SubLink *) n)->subselect, Query))
	{
		rewrite_query((Query *) ((SubLink *) n)->subselect);
		return false;
	}
	return expression_tree_walker(n, sublink_walker, ctx);
}

/* does ``n`` read an opened column (or anything this cannot see into: a sub-select)? */
static bool
reads_opened(Node *n, void *ctx)
{
	Query *q = ctx;

	if (n == NULL)
		return false;
	if (IsA(n, SubLink))
		return true;
	if (IsA(n, Var) && ((Var *) n)->varlevelsup == 0 && ((Var *) n)->varattno > 0
		&& ((Var *) n)->varno <= list_length(q->rtable))
	{
		RangeTblEntry *rte = rt_fetch(((Var *) n)->varno, q->rtable);
		TargetEntry *tle;

		if (rte->rtekind != RTE_SUBQUERY || rte->subquery == NULL)
			return false;
		tle = get_tle_by_resno(rte->subquery->targetList, ((Var *) n)->varattno);
		return tle != NULL && IsA(tle->expr, FuncExpr) && is_open_fn(((FuncExpr *) tle->expr)->funcid);
	}
	return expression_tree_walker(n, reads_opened, ctx);
}

/* No set for the whole conjunct (an OR with another kind of condition, say "records && X OR
 * subject ILIKE p"): its relaxation, a condition every row satisfying it satisfies, built
 * from the plain conditions as written and each text condition's set (a text condition
 * without one: true). It reads no opened column, so the planner applies it to the door
 * view's rows before any text is fetched or opened, and only rows passing it reach the
 * conjunct itself (kept as written). NULL: true (nothing to add). *used: a set was used. */
static Node *
relax(Query *q, Node *n, bool *used)
{
	Cand c;
	Set *s;

	if (IsA(n, BoolExpr) && ((BoolExpr *) n)->boolop != NOT_EXPR)
	{
		BoolExpr *b = (BoolExpr *) n;
		List *args = NIL;
		ListCell *lc;

		foreach(lc, b->args)
		{
			Node *x = relax(q, lfirst(lc), used);

			if (x == NULL && b->boolop == OR_EXPR)
				return NULL;        /* one arm may be true: so may the OR */
			if (x != NULL)
				args = lappend(args, x);
		}
		if (args == NIL)
			return NULL;
		return list_length(args) == 1 ? linitial(args) : (Node *) makeBoolExpr(b->boolop, args, -1);
	}
	if (leaf_cand(q, n, &c))
	{
		Node *sl = NULL;

		if ((s = leaf_set(memcpy(palloc(sizeof(Cand)), &c, sizeof(Cand)))) != NULL
			&& (sl = set_clause(q, s)) != NULL)
			*used = true;
		return sl;
	}
	if (reads_opened(n, q) || contain_volatile_functions(n))
		return NULL;
	return copyObject(n);
}

static void
rewrite_query(Query *q)
{
	ListCell *lc;
	List *conj, *out = NIL, *extra = NIL, *all = NIL;

	foreach(lc, q->rtable)
	{
		RangeTblEntry *rte = lfirst(lc);

		if (rte->rtekind == RTE_SUBQUERY && rte->subquery)
			rewrite_query(rte->subquery);
	}
	foreach(lc, q->cteList)
	{
		CommonTableExpr *cte = lfirst(lc);

		if (IsA(cte->ctequery, Query))
			rewrite_query((Query *) cte->ctequery);
	}
	if (q->jointree == NULL || q->jointree->quals == NULL)
		return;
	(void) sublink_walker(q->jointree->quals, NULL);
	conj = make_ands_implicit((Expr *) q->jointree->quals);
	foreach(lc, conj)
		leaves(q, lfirst(lc), &all);
	if (all == NIL)
		return;
	ask_many(all);                  /* every term of the statement level, side by side */
	foreach(lc, conj)
	{
		Set *s = cover(q, lfirst(lc));
		Node *sl;

		bool used = false;

		/* a set for the whole conjunct: a conjunct of its own, which goes into the door view
		 * (an index can drive it) and leaves only its rows to open and recheck; else its
		 * relaxation, when a set takes part in it */
		if (s != NULL && (sl = set_clause(q, s)) != NULL)
			extra = lappend(extra, sl);
		else if ((sl = relax(q, lfirst(lc), &used)) != NULL && used)
			extra = lappend(extra, sl);
		out = lappend(out, lfirst(lc));
	}
	q->jointree->quals = (Node *) make_ands_explicit(list_concat(out, extra));
}

static PlannedStmt *
plx_planner(Query *parse, const char *query_string, int cursorOptions, ParamListInfo boundParams)
{
	if (cand_socket != NULL && cand_socket[0] != '\0' && parse->commandType == CMD_SELECT)
	{
		HASHCTL ctl;

		memset(&ctl, 0, sizeof(ctl));
		ctl.keysize = ANSWER_KEY;
		ctl.entrysize = sizeof(Kept);
		ctl.hcxt = CurrentMemoryContext;
		answers = hash_create("plx_aead answers", 16, &ctl, HASH_ELEM | HASH_STRINGS | HASH_CONTEXT);
		PG_TRY();
		{
			rewrite_query(parse);
		}
		PG_FINALLY();
		{
			hash_destroy(answers);
			answers = NULL;
		}
		PG_END_TRY();
	}
	return prev_planner ? prev_planner(parse, query_string, cursorOptions, boundParams)
		: standard_planner(parse, query_string, cursorOptions, boundParams);
}

/* plx_open_cell(envelope bytea, table, column, src bigint, field int) -> plaintext text: a sealed
 * cell of a table keyed (src, field) (ontology.value_cells' personal values,
 * operating/crypto/cells.py) opened with its row key made here, the same text as
 * operating.crypto.convert.row_key([src, field]) ("<len>:<src><len>:<field>"), so a reader's
 * SQL passes two integers instead of building the key per row. STRICT: a cell with no sealed
 * value is never a call. No encoding re-check, as plx_open_text: the tag proves these are the
 * bytes the writer sealed from text. Self-contained: shares only open_envelope_into. */
PG_FUNCTION_INFO_V1(plx_open_cell);
Datum
plx_open_cell(PG_FUNCTION_ARGS)
{
	bytea *b = PG_GETARG_BYTEA_PP(0);
	int64 src = PG_GETARG_INT64(3);
	int32 field = PG_GETARG_INT32(4);
	char s[24], f[16];
	union { int32 align; char buf[VARHDRSZ + 64]; } key;   /* the row key, on the stack */
	int ls, lf, lk, len = VARSIZE_ANY_EXHDR(b), n;
	text *out;

	ls = snprintf(s, sizeof(s), INT64_FORMAT, src);
	lf = snprintf(f, sizeof(f), "%d", field);
	lk = snprintf(key.buf + VARHDRSZ, sizeof(key.buf) - VARHDRSZ, "%d:%s%d:%s", ls, s, lf, f);
	SET_VARSIZE(key.buf, VARHDRSZ + lk);
	out = palloc(VARHDRSZ + (len > 0 ? len : 1));
	n = open_envelope_into((unsigned char *) VARDATA_ANY(b), len, PG_GETARG_TEXT_PP(1),
						   PG_GETARG_TEXT_PP(2), (text *) key.buf, (unsigned char *) VARDATA(out));
	SET_VARSIZE(out, VARHDRSZ + n);
	PG_RETURN_TEXT_P(out);
}
