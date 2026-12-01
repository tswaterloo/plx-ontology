/* Open many sealed records of one file in one call (operating/crypto/batch.py): per row pread
 * the envelope at its offset, check its 18-byte header prefix (version, class, key id) is the
 * expected one, build the associated data exactly as envelope.associated_data does
 * (label, the 30 header bytes, length-prefixed table, column, row key, scope; the row key is
 * the given prefix + the row number in decimal) and AES-256-GCM decrypt into ``out``.
 * Returns -1 when every row opened, else the index of the first row that did not (the caller
 * then opens the rows in Python to raise the library's own error). No OpenSSL headers are
 * needed: the few EVP calls are declared here (OpenSSL 3 ABI). */
#include <stdint.h>
#include <string.h>
#include <unistd.h>

typedef struct evp_cipher_ctx_st EVP_CIPHER_CTX;
typedef struct evp_cipher_st EVP_CIPHER;
typedef struct engine_st ENGINE;
extern EVP_CIPHER_CTX *EVP_CIPHER_CTX_new(void);
extern void EVP_CIPHER_CTX_free(EVP_CIPHER_CTX *);
extern const EVP_CIPHER *EVP_aes_256_gcm(void);
extern int EVP_DecryptInit_ex(EVP_CIPHER_CTX *, const EVP_CIPHER *, ENGINE *,
                              const unsigned char *, const unsigned char *);
extern int EVP_CIPHER_CTX_ctrl(EVP_CIPHER_CTX *, int, int, void *);
extern int EVP_DecryptUpdate(EVP_CIPHER_CTX *, unsigned char *, int *, const unsigned char *, int);
extern int EVP_DecryptFinal_ex(EVP_CIPHER_CTX *, unsigned char *, int *);

#define CTRL_GCM_SET_IVLEN 0x9
#define CTRL_GCM_SET_TAG 0x11
#define HEADER 30
#define PREFIX 18
#define NONCE 12
#define TAG 16
#define LABEL "plx-envelope-v1\0"
#define LABEL_LEN 16

static int put_be32(unsigned char *p, uint32_t v)
{
    p[0] = v >> 24; p[1] = v >> 16; p[2] = v >> 8; p[3] = v;
    return 4;
}

int64_t open_rows_gcm(const unsigned char *key, int fd, const int64_t *offsets,
                      const int64_t *rows, int64_t n, int64_t stride,
                      const unsigned char *expect, const unsigned char *mid, int64_t mid_len,
                      const unsigned char *prefix, int64_t prefix_len,
                      const unsigned char *tail, int64_t tail_len, unsigned char *out)
{
    int64_t plain = stride - HEADER - TAG;
    unsigned char blob[1 << 16];
    unsigned char aad[1024];
    if (plain < 0 || stride > (int64_t) sizeof(blob)
        || LABEL_LEN + HEADER + mid_len + 4 + prefix_len + 24 + tail_len > (int64_t) sizeof(aad))
        return 0;
    EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
    if (!ctx)
        return 0;
    /* the cipher, nonce length and key once; each row sets only its nonce */
    if (EVP_DecryptInit_ex(ctx, EVP_aes_256_gcm(), 0, 0, 0) != 1
        || EVP_CIPHER_CTX_ctrl(ctx, CTRL_GCM_SET_IVLEN, NONCE, 0) != 1
        || EVP_DecryptInit_ex(ctx, 0, 0, key, 0) != 1)
    {
        EVP_CIPHER_CTX_free(ctx);
        return 0;
    }
    /* the parts of the associated data every row shares, before and after the row key */
    int fixed = 0;
    memcpy(aad, LABEL, LABEL_LEN);
    fixed = LABEL_LEN + HEADER;
    memcpy(aad + fixed, mid, mid_len);
    fixed += mid_len;
    for (int64_t i = 0; i < n; i++)
    {
        if (pread(fd, blob, stride, offsets[i]) != stride
            || memcmp(blob, expect, PREFIX) != 0)
        {
            EVP_CIPHER_CTX_free(ctx);
            return i;
        }
        char digits[24];
        int nd = 0;
        uint64_t r = (uint64_t) rows[i];
        if (rows[i] < 0) { EVP_CIPHER_CTX_free(ctx); return i; }
        do { digits[nd++] = '0' + r % 10; r /= 10; } while (r);
        int len = fixed;
        memcpy(aad + LABEL_LEN, blob, HEADER);
        len += put_be32(aad + len, (uint32_t) (prefix_len + nd));
        memcpy(aad + len, prefix, prefix_len);
        len += prefix_len;
        for (int k = nd - 1; k >= 0; k--)
            aad[len++] = digits[k];
        memcpy(aad + len, tail, tail_len);
        len += tail_len;
        int got = 0, fin = 0;
        unsigned char *dst = out + i * plain;
        if (EVP_DecryptInit_ex(ctx, 0, 0, 0, blob + PREFIX) != 1
            || EVP_DecryptUpdate(ctx, 0, &got, aad, len) != 1
            || EVP_DecryptUpdate(ctx, dst, &got, blob + HEADER, (int) plain) != 1
            || EVP_CIPHER_CTX_ctrl(ctx, CTRL_GCM_SET_TAG, TAG, blob + HEADER + plain) != 1
            || EVP_DecryptFinal_ex(ctx, dst + got, &fin) != 1)
        {
            memset(dst, 0, plain);
            EVP_CIPHER_CTX_free(ctx);
            return i;
        }
    }
    EVP_CIPHER_CTX_free(ctx);
    return -1;
}
