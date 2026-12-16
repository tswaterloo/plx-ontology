"""An interactive page opens in its frame for a person signed in with Microsoft (a bearer
token only: a frame's request carries no header), through a one-time view, under the page's
own policy, and for nobody else. Evidence: isolated-fixture (12-15 owner report: the panel
showed ``sign_in_required`` for every real person)."""
from __future__ import annotations

import logging
import unittest
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from operator_api.app import create_app
from operator_api.auth import AuthRequired, Reader, fixture_identity
from operator_api.errors import UserFacing
from operator_api.mock import MockBackend

PAGE_ID = "f_" + "0" * 23 + "1"
DOC_ID = "f_" + "0" * 23 + "2"
OTHER_PAGE_ID = "f_" + "0" * 23 + "3"
PAGE = "<!doctype html><title>Growth</title><script>document.title='ran'</script><p>FY growth"
TOKENS = {"Bearer token-a": "staff:a", "Bearer token-b": "staff:b"}


class BearerOnly:
    """The Microsoft mode's rule (``auth.EntraAuth``): the Authorization header alone says
    who reads; no cookie is ever a person's session."""
    mode = "entra"

    def __init__(self):
        self.sessions = {p: fixture_identity("plx", [p])() for p in TOKENS.values()}

    def authenticate(self, headers, cookies):
        principal = TOKENS.get(headers.get("authorization") or "")
        if principal is None:
            raise AuthRequired("sign_in_required")
        return Reader(self.sessions[principal], self.mode, principal)

    def config(self):
        return {"mode": "entra", "dev_login": False, "sign_in": "microsoft"}


class Files(MockBackend):
    """Made files as the reader's own door keeps them: a's page and document."""

    def __init__(self):
        super().__init__()
        self.files = {PAGE_ID: ("staff:a", PAGE, "html"), DOC_ID: ("staff:a", "doc", "docx"),
                      OTHER_PAGE_ID: ("staff:a", "<p>other", "html")}

    def instruct_file(self, reader, file_id):
        owner, text, kind = self.files.get(file_id, (None, "", ""))
        if owner is None or owner != reader.key:
            raise UserFacing("not_found", "That file is not one of yours.", 404)
        return text.encode(), kind, f"growth.{kind}"


def client(backend=None):
    backend = backend or Files()
    app = create_app(backend, BearerOnly(), secure_cookie=False)
    return TestClient(app, base_url="http://testserver"), app, backend


def as_frame(c, url):
    """What a frame's navigation sends: no Authorization header, no cookie."""
    c.cookies.clear()
    return c.get(url)


class SharedStore(unittest.TestCase):
    """12-15 review: a deploy's warm switch moves readers between two API processes mid-load;
    a view minted by one opens in the other, still once, and only with its state directory."""

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name

    def test_a_view_minted_by_one_process_opens_once_in_another(self):
        import os
        import stat
        from operator_api.artifact_views import ArtifactViews
        first, second = ArtifactViews(self.state), ArtifactViews(self.state)
        token = first.mint("instruct", PAGE_ID, PAGE)
        spool = first.dir
        self.assertEqual(stat.S_IMODE(os.stat(spool).st_mode), 0o700)
        names = os.listdir(spool)
        self.assertEqual(len(names), 1)
        self.assertNotIn(token, names[0])                       # held as its hash only
        self.assertEqual(stat.S_IMODE(os.stat(spool / names[0]).st_mode), 0o600)
        self.assertEqual(second.redeem(token, "instruct", PAGE_ID), PAGE)
        self.assertIsNone(first.redeem(token, "instruct", PAGE_ID))
        self.assertIsNone(second.redeem(token, "instruct", PAGE_ID))
        self.assertEqual(os.listdir(spool), [])

    def test_many_requests_racing_for_one_view_open_it_exactly_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from operator_api.artifact_views import ArtifactViews
        views = [ArtifactViews(self.state) for _ in range(4)]
        for _ in range(20):
            token = views[0].mint("shared", "s_" + "1" * 24, PAGE)
            with ThreadPoolExecutor(8) as pool:
                got = list(pool.map(lambda i: views[i % 4].redeem(token, "shared", "s_" + "1" * 24),
                                     range(16)))
            self.assertEqual(sum(1 for g in got if g == PAGE), 1)
            self.assertEqual(sum(1 for g in got if g is None), 15)

    def test_views_past_their_time_are_refused_and_swept(self):
        import os
        from operator_api.artifact_views import ArtifactViews
        now = [1_000_000.0]
        views = ArtifactViews(self.state, clock=lambda: now[0])
        stale = views.mint("instruct", PAGE_ID, PAGE)
        now[0] += 61
        self.assertIsNone(views.redeem(stale, "instruct", PAGE_ID))
        left = views.mint("instruct", PAGE_ID, PAGE)
        os.utime(views.dir / os.listdir(views.dir)[0], (now[0] - 200, now[0] - 200))
        views.mint("instruct", PAGE_ID, PAGE)                    # sweeps what is long past
        self.assertEqual(views.held(), 1)
        self.assertIsNone(views.redeem(left, "instruct", PAGE_ID))

    def test_the_api_keeps_its_views_in_the_state_directory(self):
        backend = Files()
        backend.state_dir = self.state
        c, app, _ = client(backend)
        url = c.get(f"/api/instruct/files/{PAGE_ID}/artifact-view",
                    headers={"Authorization": "Bearer token-a"}).json()["url"]
        self.assertEqual(app.state.artifact_views.held(), 1)
        # the standby process of the same deploy opens it
        _c2, app2, _ = client(backend)
        token = parse_qs(urlsplit(url).query)["view"][0]
        self.assertEqual(app2.state.artifact_views.redeem(token, "instruct", PAGE_ID), PAGE)
        self.assertEqual(as_frame(c, url).status_code, 410)


