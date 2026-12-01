/*
 * PROTOTYPE (not installed anywhere): open operating/crypto envelope-v1 values inside Postgres,
 * with data keys the API loads into this backend's private memory for the session.
 *
 *   SELECT plx_crypto_set_keys($1);   -- $1 = packed (16-byte DEK id || 32-byte DEK)*, a bind
 *                                      -- parameter, never statement text
 *   SELECT convert_from(plx_open(body, 'biz.emails', 'body', id::text, scope), 'UTF8') ...
 *   SELECT plx_crypto_clear_keys();   -- on connection return (and DISCARD ALL / disconnect)
 *
 * Keys live only in this backend's TopMemoryContext (never a table, a GUC or a log line) and are
 * zeroed on clear. A session without the value's key, a tampered value, or a value copied to
 * another row/column/table/scope raises an ERROR (never NULL, never the ciphertext).
 * PARALLEL RESTRICTED: parallel workers are other processes and do not hold the keys.
 */
#include "postgres.h"
#include "fmgr.h"
#include "utils/builtins.h"
#include "utils/memutils.h"
#include "varatt.h"
#include <openssl/evp.h>
#include <string.h>
#include <stdlib.h>

PG_MODULE_MAGIC;

#define DEK_ID 16
#define DEK_LEN 32
#define NONCE_LEN 12
#define TAG_LEN 16
#define HDR_LEN (2 + DEK_ID + NONCE_LEN)
#define LABEL "plx-envelope-v1"   /* plus its NUL byte, as in envelope.py */
#define LABEL_LEN 16

typedef struct { unsigned char id[DEK_ID]; unsigned char key[DEK_LEN]; } SessKey;
static SessKey *keys = NULL;
static int nkeys = 0;

static int cmp_id(const void *a, const void *b) { return memcmp(a, b, DEK_ID); }

static void clear_keys(void)
{
    if (keys) {
        explicit_bzero(keys, sizeof(SessKey) * nkeys);
        pfree(keys);
    }
    keys = NULL;
    nkeys = 0;
}

PG_FUNCTION_INFO_V1(plx_crypto_set_keys);
Datum plx_crypto_set_keys(PG_FUNCTION_ARGS)
{
    bytea *packed = PG_GETARG_BYTEA_P_COPY(0);   /* our own copy: zeroed below */
    int len = VARSIZE(packed) - VARHDRSZ;
    int n = len / (int) sizeof(SessKey);
    if (len % (int) sizeof(SessKey) != 0)
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                        errmsg("plx_crypto: key pack is not a whole number of keys")));
    clear_keys();
    if (n > 0) {
        keys = MemoryContextAlloc(TopMemoryContext, sizeof(SessKey) * n);
        memcpy(keys, VARDATA(packed), len);
        qsort(keys, n, sizeof(SessKey), cmp_id);
        nkeys = n;
    }
    explicit_bzero(VARDATA(packed), len);
    pfree(packed);
    PG_RETURN_INT32(n);
}

PG_FUNCTION_INFO_V1(plx_crypto_clear_keys);
Datum plx_crypto_clear_keys(PG_FUNCTION_ARGS)
{
    clear_keys();
    PG_RETURN_VOID();
}

static size_t put_text(unsigned char *out, text *t)
{
    uint32 n = VARSIZE_ANY_EXHDR(t);
    out[0] = n >> 24; out[1] = n >> 16; out[2] = n >> 8; out[3] = n;
    memcpy(out + 4, VARDATA_ANY(t), n);
    return 4 + n;
}

PG_FUNCTION_INFO_V1(plx_open);
Datum plx_open(PG_FUNCTION_ARGS)
{
    bytea *blob = PG_GETARG_BYTEA_PP(0);
    text *parts[4] = {PG_GETARG_TEXT_PP(1), PG_GETARG_TEXT_PP(2), PG_GETARG_TEXT_PP(3),
                      PG_GETARG_TEXT_PP(4)};   /* table, column, row key, scope */
    const unsigned char *b = (const unsigned char *) VARDATA_ANY(blob);
    int len = VARSIZE_ANY_EXHDR(blob);
    SessKey *k;
    unsigned char *aad, *p;
    size_t aad_len = LABEL_LEN + HDR_LEN;
    int ct_len, outl = 0, fin = 0, i;
    bytea *out;
    EVP_CIPHER_CTX *ctx;

    if (len < HDR_LEN + TAG_LEN || b[0] != 1)
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("plx_crypto: not an envelope-v1 value")));
    k = nkeys ? bsearch(b + 2, keys, nkeys, sizeof(SessKey), cmp_id) : NULL;
    if (k == NULL)
        ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
                        errmsg("plx_crypto: this session holds no key for the value")));
    for (i = 0; i < 4; i++)
        aad_len += 4 + VARSIZE_ANY_EXHDR(parts[i]);
    aad = palloc(aad_len);
    memcpy(aad, LABEL, LABEL_LEN);   /* copies the terminating NUL too */
    memcpy(aad + LABEL_LEN, b, HDR_LEN);
    p = aad + LABEL_LEN + HDR_LEN;
    for (i = 0; i < 4; i++)
        p += put_text(p, parts[i]);

    ct_len = len - HDR_LEN - TAG_LEN;
    out = palloc(VARHDRSZ + ct_len + 16);
    ctx = EVP_CIPHER_CTX_new();
    if (!ctx
        || EVP_DecryptInit_ex(ctx, EVP_aes_256_gcm(), NULL, NULL, NULL) != 1
        || EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, NONCE_LEN, NULL) != 1
        || EVP_DecryptInit_ex(ctx, NULL, NULL, k->key, b + 2 + DEK_ID) != 1
        || EVP_DecryptUpdate(ctx, NULL, &outl, aad, (int) aad_len) != 1
        || EVP_DecryptUpdate(ctx, (unsigned char *) VARDATA(out), &outl, b + HDR_LEN, ct_len) != 1
        || EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_TAG, TAG_LEN, (void *) (b + len - TAG_LEN)) != 1
        || EVP_DecryptFinal_ex(ctx, (unsigned char *) VARDATA(out) + outl, &fin) != 1) {
        EVP_CIPHER_CTX_free(ctx);
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("plx_crypto: authentication failed (tampered, wrong key or wrong place)")));
    }
    EVP_CIPHER_CTX_free(ctx);
    pfree(aad);
    SET_VARSIZE(out, VARHDRSZ + outl + fin);
    PG_RETURN_BYTEA_P(out);
}
