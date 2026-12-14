"""The attachments table (``business_comms.ATTACHMENT``): its guarded view holds the mail's
row rule, not the files'. A reader holds the attachments of the mailboxes it holds (the row's
unit), a row naming Freightcom or whose text is not read yet is withheld from the AI (never
listed on its name alone), the people exclusion and the hidden ids apply, and nothing is
listed outside a search statement's or a full reader's setting. Checked on the view's
definition (no database)."""
from __future__ import annotations

import unittest

from operating.pg import business_comms as bc
from operating.pg import business_views as bv


class AttachmentsView(unittest.TestCase):
    def ddl(self, ai):
        return bc.view_ddl(bv.VIEWS["attachments"], "biz", "biz_sql", ai=ai)

    def test_catalog_describes_the_exact_parent_copy_and_nullable_dates(self):
        from operating import ontology_tools_sql_catalog as cat

        docs = cat._dictionary()
        attachment = docs["attachments"]
        copy = docs["email_copies"]["columns"]
        self.assertIn("email_copies.handle = split_part(attachments.handle, '#attachment=', 1)",
                      attachment["about"])
        self.assertIn("pm.handle = split_part(t.handle, '#attachment=', 1)", self.ddl(True))
        self.assertEqual(bc.ATTACHMENT.when, "seen_at")
        self.assertTrue(bc.ATTACHMENT.select.startswith("NULL::timestamptz,"))
        seen = attachment["columns"]["seen_at"]
        self.assertIn("always NULL", seen)
        for col in ("received_at", "received_date"):
            self.assertIn(col, copy)
            self.assertIn("email_copies." + col, seen)
        self.assertIn("Graph message ID", attachment["columns"]["message_ref"])
        self.assertIn("Internet Message-ID", copy["message_id"])

    def test_catalog_distinguishes_inherited_links_and_filename_matches_from_file_content(self):
        from operating import ontology_tools_sql_catalog as cat
        from operating.pg import business_views_links, sql_narrow

        attachment = cat._dictionary()["attachments"]
        derived, joins = {}, []
        business_views_links.apply_attachments_compose(derived, joins, "fixture")
        cols = attachment["columns"]
        for column in ("records", "customers", "suppliers"):
            self.assertIn("pm." + column, derived[column])
            self.assertIn("inherited from its parent email", cols[column])
        self.assertIn("link alone does not establish", cols["records"])

        self.assertEqual(bc.ATTACHMENT.header, "name")
        search = sql_narrow._mentions_ddl("visible", "fixture")
        self.assertIn("FROM fixture.attachments b WHERE b.words @@ _q", search)
        self.assertIn("b.handle = fd.version_handle", search)
        self.assertIn("filename alone", attachment["about"])
        self.assertIn("indexed text chunk of that file version", attachment["about"])
        self.assertIn("omit content from the original file", attachment["about"])

    def test_the_view_is_registered_with_its_columns_documented(self):
        v = bv.VIEWS["attachments"]
        names = [c.name for c in v.cols]
        for col in ("name", "extension", "content_type", "size", "message_ref", "mailbox",
                    "customers", "suppliers", "records"):
            self.assertIn(col, names)
        self.assertTrue(all(c.doc for c in v.cols))
        # every captured attachment is a row, images and scans too (11-23: 43,003 png and
        # 18,552 jpg rows in a 5% sample of the served view): the doc the AI reads must not
        # tell it a count leaves them out
        self.assertNotIn("leaves out", v.doc)
        self.assertIs(bc.SPECS["attachments"], bc.ATTACHMENT)
        # bodies and bytes are opened by handle, never stored in the table
        self.assertNotIn("body", names)
        self.assertNotIn("text", names)


if __name__ == "__main__":
    unittest.main()


class AttachmentDoorReadsItsMessageByHandle(unittest.TestCase):
    """12-02 live: listing one mail's 2 attachments through ``biz_sql.attachments`` ran 17+
    minutes (IO-bound; > 170 s reproduced), because the rule "an attachment is read only
    where its message is" went through the mail VIEW, which the planner read whole once per
    attachment row. The rule now reads the mail TABLE by the message's handle under exactly
    the mail door's conditions (the one ``_where``): 0.45 s for the same list."""

    def test_the_message_rule_is_the_mail_doors_own_conditions_by_handle(self):
        from operating.pg import business_comms as bc
        from operating.pg import business_views as bv
        for ai in (True, False):
            with self.subTest(ai=ai):
                ddl = bc.view_ddl(bv.VIEWS["attachments"], "biz", "biz_sql", ai=ai)
                mail_where, _join = bc._where(bv.VIEWS["emails"], "biz", "biz_sql", ai=ai,
                                              a="pm")
                self.assertNotIn("FROM biz_sql.emails", ddl)
                self.assertIn("EXISTS (SELECT 1 FROM biz.emails pm WHERE pm.handle = "
                              "split_part(t.handle, '#attachment=', 1) AND "
                              + " AND ".join(mail_where) + ")", ddl)
                # every condition of the mail door, its unit clause first, is in the rule
                mail_door = bc.view_ddl(bv.VIEWS["emails"], "biz", "biz_sql", ai=ai)
                for cond in bc._where(bv.VIEWS["emails"], "biz", "biz_sql", ai=ai)[0]:
                    self.assertIn(cond, mail_door)
                    self.assertIn(cond.replace("t.", "pm."), ddl)