class FramedPage(unittest.TestCase):
    def test_a_bearer_only_reader_sees_the_page_in_its_frame_under_its_own_policy(self):
        c, _app, _ = client()
        page_route = f"/api/instruct/files/{PAGE_ID}/artifact.html"
        # the bug: the frame's own request carries no header, so the route refuses it
        refused = as_frame(c, page_route)
        self.assertEqual(refused.status_code, 401)
        # the app asks for a view with its signed-in read, then frames its URL
        got = c.get(f"/api/instruct/files/{PAGE_ID}/artifact-view",
                    headers={"Authorization": "Bearer token-a"})
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.headers["cache-control"], "no-store")
        url = got.json()["url"]
        self.assertEqual(urlsplit(url).path, page_route)
        framed = as_frame(c, url)
        self.assertEqual(framed.status_code, 200, framed.text)
        self.assertEqual(framed.text, PAGE)
        self.assertTrue(framed.headers["content-type"].startswith("text/html"))
        policy = framed.headers["content-security-policy"]
        from operator_api import file_build
        self.assertEqual(policy, file_build.artifact_csp(PAGE))
        self.assertIn("sandbox allow-scripts", policy)        # opaque origin, scripts run
        self.assertIn("connect-src 'none'", policy)           # nothing fetched
        self.assertEqual(framed.headers["x-frame-options"], "SAMEORIGIN")
        self.assertEqual(framed.headers["referrer-policy"], "no-referrer")
        self.assertEqual(framed.headers["cache-control"], "no-store")
        # no name the page hints at is resolved (review 12-15: a dns-prefetch leak), from the
        # view's mint to the page
        self.assertEqual(framed.headers["x-dns-prefetch-control"], "off")
        self.assertEqual(got.headers["x-dns-prefetch-control"], "off")
        # a reader with the header still opens the route directly, as before
        direct = c.get(page_route, headers={"Authorization": "Bearer token-a"})
        self.assertEqual(direct.text, PAGE)
        # its download is the page's bytes, typed from the one table, as an attachment
        got = c.get(f"/api/instruct/files/{PAGE_ID}", headers={"Authorization": "Bearer token-a"})
        self.assertEqual(got.headers["content-type"], "text/html; charset=utf-8")
        self.assertTrue(got.headers["content-disposition"].startswith("attachment;"))

    def test_a_view_opens_once_and_only_its_own_page(self):
        c, app, _ = client()
        auth = {"Authorization": "Bearer token-a"}
        url = c.get(f"/api/instruct/files/{PAGE_ID}/artifact-view", headers=auth).json()["url"]
        self.assertEqual(as_frame(c, url).status_code, 200)
        again = as_frame(c, url)
        self.assertEqual(again.status_code, 410)
        self.assertNotIn("FY growth", again.text)
        self.assertIn("expired or was already used", again.text)
        self.assertIn("default-src 'none'", again.headers["content-security-policy"])
        self.assertNotIn("script-src", again.headers["content-security-policy"])
        self.assertEqual(again.headers["x-dns-prefetch-control"], "off")
        # a view made for one page never opens another, even the reader's own (and is spent)
        url = c.get(f"/api/instruct/files/{PAGE_ID}/artifact-view", headers=auth).json()["url"]
        token = parse_qs(urlsplit(url).query)["view"][0]
        other = as_frame(c, f"/api/instruct/files/{OTHER_PAGE_ID}/artifact.html?view={token}")
        self.assertEqual(other.status_code, 410)
        self.assertNotIn("<p>other", other.text)
        self.assertEqual(as_frame(c, url).status_code, 410)
        # nor a shared page's route
        url = c.get(f"/api/instruct/files/{PAGE_ID}/artifact-view", headers=auth).json()["url"]
        token = parse_qs(urlsplit(url).query)["view"][0]
        self.assertEqual(as_frame(c, f"/api/shared/items/s_{'0' * 24}/artifact.html"
                                     f"?view={token}").status_code, 410)
        self.assertEqual(app.state.artifact_views.held(), 0)

    def test_unknown_malformed_or_expired_views_fail_closed_and_no_token_is_logged(self):
        c, app, _ = client()
        route = f"/api/instruct/files/{PAGE_ID}/artifact.html"
        for bad in ("x", "A" * 43, "../" + "A" * 40, "", "A" * 64):
            got = as_frame(c, f"{route}?view={bad}")
            self.assertEqual(got.status_code, 410, bad)
            self.assertNotIn("FY growth", got.text)
        self.assertEqual(as_frame(c, f"{route}?view={'A' * 65}").status_code, 422)
        views = app.state.artifact_views
        now = [1000.0]
        views._clock = lambda: now[0]
        with self.assertLogs("operator_api.artifact_views", "INFO") as logs:
            url = c.get(f"/api/instruct/files/{PAGE_ID}/artifact-view",
                        headers={"Authorization": "Bearer token-a"}).json()["url"]
            now[0] += 61
            self.assertEqual(as_frame(c, url).status_code, 410)
        token = parse_qs(urlsplit(url).query)["view"][0]
        self.assertIn("expired", "\n".join(logs.output))
        self.assertNotIn(token, "\n".join(logs.output))
        self.assertEqual(views.held(), 0)

    def test_nobody_gets_a_view_of_a_page_that_is_not_theirs_or_not_a_page(self):
        c, app, backend = client()
        for headers, file_id, status in (({}, PAGE_ID, 401),
                                         ({"Authorization": "Bearer token-b"}, PAGE_ID, 404),
                                         ({"Authorization": "Bearer token-a"}, DOC_ID, 404),
                                         ({"Authorization": "Bearer token-a"}, "f_" + "9" * 24,
                                          404)):
            got = c.get(f"/api/instruct/files/{file_id}/artifact-view", headers=headers)
            self.assertEqual(got.status_code, status, (headers, file_id, got.text))
            self.assertNotIn("view=", got.text)
        self.assertEqual(app.state.artifact_views.held(), 0)
        # a view never names another reader's page: b's view of b's own page is b's page
        backend.files[OTHER_PAGE_ID] = ("staff:b", "<p>b's page", "html")
        url = c.get(f"/api/instruct/files/{OTHER_PAGE_ID}/artifact-view",
                    headers={"Authorization": "Bearer token-b"}).json()["url"]
        self.assertEqual(as_frame(c, url).text, "<p>b's page")

    def test_every_frame_of_many_gets_its_own_page_once(self):
        for n in (1, 10, 60):
            c, app, backend = client()
            ids = [f"f_{i:024d}" for i in range(100, 100 + n)]
            for i in ids:
                backend.files[i] = ("staff:a", f"<p>page {i}</p>", "html")
            urls = [c.get(f"/api/instruct/files/{i}/artifact-view",
                          headers={"Authorization": "Bearer token-a"}).json()["url"] for i in ids]
            self.assertEqual(len(set(urls)), n)
            for i, url in zip(ids, urls):
                self.assertEqual(as_frame(c, url).text, f"<p>page {i}</p>")
            self.assertEqual(app.state.artifact_views.held(), 0, n)

    def test_a_shared_page_route_without_a_sign_in_or_view_is_refused(self):
        c, _app, _ = client()
        route = f"/api/shared/items/s_{'0' * 24}"
        self.assertEqual(as_frame(c, f"{route}/artifact.html").status_code, 401)
        self.assertEqual(as_frame(c, f"{route}/artifact-view").status_code, 401)
        self.assertEqual(as_frame(c, f"{route}/artifact.html?view={'A' * 43}").status_code, 410)


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()
