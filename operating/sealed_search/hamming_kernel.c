/* The sign-bit pass of the sealed meaning list (index.nearest_codes) in one read of the codes:
 * per row the Hamming distance of its 1024 sign bits to the query's, ``far`` for a row the
 * reader may not read, and the histogram of distances; then the row numbers at or under a
 * distance. Same values as the numpy path (xor, popcount, sum). */
#include <stdint.h>

#if defined(__ARM_NEON) || defined(__ARM_NEON__)
#include <arm_neon.h>
#endif

static inline int row_distance(const uint64_t *row, const uint64_t *q, int words)
{
    int w = 0, c = 0;
#if defined(__ARM_NEON) || defined(__ARM_NEON__)
    /* 16 bytes at a time: xor, per-byte popcount, byte sums (at most 8 x 8 = 64 a lane
     * between widenings, under 255), one horizontal add per 8 vectors */
    while (w + 2 <= words)
    {
        uint8x16_t acc = vdupq_n_u8(0);
        int k = 0;
        for (; k < 8 && w + 2 <= words; k++, w += 2)
        {
            uint8x16_t a = vreinterpretq_u8_u64(vld1q_u64(row + w));
            uint8x16_t b = vreinterpretq_u8_u64(vld1q_u64(q + w));
            acc = vaddq_u8(acc, vcntq_u8(veorq_u8(a, b)));
        }
        c += vaddlvq_u8(acc);
    }
#endif
    for (; w < words; w++)
        c += __builtin_popcountll(row[w] ^ q[w]);
    return c;
}

void hamming_hist(const uint64_t *codes, int64_t n, int words, const uint64_t *q,
                  const uint8_t *readable, uint16_t far, uint16_t *dist, int64_t *hist)
{
    for (int64_t i = 0; i < n; i++)
    {
        uint16_t d = far;
        if (readable[i])
            d = (uint16_t) row_distance(codes + i * (int64_t) words, q, words);
        dist[i] = d;
        hist[d]++;
    }
}

int64_t select_le(const uint16_t *dist, int64_t n, uint16_t t, int64_t base, int64_t *out)
{
    int64_t k = 0;
    for (int64_t i = 0; i < n; i++)
        if (dist[i] <= t)
            out[k++] = base + i;
    return k;
}

/* Exact re-rank of the opened candidate rows: per row the dot product with the query and the
 * row's norm, read straight from the halfvec (float16) values widened to float32, summed in
 * float32 over 16 lanes (the order differs from numpy's: values agree to float32 rounding). */
void dot_norm_f16(const _Float16 *rows, int64_t n, int dim, const float *q, float *dot,
                  float *norm)
{
    for (int64_t i = 0; i < n; i++)
    {
        const _Float16 *row = rows + i * (int64_t) dim;
        float d[16] = {0}, s[16] = {0};
        int j = 0;
        for (; j + 16 <= dim; j += 16)
            for (int k = 0; k < 16; k++)
            {
                float v = (float) row[j + k];
                d[k] += v * q[j + k];
                s[k] += v * v;
            }
        float dd = 0.0f, ss = 0.0f;
        for (int k = 0; k < 16; k++)
        {
            dd += d[k];
            ss += s[k];
        }
        for (; j < dim; j++)
        {
            float v = (float) row[j];
            dd += v * q[j];
            ss += v * v;
        }
        dot[i] = dd;
        norm[i] = __builtin_sqrtf(ss);
    }
}
