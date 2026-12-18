"""Saving a made file to SharePoint or OneDrive (``operator_api.sharepoint_save``), at the
routes: the directory a person browses (theirs only), the live check of the folder they
pick, and the save, whose every outcome is a typed reason (never a silent failure), which
never overwrites and writes only where a grant naming the person holds write.
Evidence: injected-transport (a fake Graph read client and a fake SharePoint write)."""
from __future__ import annotations

import json
import shutil
import sqlite3
from urllib.parse import quote, unquote, urlsplit

from integrations import capture_sharepoint as cs
from integrations import live_source_guard as guard
from integrations.live_source_guard import SourceNotFound, SourceUnavailable
from operator_api.tests.test_instruct import ANA, BEN, Desk

SITE_DRIVE = "b!site-ops-drive"
FIN_DRIVE = "b!finance-drive"
ANA_ONEDRIVE = "b!ana-onedrive"
BEN_ONEDRIVE = "b!ben-onedrive"
ROOT, QUOTES, Q2026 = "01ROOT", "01QUOTES", "01Q2026"
NOW = "2026-12-09T12:00:00Z"


def _grant(roles, *who, inherited=True):
    return {"roles": list(roles), "identities": list(who), "inherited": inherited}


def _store(state, extra_folders=0):
    """A capture: the Operations site's library (Quotes/2026 under it, ``extra_folders``
    more under the root), a Finance-class library, Ana's and Ben's OneDrives."""
    store = cs.SharePointCaptureStore(state)
    db: sqlite3.Connection = store.db
    libs = [(SITE_DRIVE, "Operations", 0, "Documents"), (FIN_DRIVE, "Finance", 0, "Documents"),
            (ANA_ONEDRIVE, None, 1, "OneDrive"), (BEN_ONEDRIVE, None, 1, "OneDrive")]
    for drive, site, personal, name in libs:
        db.execute("INSERT INTO planned_libraries VALUES (?,?,?,?,?,?,?)",
                   (drive, "host,a,b", site, "host", personal, name, NOW))
        db.execute("INSERT INTO root_walks VALUES (?,?,?)", (drive, "/", NOW))
        db.execute("INSERT INTO walked_folders VALUES (?,?,?,?,?,?,?)",
                   (drive, ROOT + drive[-3:], "/", "/", None, None, 0))
    root = ROOT + SITE_DRIVE[-3:]
    db.execute("INSERT INTO walked_folders VALUES (?,?,?,?,?,?,?)",
               (SITE_DRIVE, QUOTES, "/", "/Quotes", "Quotes", root, 1))
    db.execute("INSERT INTO walked_folders VALUES (?,?,?,?,?,?,?)",
               (SITE_DRIVE, Q2026, "/", "/Quotes/2026", "2026", QUOTES, 2))
    for i in range(extra_folders):
        db.execute("INSERT INTO walked_folders VALUES (?,?,?,?,?,?,?)",
                   (SITE_DRIVE, f"01X{i:05d}", "/", f"/Box {i:05d}", f"Box {i:05d}", root, 1))
    db.execute("INSERT INTO drive_classes VALUES (?,?,?)", (FIN_DRIVE, "FINANCE", NOW))
    for drive, owner in ((ANA_ONEDRIVE, ANA[0]), (BEN_ONEDRIVE, BEN[0])):
        acl = {"status": "read", "grants": [_grant(("owner",), owner)], "identities": [owner]}
        db.execute("INSERT INTO items (l1_handle, drive_id, item_id, etag, root_path, path, "
                   "record, resources, source_acl, digest, content_status, text_status, "
                   "recorded_at, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (f"sharepoint://{drive}/f1@e", drive, "f1", "e", "/", "/a.docx", "{}",
                    "[]", json.dumps(acl), "d", "read", "read", NOW, NOW))
    db.commit()
    store.close()


