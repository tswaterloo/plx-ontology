"""One meaning of an invoice's stated exchange rate (``operating.fx_rate``): the audit's flags
(``missing_fx_rate``, ``unattributed_fx_rate``), its conversions and its label read the same
column the same way, so no row is converted that a flag calls missing."""
import datetime as dt
import unittest
from decimal import Decimal

from operating import currency_audit as ca
from operating import fx_rate as fx


def line(rate, source="sage", cur="USD", amount="100"):
    return {"invoice_date": dt.date(2026, 11, 3), "revenue": amount, "revenue_currency": cur,
            "exchange_rate": rate, "source_systems": source, "invoice_handle": "h"}


def audit(*rows):
    return ca.compute_currency_audit(rows, year=2026, since="2026-01-01", until="2027-01-01").ytd


class UsableRate(unittest.TestCase):
    def test_a_rate_is_usable_only_when_positive_and_readable(self):
        for raw in ("1.25", 1.25, Decimal("1.25"), " 1.25 "):
            self.assertEqual(fx.usable(raw), Decimal(str(raw).strip()), raw)
        for raw in (None, "", 0, "0", "-1", Decimal("-0.5"), "x", "NaN", "Infinity", True):
            self.assertIsNone(fx.usable(raw), raw)

    def test_every_meaning_of_stated_flags_the_same_in_the_dual_amount_and_the_audit(self):
        cases = [(None, "sage", "2026-11-03"), (Decimal(0), "sage", "2026-11-03"),
                 (Decimal(-2), "sage", "2026-11-03"), (Decimal("1.25"), None, "2026-11-03"),
                 (Decimal("1.25"), "sage", None), (Decimal("1.25"), "sage", "2026-11-03")]
        for rate, source, day in cases:
            read = fx.read(rate, source, day)
            dual = ca.DualAmount.from_input(10, "USD", fx_rate=rate, fx_source=source, fx_date=day)
            self.assertEqual(dual.flags[:len(read.flags)], read.flags, (rate, source, day))
            self.assertEqual(dual.fx_attributed, read.attributed, (rate, source, day))
            self.assertEqual(dual.fx_rate, read.rate, (rate, source, day))


class AuditUsesTheSameMeaning(unittest.TestCase):
    def test_an_attributed_rate_converts_and_is_labelled_by_its_source(self):
        got = audit(line("1.25"))
        self.assertEqual((got.functional_cad, got.missing_rate_count, got.rate_source),
                         (125.0, 0, "sage_invoice_exchange_rate"))

    def test_a_usable_rate_with_no_source_is_unattributed_so_missing_not_converted(self):
        got = audit(line("1.25", source=""))
        self.assertEqual((got.functional_cad, got.missing_rate_count, got.missing_rate_usd,
                          got.rate_source), (0.0, 1, 100.0, "missing"))

    def test_an_absent_or_non_positive_rate_is_missing(self):
        for rate in (None, "0", "-1"):
            got = audit(line(rate))
            self.assertEqual((got.functional_cad, got.missing_rate_count), (0.0, 1), rate)

    def test_the_label_names_the_sources_of_the_rates_used(self):
        self.assertEqual(audit(line("1.25", "sage"), line("1.3", "bc")).rate_source,
                         "erp_invoice_exchange_rate")
        self.assertEqual(audit(line("1.25", "bc")).rate_source, "invoice_exchange_rate")
        self.assertEqual(audit(line(None, "sage", cur="CAD")).rate_source, "not_applicable")

    def test_the_sql_conversion_and_the_missing_count_are_one_statement(self):
        sql = ca._MONTHLY_AUDIT_SQL.format(schema="x_sql", revenue_where="true", **ca._FX_SQL)
        self.assertEqual(sql.count(fx.not_applied_sql()), 2)   # missing count and missing usd
        # (the missing statements contain the applied one: two more, usd_with_rate and converted)
        self.assertEqual(sql.count(fx.applied_sql()), 2 + 2)
        self.assertIn(f"{fx.INVOICE_RATE_SOURCE} AS source_systems", sql)  # the label's source
        self.assertNotIn("exchange_rate > 0", sql.replace(fx.usable_sql(), ""))
        margin = ca._MARGIN_AUDIT_SQL.format(schema="x_sql", margin_where="true", **ca._FX_SQL)
        self.assertIn(fx.applied_sql(), margin)
        self.assertIn(fx.not_applied_sql(), margin)


class BlankSourceIsNoSource(unittest.TestCase):
    def test_a_blank_source_states_none_in_python_and_in_sql(self):
        for blank in ("", " ", "\t\n"):
            self.assertFalse(fx.read(Decimal("1.25"), blank, "2026-11-03").attributed, repr(blank))
            self.assertIn("missing_fx_source", fx.read(Decimal("1.25"), blank, "2026-11-03").flags)
            self.assertEqual(audit(line("1.25", source=blank)).missing_rate_count, 1, repr(blank))
        self.assertTrue(fx.read(Decimal("1.25"), " sage ", " 2026-11-03 ").attributed)
        self.assertIn("btrim(", fx.applied_sql())
        self.assertIn("btrim(", fx.INVOICE_RATE_SOURCE)


class EveryReaderSharesIt(unittest.TestCase):
    def test_the_numbers_check_reads_the_applied_rate_from_the_one_place(self):
        """The check's own SQL converted at ``rate > 0`` alone while the app needs a stated
        source too; it now reads ``fx_rate.applied_sql``, so it judges the figure by the same
        meaning."""
        from operating import numbers_checks as nc
        sql = nc._COMBINED_SQL.format(cur="revenue_currency", amt="revenue", extra="",
                                      pilot_i=nc.PILOT_I, pilot_l=nc.PILOT_L,
                                      applied=nc.APPLIED_RATE)
        self.assertIn(f"WHEN {fx.applied_sql()} THEN i.exchange_rate", sql)
        self.assertNotIn("exchange_rate > 0 THEN", sql)

    def test_the_schedule_backlog_loader_reads_it_too(self):
        import inspect
        from operating import schedule_productivity as sp
        src = inspect.getsource(sp.load_biz_schedule_inputs_from_pg)
        self.assertIn("fx_rate.applied_sql", src)
        self.assertNotIn("usable_sql", src)


class SqlMatchesPython(unittest.TestCase):
    def test_the_sql_fragments_say_what_the_python_says(self):
        try:
            import psycopg
            from operating.tests import pg_testdb
            name, dsn = pg_testdb.create_db()
        except Exception as exc:  # no Postgres here: the module's other tests still run
            self.skipTest(f"no Postgres server: {exc}")
        self.addCleanup(pg_testdb.drop_db, name)
        c = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(c.close)
        c.execute("CREATE TABLE i (exchange_rate numeric, source_systems text)")
        c.execute("CREATE TABLE l (source_systems text)")
        rows = [(None, "sage"), (0, "sage"), (-1, "sage"), (1.25, "sage"), (1.25, None), (1.25, ""),
                (1.25, "  "), (1.25, " sage ")]
        for rate, src in rows:
            c.execute("INSERT INTO i VALUES (%s, %s)", (rate, src))
        c.execute("INSERT INTO l VALUES (NULL)")
        got = c.execute(f"SELECT i.exchange_rate, i.source_systems, {fx.applied_sql()}, "
                        f"{fx.not_applied_sql()} FROM i, l").fetchall()
        for rate, src, applied, missing in got:
            want = fx.read(rate, src, "2026-11-03").attributed   # blanks trimmed on both sides
            self.assertIs(bool(applied), want, (rate, src))
            self.assertIs(missing, not want, (rate, src))


if __name__ == "__main__":
    unittest.main()
