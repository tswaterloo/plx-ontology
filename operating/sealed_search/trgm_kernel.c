/* pg_trgm's iterate_word_similarity (contrib/pg_trgm/trgm_op.c, PostgreSQL 17) over trigram-id
 * sequences, for many texts at once. A text is a run of int32 codes: (trigram id << 2) | bounds,
 * bounds bit 1 = first trigram of its word (TRGM_BOUND_LEFT), bit 2 = last (TRGM_BOUND_RIGHT).
 * found[id] != 0 when the trigram is one of the query word's; ulen1 = the word's unique
 * trigrams. lastpos is scratch of n_ids int32 set to -1 (restored before returning).
 * Float arithmetic as Postgres: float4 division (CALCSML). */
#include <stdint.h>

#define LEFT 1
#define RIGHT 2

static float calcsml(int count, int len1, int len2)
{
    return ((float) count) / ((float) (len1 + len2 - count));
}

static float one(const int32_t *seq, int len2, const uint8_t *found, int ulen1, int strict,
                 int32_t *lastpos)
{
    int i, ulen2 = 0, count = 0, upper = -1, lower = strict ? 0 : -1;
    float smlr_cur, smlr_max = 0.0f;

    for (i = 0; i < len2; i++)
    {
        int idx = seq[i] >> 2;
        int bnd = seq[i] & 3;

        if (lower >= 0 || found[idx])
        {
            if (lastpos[idx] < 0)
            {
                ulen2++;
                if (found[idx])
                    count++;
            }
            lastpos[idx] = i;
        }
        if (strict ? (bnd & RIGHT) : found[idx])
        {
            int prev_lower, tmp_ulen2, tmp_lower, tmp_count;

            upper = i;
            if (lower == -1)
            {
                lower = i;
                ulen2 = 1;
            }
            smlr_cur = calcsml(count, ulen1, ulen2);
            tmp_count = count;
            tmp_ulen2 = ulen2;
            prev_lower = lower;
            for (tmp_lower = lower; tmp_lower <= upper; tmp_lower++)
            {
                int tmp_idx;

                if (!strict || ((seq[tmp_lower] & 3) & LEFT))
                {
                    float smlr_tmp = calcsml(tmp_count, ulen1, tmp_ulen2);

                    if (smlr_tmp > smlr_cur)
                    {
                        smlr_cur = smlr_tmp;
                        ulen2 = tmp_ulen2;
                        lower = tmp_lower;
                        count = tmp_count;
                    }
                }
                tmp_idx = seq[tmp_lower] >> 2;
                if (lastpos[tmp_idx] == tmp_lower)
                {
                    tmp_ulen2--;
                    if (found[tmp_idx])
                        tmp_count--;
                }
            }
            if (smlr_cur > smlr_max)
                smlr_max = smlr_cur;
            for (tmp_lower = prev_lower; tmp_lower < lower; tmp_lower++)
            {
                int tmp_idx = seq[tmp_lower] >> 2;

                if (lastpos[tmp_idx] == tmp_lower)
                    lastpos[tmp_idx] = -1;
            }
        }
    }
    for (i = 0; i < len2; i++)          /* restore the scratch for the next text */
        lastpos[seq[i] >> 2] = -1;
    return smlr_max;
}

/* out[k] = word similarity of the query word against text texts[k] (its codes are
 * seq[offs[texts[k]] .. offs[texts[k] + 1])). */
void word_similarity_many(const int32_t *seq, const int64_t *offs, const int64_t *texts,
                          int64_t n, const uint8_t *found, int ulen1, int strict,
                          int32_t *lastpos, float *out)
{
    int64_t k;

    for (k = 0; k < n; k++)
    {
        int64_t t = texts[k];

        out[k] = one(seq + offs[t], (int) (offs[t + 1] - offs[t]), found, ulen1, strict, lastpos);
    }
}
