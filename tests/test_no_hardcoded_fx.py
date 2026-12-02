"""No exchange rate is a constant in product code (12-02: a fixed 1.38 drove the Insights CAD/USD
badges while the invoices state 1.25). A conversion uses the rate the records state (the Sage
invoice's own, or a rate the person types); without one it says so. Landed-cost's 1.38 is the
Portal's own price uplift (a multiplier, not a currency rate) and is named as such."""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RATE = re.compile(r"(?:\bfx\w*|\brate\w*|usd_?to_?cad|cad_?per_?usd|exchange)\b[^\n]{0,80}?(?<![\d.])1\.[2-4]\d{0,3}(?![\d.])", re.I)
SKIP = re.compile(r"(\.test\.|/tests?/|test_|\.json$|\.md$)")


class NoHardcodedFx(unittest.TestCase):
    def test_no_exchange_rate_constant_in_product_code(self):
        files = subprocess.run(["git", "ls-files", "app/src", "operator_api", "operating"], cwd=ROOT,
                               capture_output=True, text=True, check=True).stdout.split()
        bad = []
        for f in files:
            if not f.endswith((".py", ".ts", ".tsx")) or SKIP.search(f):
                continue
            for n, line in enumerate((ROOT / f).read_text("utf-8", "replace").splitlines(), 1):
                code = line.split("#", 1)[0] if f.endswith(".py") else line
                if RATE.search(code) and "multiplier" not in code.lower() and "uplift" not in code.lower() and "example" not in code.lower():
                    bad.append(f"{f}:{n}: {line.strip()[:120]}")
        self.assertEqual(bad, [], "a hardcoded exchange rate:\n" + "\n".join(bad))


if __name__ == "__main__":
    unittest.main()
