"""Unit tests for Brand Kit, structured repo templates, and template file extraction routes."""
from __future__ import annotations

import base64
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from operating import instruct_files as files
from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.brand_api import (
    MAX_LOGO_BYTES,
    MAX_SVG_DEPTH,
    MAX_SVG_ELEMENTS,
    MAX_SVG_USE_ELEMENTS,
    validate_logo_data_url,
)
from operator_api.errors import RecordNotFound, UserFacing
from operator_api.mock import MockBackend

# Minimal valid 1x1 PNG bytes
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _data_url(mime: str, raw: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


class _BrandTestBackend(MockBackend):
    def __init__(self, state_dir: Path | None = None, *, is_owner: bool = True) -> None:
        super().__init__()
        if state_dir is not None:
            self.state_dir = state_dir  # type: ignore[attr-defined]
        self._owner_flag = is_owner

    def _is_owner(self, reader) -> bool:
        return self._owner_flag


class BrandApiTests(unittest.TestCase):
    def _client(
        self,
        state_dir: Path | None = None,
        *,
        is_owner: bool = True,
        principals: list[str] | None = None,
    ) -> tuple[TestClient, _BrandTestBackend]:
        backend = _BrandTestBackend(state_dir, is_owner=is_owner)
        auth = DevAuth(fixture_identity("plx", principals or ["staff:demo"]), mode="mock")
        app = create_app(backend, auth, secure_cookie=False)
        client = TestClient(app, base_url="http://testserver")
        res = client.post("/api/auth/dev-login", json={})
        self.assertEqual(res.status_code, 200, res.text)
        return client, backend

    def test_repo_templates_requires_auth_and_lists_structured_blueprints(self) -> None:
        backend = _BrandTestBackend()
        auth = DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock")
        app = create_app(backend, auth, secure_cookie=False)
        anon = TestClient(app, base_url="http://testserver")
        self.assertEqual(anon.get("/api/templates/repo").status_code, 401)

        client, _ = self._client(is_owner=False)
        res = client.get("/api/templates/repo")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        ids = {t["template_id"] for t in body["templates"]}
        self.assertIn("formula_cost_sheet", ids)
        self.assertIn("gallon_quote_tiers", ids)
        self.assertIn("po_eta_followup", ids)
        self.assertIn("plx_customer_quote", ids)
        quote = next(t for t in body["templates"] if t["template_id"] == "gallon_quote_tiers")
        self.assertEqual(quote["repo_id"], "repo:gallon_quote_tiers")
        self.assertEqual(quote["output_format"], "xlsx")
        self.assertTrue(len(quote["tabs"]) >= 4)
        self.assertIn("fx_rate", quote["required_fields"])

    def test_extract_file_reads_markdown_docx_and_xlsx_and_blocks_magic_mismatch(self) -> None:
        client, backend = self._client(is_owner=False)

        md_bytes = b"# Weekly Operations Brief\n\n## Summary\nHello team,\n\n## Actions:\n- Review open orders\n"
        res = client.post(
            "/api/templates/extract-file",
            json={
                "name": "weekly_ops_brief.md",
                "data": base64.b64encode(md_bytes).decode("ascii"),
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        got = res.json()
        self.assertEqual(got["suggested_name"], "weekly ops brief")
        self.assertEqual(got["detected_format"], "md")
        self.assertIn("Weekly Operations Brief", got["sections"])
        self.assertIn("Review open orders", got["body"])

        # Real .docx generated via instruct_files.make
        docx_bytes = files.make("docx", "# Supplier Notice\n\nPlease confirm delivery date.")
        res_docx = client.post(
            "/api/templates/extract-file",
            json={
                "name": "supplier_notice.docx",
                "data": base64.b64encode(docx_bytes).decode("ascii"),
            },
        )
        self.assertEqual(res_docx.status_code, 200, res_docx.text)
        got_docx = res_docx.json()
        self.assertEqual(got_docx["detected_format"], "docx")
        self.assertEqual(got_docx["suggested_doc_type"], "supplier_email")
        self.assertIn("Please confirm delivery date.", got_docx["body"])

        # Real .xlsx generated via instruct_files.make
        xlsx_bytes = files.make("xlsx", "| Item | Qty |\n|---|---|\n| Bottle | 100 |\n")
        res_xlsx = client.post(
            "/api/templates/extract-file",
            json={
                "name": "quote_sheet.xlsx",
                "data": base64.b64encode(xlsx_bytes).decode("ascii"),
            },
        )
        self.assertEqual(res_xlsx.status_code, 200, res_xlsx.text)
        self.assertEqual(res_xlsx.json()["detected_format"], "xlsx")
        self.assertIn("Bottle", res_xlsx.json()["body"])

        # P1-1: Magic-byte smuggling rejected (PDF renamed to .txt, plain text renamed to .docx)
        pdf_as_txt = client.post(
            "/api/templates/extract-file",
            json={
                "name": "spoofed.txt",
                "data": base64.b64encode(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n").decode("ascii"),
            },
        )
        self.assertEqual(pdf_as_txt.status_code, 422)

        txt_as_docx = client.post(
            "/api/templates/extract-file",
            json={
                "name": "fake.docx",
                "data": base64.b64encode(b"plain text disguised as docx").decode("ascii"),
            },
        )
        self.assertEqual(txt_as_docx.status_code, 422)

        # P1-1: RecordNotFound during optional template_propose degrades cleanly to extracted body
        with patch.object(backend, "template_propose", side_effect=RecordNotFound("not_found")):
            res_missing = client.post(
                "/api/templates/extract-file",
                json={
                    "name": "brief.md",
                    "data": base64.b64encode(md_bytes).decode("ascii"),
                    "record": "PO-999999",
                },
            )
            self.assertEqual(res_missing.status_code, 200, res_missing.text)
            self.assertIn("Weekly Operations Brief", res_missing.json()["body"])

    def test_extract_file_rejects_disallowed_extensions_and_bad_payloads(self) -> None:
        client, _ = self._client()
        bad_ext = client.post(
            "/api/templates/extract-file",
            json={"name": "script.exe", "data": base64.b64encode(b"MZ").decode("ascii")},
        )
        self.assertEqual(bad_ext.status_code, 422)

        bad_b64 = client.post(
            "/api/templates/extract-file",
            json={"name": "notes.md", "data": "%%%not-base64%%%"},
        )
        self.assertEqual(bad_b64.status_code, 422)

    def test_brand_kit_forbids_non_owner_employees_and_allows_owner_and_admin(self) -> None:
        with TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            # Non-owner employee: GET returns can_edit=False, PUT & DELETE return 403 forbidden
            emp_client, _ = self._client(state_dir, is_owner=False, principals=["staff:employee"])
            got = emp_client.get("/api/brand-kit")
            self.assertEqual(got.status_code, 200)
            self.assertFalse(got.json()["can_edit"])

            put_res = emp_client.put(
                "/api/brand-kit",
                json={"company_name": "Unauthorized Corp", "accent_color": "#0f172a"},
            )
            self.assertEqual(put_res.status_code, 403)
            self.assertEqual(put_res.json()["error"]["code"], "forbidden")

            del_res = emp_client.delete("/api/brand-kit/logo")
            self.assertEqual(del_res.status_code, 403)
            self.assertEqual(del_res.json()["error"]["code"], "forbidden")

            # Explicitly configured workspace admin via PLX_FEEDBACK_ADMINS is allowed
            with patch.dict("os.environ", {"PLX_FEEDBACK_ADMINS": "staff:employee"}):
                got_admin = emp_client.get("/api/brand-kit")
                self.assertTrue(got_admin.json()["can_edit"])
                put_admin = emp_client.put(
                    "/api/brand-kit",
                    json={"company_name": "Admin Configured Co", "accent_color": "#0f172a"},
                )
                self.assertEqual(put_admin.status_code, 200, put_admin.text)

    def test_brand_kit_persists_valid_png_and_svg_and_deletes_logo_without_key_leak(self) -> None:
        with TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            client, _ = self._client(state_dir, is_owner=True)

            initial = client.get("/api/brand-kit")
            self.assertEqual(initial.status_code, 200)
            self.assertEqual(initial.json()["company_name"], "")
            self.assertTrue(initial.json()["can_edit"])
            self.assertIsNone(initial.json()["logo_data_url"])

            png_url = _data_url("image/png", _TINY_PNG)
            saved = client.put(
                "/api/brand-kit",
                json={
                    "company_name": "Northstar Manufacturing",
                    "header_text": "Commercial Operations & Quality",
                    "footer_text": "Confidential, prepared for recipient review",
                    "accent_color": "#1D4ED8",
                    "logo_data_url": png_url,
                    "logo_filename": "northstar-mark.png",
                },
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            got = saved.json()
            self.assertEqual(got["company_name"], "Northstar Manufacturing")
            self.assertEqual(got["accent_color"], "#1d4ed8")
            self.assertEqual(got["logo_mime"], "image/png")
            self.assertEqual(got["logo_size_bytes"], len(_TINY_PNG))
            self.assertEqual(got["logo_filename"], "northstar-mark.png")
            # P1-3: Never leak raw internal principal key in updated_by
            self.assertNotIn("staff:demo", str(got.get("updated_by") or ""))
            self.assertTrue((state_dir / "brand-kit" / "brand_kit.json").is_file())

            # Clean SVG with local fragment gradient ref & XML comment (comment stripped on re-serialize)
            clean_svg = (
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                b'<!-- strip-me --><defs><linearGradient id="g1"><stop offset="0%" stop-color="#1d4ed8"/></linearGradient></defs>'
                b'<rect width="32" height="32" rx="6" fill="url(#g1)"/></svg>'
            )
            saved_svg = client.put(
                "/api/brand-kit",
                json={
                    "company_name": "Northstar Manufacturing",
                    "header_text": "Commercial Operations",
                    "footer_text": "Confidential",
                    "accent_color": "#0f766e",
                    "logo_data_url": _data_url("image/svg+xml", clean_svg),
                    "logo_filename": "mark.svg",
                },
            )
            self.assertEqual(saved_svg.status_code, 200, saved_svg.text)
            self.assertEqual(saved_svg.json()["logo_mime"], "image/svg+xml")
            # Re-serialized XML strips XML comments
            b64_part = saved_svg.json()["logo_data_url"].split(",", 1)[1]
            self.assertNotIn(b"strip-me", base64.b64decode(b64_part))

            # Delete logo preserves company details
            cleared = client.delete("/api/brand-kit/logo")
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertIsNone(cleared.json()["logo_data_url"])
            self.assertEqual(cleared.json()["logo_size_bytes"], 0)
            self.assertEqual(cleared.json()["company_name"], "Northstar Manufacturing")

    def test_brand_kit_rejects_unsafe_svg_variants_depth_limits_and_oversized_logos(self) -> None:
        unsafe_svgs = [
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><rect width="10" height="10"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><body xmlns="http://www.w3.org/1999/xhtml"><script>x()</script></body></foreignObject></svg>',
            b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg xmlns="http://www.w3.org/2000/svg">&xxe;</svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"><rect width="10" height="10"/></a></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><a href="#local"><rect width="10" height="10"/></a></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.example/track.png"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><style>@import url("https://evil.example/a.css");</style></svg>',
            # P0-4: external url() on presentation attributes
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect fill="url(https://evil.example/a.svg#g)"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect filter="url(http://evil.example/f#x)"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect mask="url(//evil.example/m)"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect clip-path="url(https://evil.example/c)"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect stroke="url(https://evil.example/s"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect fill="\\75rl(https://evil.example/x)"/></svg>',
            # P0-4: CSS backslash escapes and image-set()
            b'<svg xmlns="http://www.w3.org/2000/svg"><style>.a{background:\\75rl(https://evil.example/x)}</style></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:image-set(url(#a))"/></svg>',
            # P0-4: newly blocked tags
            b'<svg xmlns="http://www.w3.org/2000/svg"><filter id="f"><feImage href="#a"/></filter></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><animateColor attributeName="fill"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><discard begin="1s"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><mpath href="#p"/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><math><mi>x</mi></math></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><portal/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><slot/></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><template><rect/></template></svg>',
            b'<svg xmlns="http://www.w3.org/2000/svg"><canvas/></svg>',
        ]
        for payload in unsafe_svgs:
            with self.subTest(payload=payload[:70]):
                with self.assertRaises(UserFacing) as ctx:
                    validate_logo_data_url(_data_url("image/svg+xml", payload))
                self.assertEqual(ctx.exception.status, 422)

        # P0-4: Depth ceiling (> MAX_SVG_DEPTH)
        deep = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            + "<g>" * (MAX_SVG_DEPTH + 2)
            + "</g>" * (MAX_SVG_DEPTH + 2)
            + "</svg>"
        ).encode("utf-8")
        with self.assertRaises(UserFacing) as ctx:
            validate_logo_data_url(_data_url("image/svg+xml", deep))
        self.assertEqual(ctx.exception.status, 422)

        # P0-4: Too many <use> elements (> MAX_SVG_USE_ELEMENTS)
        many_use = (
            '<svg xmlns="http://www.w3.org/2000/svg"><defs><rect id="r"/></defs>'
            + '<use href="#r"/>' * (MAX_SVG_USE_ELEMENTS + 1)
            + "</svg>"
        ).encode("utf-8")
        with self.assertRaises(UserFacing) as ctx:
            validate_logo_data_url(_data_url("image/svg+xml", many_use))
        self.assertEqual(ctx.exception.status, 422)

        # P0-4: Too many total elements (> MAX_SVG_ELEMENTS)
        many_elems = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            + "<rect/>" * (MAX_SVG_ELEMENTS + 1)
            + "</svg>"
        ).encode("utf-8")
        with self.assertRaises(UserFacing) as ctx:
            validate_logo_data_url(_data_url("image/svg+xml", many_elems))
        self.assertEqual(ctx.exception.status, 422)

        # Oversized (> 512 KB)
        too_big = b"\x89PNG\r\n\x1a\n" + (b"0" * MAX_LOGO_BYTES)
        with self.assertRaises(UserFacing) as ctx:
            validate_logo_data_url(_data_url("image/png", too_big))
        self.assertEqual(ctx.exception.status, 422)
        self.assertIn("512 KB", ctx.exception.message)

        # Spoofed MIME / bad magic bytes
        with self.assertRaises(UserFacing) as ctx:
            validate_logo_data_url(_data_url("image/png", b"not really a png"))
        self.assertEqual(ctx.exception.status, 422)

        # Invalid accent color via HTTP
        client, _ = self._client(is_owner=True)
        bad_color = client.put(
            "/api/brand-kit",
            json={"company_name": "Acme", "accent_color": "javascript:alert(1)"},
        )
        self.assertEqual(bad_color.status_code, 422)

    def test_view_as_allows_repo_and_brand_get_readonly_and_refuses_writes(self) -> None:
        from operating import employee_permissions as ep
        from operating import session_identity as si
        from operator_api import view_as as va

        tid = "11111111-1111-1111-1111-111111111111"
        owner_oid = "22222222-2222-2222-2222-222222222222"
        emp_oid = "33333333-3333-3333-3333-333333333333"

        def _view_session(oid: str, exp: int) -> si.SessionIdentity:
            principal = ep.EmployeePrincipal(tid, oid)
            return si.SessionIdentity(
                tenant="plx",
                channel=si.CHANNEL_CONSOLE,
                author_kind=si.AUTHOR_HUMAN,
                proof=si.PROOF_VIEW_AS,
                employee=principal,
                principals=frozenset({principal.principal}),
                expires_at=exp,
                identities=frozenset({oid, "vince@plx.example"}),
            )

        with TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            backend = _BrandTestBackend(state_dir, is_owner=True)
            backend.view_as = va.ViewAs(
                candidates=lambda: [
                    (emp_oid, "vince@plx.example"),
                    (owner_oid, "owner@plx.example"),
                ],
                excluded=lambda: (lambda _oid: False),
                identity=_view_session,
                audit=va.Audit(state_dir),
            )
            owner_principal = ep.EmployeePrincipal(tid, owner_oid)
            owner_session = si.SessionIdentity(
                tenant="plx",
                channel=si.CHANNEL_CONSOLE,
                author_kind=si.AUTHOR_HUMAN,
                proof=si.PROOF_CONFIGURED,
                employee=owner_principal,
                principals=frozenset({owner_principal.principal}),
                access="full_read:" + "+".join(sorted(ep.FULL_READ_SCOPES)) + ":mail_all",
                full_mail=True,
                identities=frozenset({owner_oid, "owner@plx.example"}),
            )
            app = create_app(backend, DevAuth(lambda: owner_session, mode="mock"), secure_cookie=False)
            client = TestClient(app, base_url="http://testserver")
            self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)

            headers = {va.HEADER: va.key_of(emp_oid)}
            # Outside View-As, owner can edit Brand Kit
            owner_brand = client.get("/api/brand-kit")
            self.assertEqual(owner_brand.status_code, 200, owner_brand.text)
            self.assertTrue(owner_brand.json()["can_edit"])

            # GET /api/templates/repo and GET /api/brand-kit are allowed in View-As,
            # but can_edit must be False even when _is_brand_editor returns True
            repo_res = client.get("/api/templates/repo", headers=headers)
            self.assertEqual(repo_res.status_code, 200, repo_res.text)
            brand_res = client.get("/api/brand-kit", headers=headers)
            self.assertEqual(brand_res.status_code, 200, brand_res.text)
            self.assertFalse(brand_res.json()["can_edit"])

            # GET /api/ask/chats must NOT trigger background simple_ask.ready() under View-As
            with patch("operator_api.simple_ask.ready") as ready_mock:
                chats_res = client.get("/api/ask/chats", headers=headers)
                self.assertEqual(chats_res.status_code, 200, chats_res.text)
                ready_mock.assert_not_called()

            # Writes are strictly refused in View-As with view_as_refused
            put_res = client.put(
                "/api/brand-kit",
                headers=headers,
                json={"company_name": "Blocked", "accent_color": "#0f172a"},
            )
            self.assertEqual(put_res.status_code, 403)
            self.assertEqual(put_res.json()["error"]["code"], "view_as_refused")

            del_res = client.delete("/api/brand-kit/logo", headers=headers)
            self.assertEqual(del_res.status_code, 403)
            self.assertEqual(del_res.json()["error"]["code"], "view_as_refused")


if __name__ == "__main__":
    unittest.main()