class Graph:
    """The GET-only Graph client as the save reads it: folders (id -> path), each
    folder's permissions as Graph answers them, the files present (path -> size)."""

    def __init__(self):
        self.folders = {QUOTES: "/Quotes", Q2026: "/Quotes/2026"}
        self.parents = {QUOTES: ROOT + SITE_DRIVE[-3:], Q2026: QUOTES}
        self.perms = {}
        self.files = {}
        self.down = False
        self.gets = []
        self.lists = {}       # drive -> its list facet as Graph answers /drives/{d}/list
        self.facets = {}      # folder id -> extra facets (specialFolder, createdBy)
        self.changes = {}     # folder id -> its files' lastModifiedBy

    def get_json(self, url, **_kw):
        self.gets.append(url)
        if self.down:
            raise SourceUnavailable("graph down")
        path = unquote(urlsplit(url).path)
        if path.endswith("/list"):
            drive = path.split("/drives/", 1)[1].split("/")[0]
            return self.lists.get(drive, {"list": {"hidden": False, "template": "documentLibrary"}})
        if "/root:" in path:
            wanted = path.split("/root:", 1)[1].rstrip(":")
            if wanted in self.files:
                return {"id": "NEWITEM", "size": self.files[wanted],
                        "webUrl": "https://host/sites/ops" + wanted}
            raise SourceNotFound("no such file")
        item = path.rsplit("/items/", 1)[1]
        if item not in self.folders:
            raise SourceNotFound("no such folder")
        return self._item(item)

    def _item(self, item):
        where = self.folders[item]
        got = {"id": item, "folder": {"childCount": 0}, "name": where.rsplit("/", 1)[1],
               "webUrl": "https://host/sites/ops" + where, **self.facets.get(item, {})}
        if item in self.parents:   # a library's root has no parent
            got["parentReference"] = {"driveId": SITE_DRIVE, "id": self.parents[item],
                                      "path": f"/drives/{SITE_DRIVE}/root:" + where.rsplit("/", 1)[0]}
        return got

    def get_pages(self, url, *, max_pages, max_items, **_kw):
        if self.down:
            raise SourceUnavailable("graph down")
        path = unquote(urlsplit(url).path)
        item = path.split("/items/", 1)[1].split("/")[0]
        if path.endswith("/children"):
            files = [{"id": f"file{i}", "lastModifiedBy": m, "createdDateTime": made,
                      "lastModifiedDateTime": changed}
                     for i, (m, made, changed) in enumerate(self.changes.get(item, ()))]
            return [self._item(f) for f, up in self.parents.items() if up == item] + files, {"complete": True}
        return list(self.perms.get(item, ())), {"complete": True}


def _user(roles, email):
    return {"roles": list(roles), "grantedToV2": {"user": {"email": email, "id": "x"}}}


def _site_group(roles, name):
    return {"roles": list(roles), "grantedToV2": {"siteGroup": {"id": "5", "loginName": name}}}


