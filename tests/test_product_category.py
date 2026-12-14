import unittest

from operating.pg.business_views import Cell, Rec, Row, Thing, fill_category


def _rec(binding, category):
    cells = {}
    if category is not None:
        cells["item_category"] = [Cell(category, None, None, "item_category", 0, "[]", "h:" + binding)]
    return Rec("o:" + binding, "Product", binding, "a", {"h:" + binding: "[]"}, set(), cells)


class CategoryPrecedence(unittest.TestCase):
    def read(self, *recs):
        row = Row()
        fill_category(row, Thing(list(recs)))
        return row.values["category"]

    def test_differing_categories_are_disputed_with_both_copies_never_ranked(self):
        # owner 12-08/12-10: no system ranks above another; two copies that differ leave the
        # value unchosen and list both, each with its own record, for the model or person
        row = Row()
        fill_category(row, Thing([_rec("bc.items", "FG"), _rec("portal.sage_ic_item", "PLABEL")]))
        self.assertIsNone(row.values["category"])
        self.assertIn("category", row.contested)
        copies = {(cell.value, oid) for cell, oid in row.joined_text["category"][1]}
        self.assertEqual(copies, {("FG", "o:bc.items"), ("PLABEL", "o:portal.sage_ic_item")})
        self.assertEqual(row.joined_text["category"][0], "FG / PLABEL")
        self.assertEqual({c.value for c, _rec_ in row.disputes["category"][1]}, {"FG", "PLABEL"})

    def test_bc_category_when_sage_states_none(self):
        self.assertEqual(self.read(_rec("bc.items", "FG"), _rec("portal.sage_ic_item", "  ")), "FG")

    def test_blank_sage_and_no_other_copy_is_unstated(self):
        self.assertIsNone(self.read(_rec("portal.sage_ic_item", None), _rec("portal.app_product", None)))


if __name__ == "__main__":
    unittest.main()
