"""Every alert kind in operating/alert_kinds.json fits the served AlertPrecision shape (a stray
key once made /api/alert-kinds answer 500 for everyone)."""
import json
import unittest
from pathlib import Path

from operator_api import models as m

ROOT = Path(__file__).resolve().parents[2]


class AlertKindsShape(unittest.TestCase):
    def test_every_precision_fits_the_served_model(self):
        data = json.loads((ROOT / "operating" / "alert_kinds.json").read_text())
        for t in data["types"]:
            if t.get("precision") is not None:
                with self.subTest(kind=t.get("kind")):
                    m.AlertPrecision(**t["precision"])


if __name__ == "__main__":
    unittest.main()