class SharePointSaveTest(Desk):
    def setUp(self):
        super().setUp()
        from operating import autopilot_write as aw
        from operating import autopilot_write_adapters as wa
        _store(self.tmp)
        self.graph = Graph()
        b = self.backend
        b.sharepoint_capture_dir = str(self.tmp)
        b._graph = lambda: self.graph
        self.sent = []
        self.answers = []

        def transport(request, key):
            # the write as it would leave: one of the approved write shapes, checked by
            # the live guard itself (SharePoint opened)
            guard.check_write_request(request["method"], request["url"],
                                      request.get("headers") or {}, b"x",
                                      environ={guard.WRITES_FLAG: "sharepoint"})
            self.sent.append(dict(request))
            status, body = self.answers.pop(0) if self.answers else (201, {"id": "NEWITEM"})
            if 200 <= status < 300:
                name = unquote(urlsplit(request["url"]).path).split(":/", 1)[1].split(":/")[0]
                self.graph.files[self.graph.folders[Q2026] + "/" + name] = request["body_bytes"]
            return status, body
        b.autopilot_adapters = {"sharepoint_write": wa.SharePointAdapter(transport, environ={})}
        b.writes_environ = {**b.writes_environ, aw.APPROVED_ENV: "sharepoint_write"}
        self.graph.perms[Q2026] = [_user(("write",), ANA[0])]
        # a file Ana made in Ask (as plx.build_file keeps one): the only kind of file saved
        from operating import plain_files
        ana_key = f"staff:{ANA[0].split('@')[0]}"   # Ana's session key (Desk.client)
        made = b._uploads().prepare(ana_key, name="Lavender plan.docx", kind="docx",
                                    data=plain_files.document("docx", "# Lavender plan\n\n"
                                                              "Ship 4 Nov."), target=None)
        self.made_url = f"/api/instruct/files/{made['file_id']}"
        self.body = {"title": "Lavender plan", "format": "docx", "drive_id": SITE_DRIVE,
                     "folder_id": Q2026, "source_url": self.made_url, "confirm": True}

    def save(self, client=None, **change):
        got = (client or self.ana).post("/api/artifacts/sharepoint-upload",
                                        json={**self.body, **change})
        self.assertEqual(got.status_code, 200, got.text)
        return got.json()

    # ---- the directory ----------------------------------------------------------------

    def test_each_person_browses_only_their_libraries_folders_and_search(self):
        """Business sites for everyone; a Finance-class library not for staff without
        finance reading; of the OneDrives only one's own, in the list, a folder read and a
        search alike (Ben never sees Ana's OneDrive)."""
        libs = self.ana.get("/api/sharepoint/browse").json()
        self.assertEqual([(d["site"], d["drive_id"]) for d in libs["libraries"]],
                         [("OneDrive", ANA_ONEDRIVE), ("Operations", SITE_DRIVE)])
        # a team site says before any pick that saving there needs the person's own
        # Microsoft sign-in (pending admin approval); their OneDrive carries no such note
        self.assertEqual([(d["personal"], bool(d["note"])) for d in libs["libraries"]],
                         [(True, False), (False, True)])
        ben = self.ben.get("/api/sharepoint/browse").json()["libraries"]
        self.assertEqual({d["drive_id"] for d in ben}, {BEN_ONEDRIVE, SITE_DRIVE})
        for path in (f"/api/sharepoint/browse?drive_id={ANA_ONEDRIVE}",
                     f"/api/sharepoint/browse?drive_id={FIN_DRIVE}",
                     f"/api/sharepoint/check?drive_id={ANA_ONEDRIVE}&folder_id="
                     f"{ROOT + ANA_ONEDRIVE[-3:]}&name=a.docx"):
            self.assertEqual(self.ben.get(path).status_code, 404, path)
        self.assertEqual(self.ben.post("/api/artifacts/sharepoint-upload", json={
            **self.body, "drive_id": ANA_ONEDRIVE,
            "folder_id": ROOT + ANA_ONEDRIVE[-3:]}).status_code, 404)
        legacy = self.ben.get("/api/sharepoint/folders").json()["folders"]
        self.assertEqual({f["drive_id"] for f in legacy}, {BEN_ONEDRIVE, SITE_DRIVE})
        # a folder: its sub-folders and the trail from the library's root
        quotes = self.ana.get(f"/api/sharepoint/browse?drive_id={SITE_DRIVE}"
                              f"&folder_id={QUOTES}").json()
        self.assertEqual([f["name"] for f in quotes["folders"]], ["2026"])
        self.assertEqual([t["name"] for t in quotes["trail"]], ["Documents", "Quotes"])
        self.assertEqual(quotes["folders"][0]["location"], "Operations › Documents › Quotes › 2026")
        found = self.ana.get("/api/sharepoint/browse?q=quotes 2026").json()
        self.assertEqual([(f["drive_id"], f["folder_id"]) for f in found["folders"]],
                         [(SITE_DRIVE, Q2026)])

    def test_a_folder_made_since_the_last_walk_is_read_live_opened_and_checked(self):
        """The walk records folders now and then; a folder made since is read live when its
        parent is opened (merged with the walked ones, each once), opens with its trail and
        is checked like any other. SharePoint unreachable: the walked folders stand, said."""
        self.graph.folders["01NEW"] = "/Quotes/2027 plans"
        self.graph.parents["01NEW"] = QUOTES
        quotes = self.ana.get(f"/api/sharepoint/browse?drive_id={SITE_DRIVE}&folder_id={QUOTES}").json()
        self.assertEqual([f["name"] for f in quotes["folders"]], ["2026", "2027 plans"])
        self.assertEqual(quotes["live"]["status"], "ok")
        new = self.ana.get(f"/api/sharepoint/browse?drive_id={SITE_DRIVE}&folder_id=01NEW").json()
        self.assertEqual(new["folder"]["location"].split(" › ")[-2:], ["Quotes", "2027 plans"])
        self.assertEqual([t["name"] for t in new["trail"]][-2:], ["Quotes", "2027 plans"])
        self.graph.perms["01NEW"] = [_user(("write",), ANA[0])]
        got = self.ana.get(f"/api/sharepoint/check?drive_id={SITE_DRIVE}&folder_id=01NEW"
                           "&name=Plan.docx").json()
        self.assertEqual(got["status"], "ok")
        self.graph.down = True
        down = self.ana.get(f"/api/sharepoint/browse?drive_id={SITE_DRIVE}&folder_id={QUOTES}").json()
        self.assertEqual(([f["name"] for f in down["folders"]], down["live"]["status"]),
                         (["2026"], "unreachable"))
        # another library's folder id is never read into this one
        self.graph.down = False
        self.assertEqual(self.ana.get(f"/api/sharepoint/browse?drive_id={FIN_DRIVE}&folder_id=01NEW"
                                      ).status_code in (403, 404), True)

    def test_every_folder_is_reached_page_by_page(self):
        """No cut-off: 1, 10 and 450 folders under a root all come back, each once, a
        display page at a time (``next_offset``), in a folder read and a search."""
        for n in (1, 10, 450):
            with self.subTest(n=n):
                shutil.rmtree(self.tmp / "sharepoint-capture")
                _store(self.tmp, extra_folders=n)
                for query in (f"drive_id={SITE_DRIVE}", "q=box"):
                    seen, offset = [], 0
                    while offset is not None:
                        page = self.ana.get(f"/api/sharepoint/browse?{query}&offset={offset}").json()
                        seen += [f["folder_id"] for f in page["folders"]]
                        offset = page["next_offset"]
                    boxes = [s for s in seen if s.startswith("01X")]
                    self.assertEqual((len(boxes), len(set(boxes)), page["total"]),
                                     (n, n, n + (1 if query.startswith("drive") else 0)))

    # ---- the live check -----------------------------------------------------------------

    def test_the_folder_is_checked_live_for_write_access_and_the_name(self):
        def check(name="Lavender plan.docx"):
            return self.ana.get(f"/api/sharepoint/check?drive_id={SITE_DRIVE}"
                                f"&folder_id={Q2026}&name={name}").json()
        self.assertEqual((check()["status"], check()["taken"]), ("ok", False))
        self.graph.files["/Quotes/2026/Lavender plan.docx"] = 10
        self.graph.files["/Quotes/2026/Lavender plan (2).docx"] = 10
        self.assertEqual((check()["taken"], check()["free_name"]),
                         (True, "Lavender plan (3).docx"))
        cases = {
            # only a site group holds write on a team site: whether Ana is in it is not
            # read with the app's token; her own Microsoft sign-in is needed (not yet approved)
            "needs_signin": [_site_group(("write",), "ops members"),
                                  _user(("read",), ANA[0])],
            "no_write": [_user(("write",), BEN[0]), _user(("read",), ANA[0])],
        }
        for reason, perms in cases.items():
            with self.subTest(reason):
                self.graph.perms[Q2026] = perms
                got = check()
                self.assertEqual((got["status"], got["reason"], got["retry"]),
                                 (reason, reason, False))
                self.assertTrue(got["message"])
        # on her own OneDrive the same group-only grant stays "not confirmed": no sign-in
        # would change what the permission list shows there
        ana_root = ROOT + ANA_ONEDRIVE[-3:]
        self.graph.folders[ana_root] = "/"
        self.graph.perms[ana_root] = [_site_group(("write",), "someone's group")]
        own = self.ana.get(f"/api/sharepoint/check?drive_id={ANA_ONEDRIVE}&folder_id="
                           f"{ana_root}&name=a.docx").json()
        self.assertEqual((own["status"], own["folder"]["personal"]),
                         ("write_unconfirmed", True))
        # a OneDrive reads once ("OneDrive", not "OneDrive › OneDrive")
        self.assertEqual(own["folder"]["location"], "OneDrive")
        self.graph.perms[ana_root] = [_user(("owner",), ANA[0])]
        own = self.ana.get(f"/api/sharepoint/check?drive_id={ANA_ONEDRIVE}&folder_id="
                           f"{ana_root}&name=a.docx").json()
        self.assertEqual((own["status"], own["taken"]), ("ok", False))
        self.graph.perms[Q2026] = [_user(("write",), ANA[0])]
        del self.graph.folders[Q2026]
        self.assertEqual(check()["reason"], "folder_gone")
        self.graph.folders[Q2026] = "/Quotes/2026"
        self.graph.down = True
        got = check()
        self.assertEqual((got["reason"], got["retry"]), ("sharepoint_unreachable", True))
        self.assertEqual(self.ana.get(f"/api/sharepoint/check?drive_id=bad%2Fid&folder_id="
                                      f"{Q2026}&name=a.docx").status_code, 422)

    # ---- the save -----------------------------------------------------------------------

    def test_a_confirmed_save_writes_one_new_file_and_reads_it_back(self):
        self.assertEqual(self.save(confirm=False)["reason"], "not_confirmed")
        self.assertEqual(self.sent, [])
        got = self.save()
        self.assertEqual((got["status"], got["filename"]), ("saved", "Lavender plan.docx"))
        self.assertEqual(got["web_url"], "https://host/sites/ops/Quotes/2026/Lavender plan.docx")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["method"], "PUT")
        self.assertTrue(self.sent[0]["url"].endswith(
            f"/items/{Q2026}:/Lavender%20plan.docx:/content"
            "?@microsoft.graph.conflictBehavior=fail"))
        # the same name again: never overwritten, the next free name offered
        again = self.save()
        self.assertEqual((again["status"], again["free_name"]),
                         ("name_taken", "Lavender plan (2).docx"))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.save(name="Lavender plan (2).docx")["status"], "saved")

    def test_a_made_file_is_saved_as_its_own_kind_under_one_extension(self):
        # 12-15 owner: an interactive page was offered as ``petra-fy-growth.html.docx``; the
        # file saved is the page itself, named with its own kind's extension and no other
        page = self.backend._uploads().prepare(
            f"staff:{ANA[0].split('@')[0]}", name="petra-fy-growth.html", kind="html",
            data=b"<!doctype html><p>FY growth", target=None)
        url = f"/api/instruct/files/{page['file_id']}"
        for asked, kept in (("petra-fy-growth.html.docx", "petra-fy-growth.html"),
                            ("petra-fy-growth (2).docx", "petra-fy-growth (2).html")):
            got = self.save(source_url=url, format="docx", name=asked)
            self.assertEqual((got["status"], got["filename"]), ("saved", kept), asked)
            self.assertTrue(self.sent[-1]["url"].endswith(
                f":/{quote(kept, safe='()')}:/content?@microsoft.graph.conflictBehavior=fail"))
            # the page's own bytes, sent as a page
            self.assertEqual(self.sent[-1]["body_bytes"], len(b"<!doctype html><p>FY growth"))
            self.assertEqual(self.sent[-1]["headers"]["Content-Type"], "text/html; charset=utf-8")
        # a document named for another kind keeps its own
        self.assertEqual(self.save(name="Lavender plan.pdf")["filename"], "Lavender plan.docx")

    def test_the_folders_a_person_saved_into_come_first_theirs_only(self):
        """The destination picker's Recent: the folders this person's files were saved
        into, the latest first, each once; a refused save is not one; another person
        sees none of them."""
        self.assertEqual(self.ana.get("/api/sharepoint/browse").json()["recent"], [])
        self.save(confirm=False)                        # not saved: not a recent place
        self.assertEqual(self.ana.get("/api/sharepoint/browse").json()["recent"], [])
        self.save()
        self.save(title="Rose plan")
        recent = self.ana.get("/api/sharepoint/browse").json()["recent"]
        self.assertEqual([(r["drive_id"], r["folder_id"]) for r in recent], [(SITE_DRIVE, Q2026)])
        self.assertIn("2026", recent[0]["location"])
        self.assertEqual(self.ben.get("/api/sharepoint/browse").json()["recent"], [])

    def _file(self, drive, item, path, acl=None, record=None):
        store = cs.SharePointCaptureStore(self.tmp)
        store.db.execute("INSERT INTO items (l1_handle, drive_id, item_id, etag, root_path, path, "
                   "record, resources, source_acl, digest, content_status, text_status, "
                   "recorded_at, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (f"sharepoint://{drive}/{item}@e", drive, item, "e", "/", path,
                    json.dumps(record or {}), "[]", json.dumps(acl or {"status": "read"}), "d",
                    "read", "read", NOW, NOW))
        store.db.commit()
        store.close()

    def _worked_read(self, client=None):
        """Let the background reads (the capture's who-changed-what, SharePoint's flags) end,
        asking again until the list says it read everything."""
        import threading
        for _ in range(5):
            for t in threading.enumerate():
                if t.name in ("sharepoint-worked", "sharepoint-flags"):
                    t.join(10)
            got = (client or self.ana).get("/api/sharepoint/browse").json()
            if got["suggested_status"] == "ok":
                return got
        return got

    def test_a_onedrive_whose_first_file_is_shared_is_still_its_owners(self):
        """12-16 live: the owner's OneDrive (44 files) was not offered because only its first
        file's permissions were read, and that file, shared with two people, inherits no
        owner grant; the picker opened on a hidden cache library. The owner is read from a
        file that inherits the site's owner grant, wherever it is."""
        store = cs.SharePointCaptureStore(self.tmp)
        store.db.execute("DELETE FROM items WHERE drive_id = ?", (ANA_ONEDRIVE,))
        store.db.commit()
        store.close()
        shared = {"status": "read", "identities": [ANA[0], BEN[0]], "grants": [
            _grant(("read",), BEN[0], inherited=False), _grant(("owner",), ANA[0], inherited=False)]}
        self._file(ANA_ONEDRIVE, "f0", "/shared.docx", shared)
        own = {"status": "read", "identities": [ANA[0]], "grants": [_grant(("owner",), ANA[0])]}
        self._file(ANA_ONEDRIVE, "f2", "/mine.docx", own)
        libs = self.ana.get("/api/sharepoint/browse").json()["libraries"]
        self.assertIn(ANA_ONEDRIVE, [d["drive_id"] for d in libs if d["personal"]])
        self.assertNotIn(ANA_ONEDRIVE, [d["drive_id"] for d in
                                        self.ben.get("/api/sharepoint/browse").json()["libraries"]])

    def test_suggested_folders_are_where_the_person_changed_files_latest_first(self):
        """Beside the folders saved into before: the folders where the person last changed
        files (the capture's lastModifiedBy), latest first, only in libraries they may
        browse, each once and never one already in Recent; another person gets their own."""
        def changed(drive, item, path, who, at):
            self._file(drive, item, path, record={"last_modified_by": who, "last_modified": at})
        changed(SITE_DRIVE, "q1", "/Quotes/2026/a.docx", ANA[0].upper(), "2026-12-10T09:00:00Z")
        changed(SITE_DRIVE, "q2", "/Quotes/b.docx", ANA[0], "2026-12-12T09:00:00Z")
        changed(SITE_DRIVE, "q3", "/Quotes/2026/c.docx", ANA[0], "2026-12-11T09:00:00Z")
        changed(FIN_DRIVE, "f9", "/x.xlsx", ANA[0], "2026-12-15T09:00:00Z")   # not hers to browse
        changed(SITE_DRIVE, "q4", "/Quotes/d.docx", BEN[0], "2026-12-16T09:00:00Z")
        # read in the background (a whole-capture read is never on a request): said meanwhile
        first = self.ana.get("/api/sharepoint/browse").json()
        self.assertIn(first["suggested_status"], ("reading", "ok"))
        got = self._worked_read()
        self.assertEqual(got["suggested_status"], "ok")
        got = got["suggested"]
        self.assertEqual([(r["folder_id"], r["at"]) for r in got],
                         [(QUOTES, "2026-12-12T09:00:00Z"), (Q2026, "2026-12-11T09:00:00Z")])
        self.assertTrue(all(r["why"] for r in got))
        self.assertEqual([r["folder_id"] for r in self._worked_read(self.ben)["suggested"]], [QUOTES])
        self.save()                                        # Quotes/2026 is now a Recent place
        got = self.ana.get("/api/sharepoint/browse").json()
        self.assertEqual([r["folder_id"] for r in got["recent"]], [Q2026])
        self.assertEqual([r["folder_id"] for r in got["suggested"]], [QUOTES])

    def test_what_sharepoint_marks_as_an_apps_is_never_offered(self):
        """12-16 screenshots: the owner's suggestions led with a hidden cache library,
        Teams' chat-files folder and Outlook's attachments folder. SharePoint's own flags
        decide, never a name: a library marked hidden (or system) is neither listed nor
        suggested; a special folder (Graph's specialFolder) and a folder an application made
        where every file of the person's was put there once and never changed (an app's drop
        folder) are not suggested; a folder where the person edited a file is."""
        extra = [(ANA_ONEDRIVE, "01CACHE", "/Cache", "Cache", 1),
                 (ANA_ONEDRIVE, "01ATT", "/Attachments", "Attachments", 1),
                 (ANA_ONEDRIVE, "01CHAT", "/Chat files", "Chat files", 1),
                 (ANA_ONEDRIVE, "01WORK", "/Lavender", "Lavender", 1)]
        store = cs.SharePointCaptureStore(self.tmp)
        cache_drive = "b!ana-cache"
        store.db.execute("INSERT INTO planned_libraries VALUES (?,?,?,?,?,?,?)",
                         (cache_drive, "host,a,b", None, "host", 1, "PersonalCacheLibrary", NOW))
        store.db.execute("INSERT INTO root_walks VALUES (?,?,?)", (cache_drive, "/", NOW))
        store.db.execute("INSERT INTO walked_folders VALUES (?,?,?,?,?,?,?)",
                         (cache_drive, "01CROOT", "/", "/", None, None, 0))
        store.db.execute("INSERT INTO walked_folders VALUES (?,?,?,?,?,?,?)",
                         (cache_drive, "01CSUB", "/", "/WebPartCache", "WebPartCache", "01CROOT", 1))
        for drive, fid, path, name, depth in extra:
            store.db.execute("INSERT INTO walked_folders VALUES (?,?,?,?,?,?,?)",
                             (drive, fid, "/", path, name, ROOT + drive[-3:], depth))
        store.db.commit()
        store.close()
        own = {"status": "read", "identities": [ANA[0]], "grants": [_grant(("owner",), ANA[0])]}
        self._file(cache_drive, "c1", "/c.json", own)
        for n, (folder, day) in enumerate((("/WebPartCache", "15"), ("/Attachments", "14"),
                                           ("/Chat files", "13"), ("/Lavender", "12")), 1):
            drive = cache_drive if folder == "/WebPartCache" else ANA_ONEDRIVE
            self._file(drive, f"x{n}", f"{folder}/f{n}.docx",
                       record={"last_modified_by": ANA[0], "last_modified": f"2026-12-{day}T09:00:00Z"})
        g = self.graph
        for fid, where in (("01CSUB", "/WebPartCache"), ("01ATT", "/Attachments"),
                           ("01CHAT", "/Chat files"), ("01WORK", "/Lavender")):
            g.folders[fid] = where
        g.lists[cache_drive] = {"list": {"hidden": True, "template": "documentLibrary"}}
        g.facets["01ATT"] = {"specialFolder": {"name": "attachments"}}
        teams = {"id": "teams-app", "displayName": "Microsoft Teams Web Client"}
        office = {"id": "office-app", "displayName": "Microsoft Office"}
        me = {"id": ANA[1], "email": ANA[0]}
        put, edited = "2026-12-13T09:00:00Z", "2026-12-13T10:30:00Z"
        g.facets["01CHAT"] = {"createdBy": {"application": teams, "user": me}}
        g.changes["01CHAT"] = [({"application": teams, "user": me}, put, put),
                               ({"application": {"id": "teams-desktop"}, "user": me}, put, put)]
        g.facets["01WORK"] = {"createdBy": {"application": office, "user": me}}
        g.changes["01WORK"] = [({"application": teams, "user": me}, put, put),
                               ({"application": office, "user": me}, put, edited)]
        got = self._worked_read()
        self.assertEqual([r["folder_id"] for r in got["suggested"]], ["01WORK"])
        self._worked_read()
        libs = self.ana.get("/api/sharepoint/browse").json()["libraries"]
        self.assertNotIn(cache_drive, [d["drive_id"] for d in libs])
        self.assertIn(ANA_ONEDRIVE, [d["drive_id"] for d in libs])

    def test_every_failure_is_a_reason_the_person_reads(self):
        """No silent failure: each refusal or SharePoint answer is a typed outcome with
        its sentence; retry offered only where a retry cannot overwrite."""
        scripted = {"name_taken": (409, {"code": "nameAlreadyExists"}),
                    "locked": (423, {"code": "resourceLocked"}),
                    "denied": (403, {"code": "accessDenied"}),
                    "uncertain": (500, {})}
        for i, (reason, answer) in enumerate(scripted.items()):
            with self.subTest(reason):
                self.answers.append(answer)
                got = self.save(name=f"Plan {i}.docx")
                self.assertEqual(got["status"], reason)
                self.assertTrue(got["message"])
                self.assertEqual(got["retry"], reason in ("locked", "uncertain"))
        self.graph.perms[Q2026] = [_site_group(("owner",), "ops owners")]
        before = len(self.sent)
        self.assertEqual(self.save(name="Plan x.docx")["status"], "needs_signin")
        self.assertEqual(self.save(name="Bad: name.docx")["status"], "name_refused")
        self.assertEqual(len(self.sent), before)
        # writes not opened on this server: said, with what is missing; nothing sent
        self.graph.perms[Q2026] = [_user(("write",), ANA[0])]
        self.backend.writes_environ = {k: v for k, v in self.backend.writes_environ.items()
                                       if "APPROVED" not in k}
        closed = self.save(name="Plan y.docx")
        self.assertEqual(closed["status"], "writes_closed")
        self.assertTrue(closed["missing"])
        self.assertEqual(len(self.sent), before)

    def test_a_file_over_the_upload_limit_is_refused_with_its_reason(self):
        from operating import autopilot_write_adapters as wa
        from unittest import mock
        with mock.patch.object(wa.SharePointAdapter, "MAX_BYTES", 10):
            got = self.save()
        self.assertEqual((got["status"], got["retry"]), ("too_large", False))
        self.assertEqual(self.sent, [])

    def test_only_the_readers_own_made_file_is_saved(self):
        self.assertEqual(self.ana.post("/api/artifacts/sharepoint-upload", json={
            **self.body, "source_url": "/api/instruct/files/f_" + "0" * 24}).status_code, 404)
        self.assertEqual(self.ben.post("/api/artifacts/sharepoint-upload",
                                       json=self.body).status_code, 404)
        # owner 12-14: an answer's words are never laid out as a document here; the person
        # has the model make the file first, then saves that file
        for words in ({"source_url": None, "content_markdown": "# Lavender plan\n\nShip 4 Nov."},
                      {"source_url": None, "content_markdown": ""}):
            got = self.ana.post("/api/artifacts/sharepoint-upload",
                                json={**self.body, **words})
            self.assertEqual((got.status_code, got.json()["error"]["code"]),
                             (422, "no_made_file"), words)
            self.assertIn("POST /api/model-files", got.json()["error"]["message"])
        self.assertEqual(self.sent, [])

    def test_a_chat_answer_saves_the_file_it_made_and_nothing_made_from_its_words(self):
        """A chat artifact saves the file its answer made (the model's own); a chat whose
        answer made no file is refused with why, never laid out from its words here. The
        file stays downloadable whatever the save's outcome."""
        documents: list = []

        class Log:
            def events(self, *, reader=None, thread=None, limit=50, offset=0):
                if thread == "ask:conv-42" and offset == 0:
                    return ([{"detail": json.dumps({"direct_answer":
                                                    "Late PO exposure is $142,500.",
                                                    "documents": documents})}], 1)
                return ([], 1)
        self.backend.work_log = Log()
        no_file = self.ana.post("/api/artifacts/sharepoint-upload", json={
            **self.body, "source_url": None, "artifact_id": "chat:conv-42"})
        self.assertEqual(no_file.json()["error"]["code"], "no_made_file")
        # the page then has the model make the file of that answer and saves that file
        runs: list = []
        self.backend._model_file_spawn = runs.append
        job = self.ana.post("/api/model-files", json={"kind": "docx", "name": "Exposure",
                                                      "chat": "chat:conv-42"}).json()
        runs[0]()
        self.assertIn("Late PO exposure is $142,500.", self.backend.asked[-1])
        made = self.ana.get(f"/api/model-files/{job['job_id']}").json()
        saved = self.save(source_url=made["download_url"], artifact_id="chat:conv-42",
                          name="Exposure.docx")
        self.assertEqual(saved["status"], "saved", saved)
        self.sent.clear()
        documents.append({"name": "Lavender plan.docx", "kind": "docx",
                          "download_url": self.made_url})
        got = self.save(source_url=None, artifact_id="chat:conv-42")
        self.assertEqual(got["status"], "saved")
        self.graph.perms[Q2026] = [_user(("read",), ANA[0])]
        refused = self.save(source_url=None, artifact_id="chat:conv-42", name="B.docx")
        self.assertEqual(refused["status"], "no_write")
        self.assertEqual(self.ana.get(refused["download_url"]).status_code, 200)

    def test_a_view_as_session_saves_nothing(self):
        """The owner viewing as a person sees their screens but writes nothing in their
        name: the save route and the save itself refuse a view-as session (403), even with
        the confirm, and no write leaves (the app's view-as gate refuses every write method
        before this; this is the route's own guard behind it)."""
        from types import SimpleNamespace
        from fastapi import Request
        from operator_api.errors import UserFacing
        app = self.ana.app
        route = next(r for r in app.routes
                     if getattr(r, "path", "") == "/api/artifacts/sharepoint-upload")
        signed_in = next(d.call for d in route.dependant.dependencies
                         if getattr(d.call, "__name__", "") == "reader")

        def viewing(request):
            real = signed_in(request)
            return SimpleNamespace(key=real.key, session=SimpleNamespace(view_as=True))
        viewing.__annotations__ = {"request": Request}   # a real class: this module's are strings
        app.dependency_overrides[signed_in] = viewing
        try:
            got = self.ana.post("/api/artifacts/sharepoint-upload", json=self.body)
        finally:
            app.dependency_overrides.pop(signed_in, None)
        self.assertEqual(got.status_code, 403, got.text)
        self.assertEqual(got.json()["error"]["code"], "view_as_read_only")
        with self.assertRaises(UserFacing) as caught:
            self.backend.sharepoint_upload_artifact(
                SimpleNamespace(key=ANA[0], session=SimpleNamespace(view_as=True)),
                title="Lavender plan", fmt="docx", drive_id=SITE_DRIVE, folder_id=Q2026,
                confirm=True, content_markdown="# Lavender plan")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.sent, [])
        # the same body from Ana herself saves: the refusal is the view-as, nothing else
        self.assertEqual(self.save()["status"], "saved")

    def test_the_routes_need_a_signed_in_reader(self):
        from fastapi.testclient import TestClient
        from operator_api.app import create_app
        from operator_api.auth import DevAuth
        from operating.session_identity import fixture_session
        anon = TestClient(create_app(self.backend, DevAuth(lambda: fixture_session(
            "plx", ["staff:x"]), mode="mock"), secure_cookie=False), base_url="http://testserver")
        for method, path in (("get", "/api/sharepoint/browse"), ("get", "/api/sharepoint/folders"),
                             ("get", f"/api/sharepoint/check?drive_id={SITE_DRIVE}&folder_id="
                                     f"{Q2026}&name=a.docx"),
                             ("post", "/api/artifacts/sharepoint-upload")):
            got = getattr(anon, method)(path, **({"json": self.body} if method == "post" else {}))
            self.assertEqual(got.status_code, 401, path)
        self.assertEqual(self.sent, [])
