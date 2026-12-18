#!/usr/bin/env python3
"""Tests for zotero-watcher using a mock Zotero Local API server."""

from __future__ import annotations

import http.server
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "zotero-watcher"


def load_watcher():
    loader = importlib.machinery.SourceFileLoader("zotero_watcher", str(SCRIPT))
    spec = importlib.util.spec_from_loader("zotero_watcher", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["zotero_watcher"] = mod
    loader.exec_module(mod)
    return mod


zw = load_watcher()


class MockState:
    def __init__(self) -> None:
        self.server_id = "TESTSERVERID"
        self.items: list[dict] = []
        self.collections: list[dict] = []
        self.local_enabled = True
        self.remember = True
        self.deny_auth = False
        self.reject_citekeys: set[str] = set()
        self.prompt_count = 0
        self.keys: list[dict] = []
        self.requests: list[tuple[str, str]] = []
        self.next_item = 0
        self.next_coll = 0
        self.lock = threading.Lock()


class Handler(http.server.BaseHTTPRequestHandler):
    state: MockState = None  # type: ignore[assignment]

    def log_message(self, fmt, *args):  # silence request logging
        pass

    def _send(self, code: int, obj=None, headers: dict[str, str] | None = None) -> None:
        body = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Zotero-Server-ID", self.state.server_id)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _path(self) -> str:
        return urllib.parse.urlparse(self.path).path.rstrip("/") or "/"

    def _check_sid(self) -> bool:
        sid = self.headers.get("Zotero-Server-ID")
        if sid is None:
            self._send(428, {"message": "Zotero-Server-ID required"})
            return False
        if sid != self.state.server_id:
            self._send(412, {"message": "Zotero-Server-ID mismatch"})
            return False
        return True

    def _check_key(self) -> bool:
        token = self.headers.get("Zotero-Write-Token")
        if token is not None and not (5 <= len(token) <= 32):
            self._send(400, {"message": "Write token must be 5-32 characters in length"})
            return False
        key = self.headers.get("Zotero-API-Key") or self.headers.get("Authorization", "")
        if key.lower().startswith("bearer "):
            key = key[7:]
        with self.state.lock:
            for k in self.state.keys:
                if k["key"] == key and not k["used"]:
                    if not k["remember"]:
                        k["used"] = True
                    return True
        self._send(401, {"message": "Unauthorized"}, {"WWW-Authenticate": 'Zotero-API-Key realm="Zotero Local API"'})
        return False

    def do_GET(self):  # noqa: N802
        st = self.state
        path = self._path()
        st.requests.append(("GET", path))
        if path == "/api":
            if not st.local_enabled:
                self._send(403, {"message": "Local API disabled"})
            else:
                self._send(200, {})
            return
        if path in ("/api/users/0/items", "/api/users/0/collections"):
            if not st.local_enabled:
                self._send(403, {"message": "Local API disabled"})
                return
            sid = self.headers.get("Zotero-Server-ID")
            if sid is not None and sid != st.server_id:
                self._send(412, {"message": "server id mismatch"})
                return
            if path.endswith("items"):
                self._send(
                    200,
                    [
                        {"key": it["key"], "version": it.get("version", 1), "data": it}
                        for it in st.items
                    ],
                )
            else:
                self._send(200, [{"key": c["key"], "version": 1, "data": c} for c in st.collections])
            return
        if path.startswith("/api/users/0/items/"):
            if not st.local_enabled:
                self._send(403, {"message": "Local API disabled"})
                return
            key = path.rsplit("/", 1)[-1]
            item = next((it for it in st.items if it.get("key") == key), None)
            if item is None:
                self._send(404, {"message": "not found"})
            else:
                self._send(
                    200, {"key": key, "version": item.get("version", 1), "data": item}
                )
            return
        self._send(404, {"message": "not found"})

    def do_DELETE(self):  # noqa: N802
        st = self.state
        path = self._path()
        st.requests.append(("DELETE", path))
        if path.startswith("/api/users/0/items/"):
            key = path.rsplit("/", 1)[-1]
            if not self._check_sid() or not self._check_key():
                return
            item = next((it for it in st.items if it.get("key") == key), None)
            if item is None:
                self._send(404, {"message": "not found"})
                return
            version = self.headers.get("If-Unmodified-Since-Version")
            if version is None:
                self._send(428, {"message": "If-Unmodified-Since-Version not provided"})
                return
            try:
                v = int(version)
            except ValueError:
                self._send(400, {"message": "Invalid If-Unmodified-Since-Version value"})
                return
            if int(item.get("version", 1)) > v:
                self._send(412, {"message": "Item has been modified since specified version"})
                return
            with st.lock:
                st.items.remove(item)
            self._send(204, None)
            return
        self._send(404, {"message": "not found"})

    def do_POST(self):  # noqa: N802
        st = self.state
        path = self._path()
        st.requests.append(("POST", path))
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode() or "{}")
        except Exception:
            self._send(400, {"message": "bad json"})
            return

        if path == "/api/local/authorize":
            if not self._check_sid():
                return
            if st.deny_auth:
                self._send(403, {"denied": True})
                return
            with st.lock:
                st.prompt_count += 1
                key = f"key{st.prompt_count:032d}"
                remember = st.remember
                st.keys.append({"key": key, "remember": remember, "used": False})
            self._send(200, {"key": key, "remember": remember})
            return

        if path == "/api/users/0/items":
            if not self._check_sid() or not self._check_key():
                return
            if not isinstance(body, list):
                self._send(400, {"message": "expected array"})
                return
            successful = {}
            failed = {}
            for i, item in enumerate(body):
                if item.get("key"):
                    key = item["key"]
                    existing = next((it for it in st.items if it.get("key") == key), None)
                    if existing is None:
                        failed[str(i)] = {"key": key, "code": 404, "message": "Item does not exist"}
                        continue
                    version = item.get("version")
                    if version is not None and int(version) != int(existing.get("version", 1)):
                        failed[str(i)] = {
                            "key": key,
                            "code": 412,
                            "message": "Item version mismatch",
                        }
                        continue
                    with st.lock:
                        merged = dict(existing)
                        merged.update({k: v for k, v in item.items() if k != "key"})
                        merged["key"] = key
                        merged["version"] = int(existing.get("version", 1)) + 1
                        idx = st.items.index(existing)
                        st.items[idx] = merged
                    successful[str(i)] = {"key": key, "version": merged["version"]}
                    continue
                ck = item.get("citationKey")
                if ck and (ck in st.reject_citekeys or any(ord(c) > 127 for c in str(ck))):
                    failed[str(i)] = {"key": "", "code": 400, "message": "Invalid citation key"}
                    continue
                with st.lock:
                    st.next_item += 1
                    ikey = f"ITEM{st.next_item:05d}"
                    d = dict(item)
                    d["key"] = ikey
                    d["version"] = 1
                    st.items.append(d)
                successful[str(i)] = {"key": ikey, "version": 1}
            self._send(200, {"successful": successful, "unchanged": {}, "failed": failed})
            return

        if path == "/api/users/0/collections":
            if not self._check_sid() or not self._check_key():
                return
            successful = {}
            failed = {}
            for i, item in enumerate(body):
                with st.lock:
                    st.next_coll += 1
                    ckey = f"COLL{st.next_coll:04d}"
                    d = dict(item)
                    d["key"] = ckey
                    st.collections.append(d)
                successful[str(i)] = {"key": ckey, "version": 1}
            self._send(200, {"successful": successful, "unchanged": {}, "failed": failed})
            return

        self._send(404, {"message": "not found"})


class MockServer:
    def __init__(self, state: MockState):
        self.state = state

        class H(Handler):
            pass

        H.state = state
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


FIXTURE_BIB = r"""
@string{cup = {Cambridge University Press}}

@collection{parent2020,
  editor        = {Doe, Jane and van der Berg, Jan},
  date          = {2020},
  title         = {Collected Works},
  publisher     = cup,
  location      = {Cambridge},
  ids           = {parentAlias},
}
@incollection{child2021,
  author        = {Smith, John and {World Health Organization}},
  title         = {A {Title} with \'Ecole \& more},
  crossref      = {parentAlias},
  pages         = {1--10},
  keywords      = {tag1, tag2},
}
@article{art2022,
  author        = {Plato},
  journal       = {Journal of Tests},
  year          = {2022},
  month         = mar,
  volume        = {3},
  number        = {2},
  pages         = {5--9},
  doi           = {https://doi.org/10.1234/ABC},
  url           = {example.org/paper},
  file          = {local.pdf},
}
@software{soft2023,
  author        = {Doe, Jane},
  title         = {My Tool},
  date          = {2023-05},
  version       = {1.2.3},
  publisher     = {Zenodo},
}
"""


class TestParsingAndMapping(unittest.TestCase):
    def test_fixture_parse_and_map(self):
        pairs, warnings = zw.items_from_bib(FIXTURE_BIB)
        self.assertEqual(warnings, [])
        by_key = {e.key: it for e, it in pairs}
        self.assertEqual(set(by_key), {"parent2020", "child2021", "art2022", "soft2023"})

        child = by_key["child2021"]
        self.assertEqual(child["itemType"], "bookSection")
        self.assertEqual(child["bookTitle"], "Collected Works")
        self.assertEqual(child["publisher"], "Cambridge University Press")
        self.assertEqual(child["place"], "Cambridge")
        self.assertEqual(child["date"], "2020")
        self.assertEqual(child["pages"], "1–10")
        self.assertEqual(child["citationKey"], "child2021")
        self.assertEqual(child["title"], "A Title with École & more")
        self.assertEqual([t["tag"] for t in child["tags"]], ["tag1", "tag2"])
        authors = [c for c in child["creators"] if c["creatorType"] == "author"]
        editors = [c for c in child["creators"] if c["creatorType"] == "editor"]
        self.assertEqual(
            authors,
            [
                {"creatorType": "author", "firstName": "John", "lastName": "Smith"},
                {"creatorType": "author", "name": "World Health Organization"},
            ],
        )
        self.assertEqual(
            editors,
            [
                {"creatorType": "editor", "firstName": "Jane", "lastName": "Doe"},
                {"creatorType": "editor", "firstName": "Jan", "lastName": "van der Berg"},
            ],
        )

        art = by_key["art2022"]
        self.assertEqual(art["itemType"], "journalArticle")
        self.assertEqual(art["publicationTitle"], "Journal of Tests")
        self.assertEqual(art["date"], "2022-03")
        self.assertEqual(art["issue"], "2")
        self.assertEqual(art["pages"], "5–9")
        self.assertEqual(art["DOI"], "10.1234/ABC")
        self.assertEqual(art["url"], "https://example.org/paper")
        self.assertNotIn("file", art)
        self.assertEqual(art["creators"], [{"creatorType": "author", "name": "Plato"}])

        soft = by_key["soft2023"]
        self.assertEqual(soft["itemType"], "computerProgram")
        self.assertEqual(soft["company"], "Zenodo")
        self.assertEqual(soft["versionNumber"], "1.2.3")
        self.assertEqual(soft["creators"], [{"creatorType": "programmer", "firstName": "Jane", "lastName": "Doe"}])

    def test_real_bib_validates(self):
        real_path = os.environ.get("ZOTERO_WATCHER_TEST_BIB", "").strip()
        if not real_path or not Path(real_path).exists():
            self.skipTest("set ZOTERO_WATCHER_TEST_BIB to a .bib file to run this test")
        pairs, warnings = zw.items_from_bib(Path(real_path).read_text(encoding="utf-8"))
        self.assertGreater(len(pairs), 10)
        for e, it in pairs:
            allowed_fields, allowed_creators = zw.SCHEMA[it["itemType"]]
            for k in it:
                if k in ("itemType", "creators", "tags"):
                    continue
                self.assertIn(k, allowed_fields, f"{e.key}: bad field {k} for {it['itemType']}")
            for c in it.get("creators", []):
                self.assertIn(c["creatorType"], allowed_creators, f"{e.key}: bad creator type")
            self.assertTrue(it.get("title"), f"{e.key}: empty title")
            for k, v in it.items():
                if isinstance(v, str):
                    self.assertNotIn("\\", v, f"{e.key}.{k} retains backslash: {v!r}")
                    self.assertNotIn("{", v, f"{e.key}.{k} retains brace: {v!r}")
        # crossref via ids alias (specific to the author's bibliography when set)
        nuen = next((it for e, it in pairs if e.key == "Nünlist2015"), None)
        if nuen is not None:
            self.assertEqual(nuen["bookTitle"], "Homer’s Iliad. The Basel Commentary. Prolegomena")
            self.assertEqual(nuen["date"], "2015")


class TestSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self.tmp.name)
        self.state_path = self.tmpdir / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def make_client(self, state):
        client = zw.ZoteroClient(state)
        return client

    def test_add_dedupe_by_state_and_library(self):
        st = MockState()
        st.items = [
            {"key": "OLD1", "itemType": "book", "citationKey": "a2", "title": "Old"},
            {"key": "OLD2", "itemType": "book", "DOI": "10.9999/dup", "title": "Dup"},
        ]
        bib = """
@book{a1, title = {New One}, author = {Author, One}}
@book{a2, title = {Already there}, author = {Author, Two}}
@book{a3, title = {Matches DOI}, doi = {10.9999/DUP}}
"""
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state)
            self.assertEqual(res.entries, 3)
            self.assertEqual(res.added, 1)
            self.assertEqual(res.present, 1)
            self.assertEqual(res.skipped_doi, 1)
            self.assertEqual(len(st.items), 3)
            added = [it for it in st.items if it.get("citationKey") == "a1"]
            self.assertEqual(len(added), 1)
            self.assertEqual(added[0]["itemType"], "book")
            self.assertEqual(st.prompt_count, 1)
            # state persisted
            data = json.loads(self.state_path.read_text())
            self.assertIn("a1", data["imported"])
            self.assertIn("a2", data["imported"])
            self.assertIn("a3", data["imported"])

            # second sync: nothing new, no extra prompts
            res2 = zw.sync_bib(bib, client, state)
            self.assertEqual(res2.added, 0)
            self.assertEqual(len(st.items), 3)
            self.assertEqual(st.prompt_count, 1)

    def test_stale_remembered_key_reauthorizes(self):
        st = MockState()
        st.remember = True
        bib = "@book{k1, title = {Book}, author = {A, B}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            state.data["api_key"] = "stale-key-not-known-to-server"
            state.data["remember"] = True
            state.save()
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state)
            self.assertEqual(res.added, 1)
            self.assertEqual(st.prompt_count, 1)
            self.assertEqual(len(st.items), 1)
            # the newly remembered key was saved
            saved = json.loads(self.state_path.read_text())
            self.assertTrue(saved["remember"])
            self.assertEqual(saved["api_key"], st.keys[0]["key"])

    def test_single_use_key_with_collection(self):
        st = MockState()
        st.remember = False
        bib = "@book{s1, title = {Single}, author = {A, B}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state, collection="Nova")
            self.assertEqual(res.added, 1)
            self.assertEqual(len(st.items), 1)
            self.assertEqual(len(st.collections), 1)
            self.assertEqual(st.collections[0]["name"], "Nova")
            self.assertEqual(st.items[0]["collections"], [st.collections[0]["key"]])
            # collection + item write each needed a single-use key
            self.assertEqual(st.prompt_count, 2)
            saved = json.loads(self.state_path.read_text())
            self.assertFalse(saved.get("remember"))
            self.assertNotIn("api_key", saved)
            # reusing the existing collection on a later sync does not recreate it
            bib2 = bib + "@book{s2, title = {Second}, author = {C, D}}\n"
            res2 = zw.sync_bib(bib2, client, state, collection="Nova")
            self.assertEqual(res2.added, 1)
            self.assertEqual(len(st.collections), 1)
            self.assertEqual(st.items[1]["collections"], [st.collections[0]["key"]])

    def test_present_item_is_added_to_collection(self):
        st = MockState()
        st.items = [
            {"key": "OLD1", "itemType": "book", "citationKey": "p1", "title": "Existing"}
        ]
        bib = "@book{p1, title = {Existing}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state, collection="Nova")
            self.assertEqual(res.present, 1)
            self.assertEqual(res.updated, 1)
            self.assertEqual(len(st.collections), 1)
            item = next(x for x in st.items if x["key"] == "OLD1")
            self.assertIn(st.collections[0]["key"], item.get("collections", []))

    def test_recreates_item_deleted_from_zotero(self):
        st = MockState()
        bib = "@book{gone1, title = {Gone}, author = {A, B}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state)
            self.assertEqual(res.added, 1)
            old_key = state.data["imported"]["gone1"]["itemKey"]

            # Emulate the item being deleted/trashed in Zotero.
            st.items = [it for it in st.items if it["key"] != old_key]
            res2 = zw.sync_bib(bib, client, state)
            self.assertEqual(res2.added, 1)
            self.assertEqual(res2.update_failed, 0)
            new_key = state.data["imported"]["gone1"]["itemKey"]
            self.assertNotEqual(new_key, old_key)
            self.assertEqual(len(st.items), 1)
            self.assertEqual(st.items[0]["key"], new_key)

    def test_recreates_missing_collection_membership_on_unchanged_entries(self):
        st = MockState()
        bib = "@book{coll1, title = {Coll}, author = {A, B}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state, collection="Nova")
            self.assertEqual(res.added, 1)
            old_coll = st.collections[0]["key"]
            item_key = state.data["imported"]["coll1"]["itemKey"]

            # Emulate deleting the Zotero collection: the active collection
            # list is empty, but the item still references the old (deleted) key.
            st.collections = []
            res2 = zw.sync_bib(bib, client, state, collection="Nova")
            self.assertEqual(res2.added, 0)
            self.assertEqual(res2.updated, 1)
            self.assertEqual(res2.update_failed, 0)
            self.assertEqual(len(st.collections), 1)
            new_coll = st.collections[0]["key"]
            self.assertNotEqual(new_coll, old_coll)
            item = next(x for x in st.items if x["key"] == item_key)
            self.assertIn(new_coll, item.get("collections", []))

    def test_citationkey_fallback_and_extra_dedupe(self):
        st = MockState()
        bib = "@book{Acu\xf1a2009, title = {Texto}, author = {Acu\xf1a, Ana}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state)
            self.assertEqual(res.added, 1)
            self.assertEqual(res.failed, 0)
            self.assertEqual(len(st.items), 1)
            item = st.items[0]
            self.assertNotIn("citationKey", item)
            self.assertEqual(item["extra"], "Citation Key: Acu\u00f1a2009")
            # fresh state: dedupe recognizes the key stored in Extra
            state_path2 = self.tmpdir / "state2.json"
            state2 = zw.State(state_path2)
            client2 = zw.ZoteroClient(state2, base_url=srv.base_url)
            res2 = zw.sync_bib(bib, client2, state2)
            self.assertEqual(res2.added, 0)
            self.assertEqual(res2.present, 1)
            self.assertEqual(len(st.items), 1)

    def test_local_api_disabled(self):
        st = MockState()
        st.local_enabled = False
        bib = "@book{x1, title = {X}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            with self.assertRaises(zw.LocalApiDisabled) as cm:
                zw.sync_bib(bib, client, state)
            self.assertIn("Allow other applications", str(cm.exception))

    def test_auth_denied(self):
        st = MockState()
        st.deny_auth = True
        bib = "@book{x1, title = {X}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            with self.assertRaises(zw.AuthDenied):
                zw.sync_bib(bib, client, state)
            self.assertEqual(st.items, [])

    def test_dry_run_makes_no_writes(self):
        st = MockState()
        bib = "@book{d1, title = {Dry}, author = {A, B}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state, dry_run=True)
            self.assertEqual(res.added, 0)
            self.assertEqual(st.items, [])
            self.assertEqual(st.prompt_count, 0)
            self.assertFalse(any(m == "POST" for m, _ in st.requests if _ == "/api/users/0/items"))
            self.assertFalse(self.state_path.exists())

    def test_attachment_creation_and_tags(self):
        st = MockState()
        root = self.tmpdir / "docs"
        (root / "sub").mkdir(parents=True)
        pdf = root / "sub" / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")
        other = self.tmpdir / "abs.epub"
        other.write_bytes(b"EPUB")
        bib = f"""
@book{{a1,
  title = {{With file}},
  author = {{Doe, Jane}},
  keywords = {{alpha, beta; gamma}},
  file = {{sub/paper.pdf}},
}}
@book{{a2,
  title = {{Absolute file}},
  file = {{{other}}},
}}
"""
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state, attachments_root=root)
            self.assertEqual(res.added, 2)
            self.assertEqual(res.attachments, 2)
            self.assertEqual(res.attachments_failed, 0)
            self.assertEqual(res.attachments_missing, 0)

            regular = {it["citationKey"]: it for it in st.items if it["itemType"] != "attachment"}
            atts = [it for it in st.items if it["itemType"] == "attachment"]
            self.assertEqual(len(atts), 2)

            self.assertEqual(
                [t["tag"] for t in regular["a1"]["tags"]], ["alpha", "beta", "gamma"]
            )
            att1 = next(a for a in atts if a["parentItem"] == regular["a1"]["key"])
            self.assertEqual(att1["linkMode"], "linked_file")
            self.assertEqual(att1["path"], str(pdf.resolve()))
            self.assertEqual(att1["contentType"], "application/pdf")
            self.assertEqual(att1["title"], "paper.pdf")
            # key order sent to Zotero must have linkMode before path
            self.assertLess(list(att1).index("linkMode"), list(att1).index("path"))

            att2 = next(a for a in atts if a["parentItem"] == regular["a2"]["key"])
            self.assertEqual(att2["path"], str(other.resolve()))
            self.assertEqual(att2["contentType"], "application/epub+zip")

            saved = json.loads(self.state_path.read_text())
            self.assertEqual(len(saved["imported"]["a1"]["attachments"]), 1)
            self.assertEqual(len(saved["imported"]["a2"]["attachments"]), 1)

            # second sync adds nothing and creates no duplicate attachments
            res2 = zw.sync_bib(bib, client, state, attachments_root=root)
            self.assertEqual(res2.added, 0)
            self.assertEqual(res2.attachments, 0)
            self.assertEqual(len([it for it in st.items if it["itemType"] == "attachment"]), 2)

    def test_attachment_missing_file_and_disabled(self):
        st = MockState()
        bib = "@book{m1, title = {Missing file}, file = {nope.pdf}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib, client, state, attachments_root=self.tmpdir)
            self.assertEqual(res.added, 1)
            self.assertEqual(res.attachments, 0)
            self.assertEqual(res.attachments_missing, 1)
            self.assertEqual(
                [it for it in st.items if it["itemType"] == "attachment"], []
            )

        st2 = MockState()
        root2 = self.tmpdir / "docs2"
        root2.mkdir()
        (root2 / "f.pdf").write_bytes(b"%PDF")
        bib2 = "@book{m2, title = {Existing file}, file = {f.pdf}}\n"
        with MockServer(st2) as srv:
            state2 = zw.State(self.tmpdir / "state2.json")
            client2 = zw.ZoteroClient(state2, base_url=srv.base_url)
            res2 = zw.sync_bib(
                bib2, client2, state2, attachments_root=root2, link_files=False
            )
            self.assertEqual(res2.added, 1)
            self.assertEqual(res2.attachments, 0)
            self.assertEqual(
                [it for it in st2.items if it["itemType"] == "attachment"], []
            )

    def test_file_field_parsing(self):
        self.assertEqual(
            zw.parse_file_field("Full Text:sub/paper.pdf:application/pdf;other.epub"),
            [
                ("Full Text", "sub/paper.pdf", "application/pdf"),
                ("", "other.epub", ""),
            ],
        )
        self.assertEqual(zw.parse_file_field("just/a/path.pdf"), [("", "just/a/path.pdf", "")])
        self.assertEqual(zw.parse_file_field(""), [])

    def test_notification_on_import(self):
        from unittest import mock

        st = MockState()
        bib = "@book{n1, title = {Notify Me}, author = {A, B}}\n"
        saved = {k: os.environ.get(k) for k in ("ZOTERO_WATCHER_NOTIFY", "HYPRLAND_INSTANCE_SIGNATURE")}
        try:
            with MockServer(st) as srv:
                state = zw.State(self.state_path)
                client = zw.ZoteroClient(state, base_url=srv.base_url)
                calls = []
                os.environ["ZOTERO_WATCHER_NOTIFY"] = "hypr"
                os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = "test"
                with (
                    mock.patch.object(zw.shutil, "which", return_value="/bin/hyprctl"),
                    mock.patch.object(
                        zw.subprocess, "run", side_effect=lambda cmd, **kw: calls.append(cmd)
                    ),
                ):
                    res = zw.sync_bib(bib, client, state)
                self.assertEqual(res.added, 1)
                self.assertEqual(len(calls), 1)
                cmd = calls[0]
                self.assertEqual(cmd[:3], ["hyprctl", "notify", "5"])
                self.assertEqual(cmd[3], "5000")
                self.assertEqual(cmd[4], "rgb(89b482)")
                self.assertIn("imported 1 new entry", cmd[5])
                self.assertIn("Notify Me", cmd[5])
                # disabled by default: no extra calls
                calls.clear()
                with mock.patch.object(
                    zw.subprocess, "run", side_effect=lambda cmd, **kw: calls.append(cmd)
                ):
                    os.environ.pop("ZOTERO_WATCHER_NOTIFY", None)
                    zw.send_notification("should", "not", "info")
                self.assertEqual(calls, [])
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_update_entry_on_bib_change(self):
        st = MockState()
        root = self.tmpdir / "docs"
        root.mkdir()
        (root / "a.pdf").write_bytes(b"%PDF")
        (root / "b.pdf").write_bytes(b"%PDF")
        bib1 = """
@article{chg1,
  title = {Old Title},
  author = {Doe, Jane},
  journal = {Journal A},
  year = {2020},
  volume = {1},
  publisher = {Publisher X},
  keywords = {alpha, beta},
  file = {a.pdf},
}
"""
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib1, client, state, attachments_root=root)
            self.assertEqual(res.added, 1)
            self.assertEqual(res.attachments, 1)
            item_key = json.loads(self.state_path.read_text())["imported"]["chg1"]["itemKey"]
            self.assertEqual(len([x for x in st.items if x["itemType"] == "attachment"]), 1)
            bib2 = """
@article{chg1,
  title = {New Title},
  author = {Doe, Jane},
  journal = {Journal A},
  year = {2020},
  volume = {2},
  file = {b.pdf},
}
"""
            res2 = zw.sync_bib(bib2, client, state, attachments_root=root)
            self.assertEqual(res2.added, 0)
            self.assertEqual(res2.updated, 1)
            self.assertEqual(res2.update_failed, 0)
            item = next(x for x in st.items if x["key"] == item_key)
            self.assertEqual(item["title"], "New Title")
            self.assertEqual(item["volume"], "2")
            self.assertEqual(item.get("publisher"), "")
            self.assertEqual(item.get("tags"), [])
            atts = [x for x in st.items if x["itemType"] == "attachment" and x.get("parentItem") == item_key]
            self.assertEqual(len(atts), 1)
            self.assertEqual(atts[0]["path"], str((root / "b.pdf").resolve()))
            self.assertEqual(atts[0]["title"], "b.pdf")
            saved = json.loads(self.state_path.read_text())
            self.assertEqual(len(saved["imported"]["chg1"]["attachments"]), 1)
            self.assertTrue(saved["imported"]["chg1"]["snapshot"])
            # unchanged third sync does nothing
            res3 = zw.sync_bib(bib2, client, state, attachments_root=root)
            self.assertEqual(res3.updated, 0)
            self.assertEqual(res3.attachments, 0)
            self.assertEqual(res3.added, 0)

    def test_remove_deleted_entry_and_no_remove(self):
        st = MockState()
        root = self.tmpdir / "docs"
        root.mkdir()
        (root / "k2.pdf").write_bytes(b"%PDF")
        bib_both = """
@book{k1, title = {Keep Me}, author = {A, B}}
@book{k2, title = {Remove Me}, author = {C, D}, file = {k2.pdf}}
"""
        bib_only_k1 = "@book{k1, title = {Keep Me}, author = {A, B}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib_both, client, state, attachments_root=root)
            self.assertEqual(res.added, 2)
            self.assertEqual(len(st.items), 3)  # 2 items + 1 attachment
            # removal disabled: nothing deleted
            res_no = zw.sync_bib(bib_only_k1, client, state, remove_missing=False)
            self.assertEqual(res_no.removed, 0)
            self.assertEqual(len([x for x in st.items if x["itemType"] != "attachment"]), 2)
            # removal enabled: k2 and its attachment deleted
            res2 = zw.sync_bib(bib_only_k1, client, state)
            self.assertEqual(res2.removed, 1)
            self.assertEqual(res2.remove_failed, 0)
            remaining = [x for x in st.items if x["itemType"] != "attachment"]
            self.assertEqual([x.get("citationKey") for x in remaining], ["k1"])
            self.assertEqual([x for x in st.items if x["itemType"] == "attachment"], [])
            saved = json.loads(self.state_path.read_text())
            self.assertIn("k1", saved["imported"])
            self.assertNotIn("k2", saved["imported"])

    def test_mass_delete_safety(self):
        st = MockState()
        entries = "".join(
            f"@book{{m{i:02d}, title = {{Book {i}}}, author = {{A, B}}}}\n" for i in range(12)
        )
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(entries, client, state)
            self.assertEqual(res.added, 12)
            one = "@book{m00, title = {Book 0}, author = {A, B}}\n"
            res_blocked = zw.sync_bib(one, client, state)
            self.assertEqual(res_blocked.removed, 0)
            self.assertEqual(len(st.items), 12)
            res_forced = zw.sync_bib(one, client, state, allow_mass_delete=True)
            self.assertEqual(res_forced.removed, 11)
            self.assertEqual(len(st.items), 1)

    def test_rename_via_doi(self):
        st = MockState()
        bib_old = "@book{oldkey, title = {Old}, doi = {10.1234/ren}}\n"
        bib_new = "@book{newkey, title = {New}, doi = {10.1234/ren}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            res = zw.sync_bib(bib_old, client, state)
            self.assertEqual(res.added, 1)
            res2 = zw.sync_bib(bib_new, client, state)
            self.assertEqual(res2.removed, 1)
            self.assertEqual(res2.added, 1)
            self.assertEqual(len(st.items), 1)
            self.assertEqual(st.items[0]["citationKey"], "newkey")
            self.assertEqual(st.items[0]["title"], "New")
            saved = json.loads(self.state_path.read_text())
            self.assertEqual(set(saved["imported"]), {"newkey"})

    def test_empty_bib_does_not_delete(self):
        st = MockState()
        bib = "@book{e1, title = {Stay}}\n"
        with MockServer(st) as srv:
            state = zw.State(self.state_path)
            client = zw.ZoteroClient(state, base_url=srv.base_url)
            self.assertEqual(zw.sync_bib(bib, client, state).added, 1)
            res = zw.sync_bib("", client, state)
            self.assertEqual(res.entries, 0)
            self.assertEqual(res.removed, 0)
            self.assertEqual(len(st.items), 1)
            res2 = zw.sync_bib("% only a comment\n", client, state)
            self.assertEqual(res2.removed, 0)
            self.assertEqual(len(st.items), 1)

    def test_watch_mode(self):
        st = MockState()
        bib_path = self.tmpdir / "watch.bib"
        bib_path.write_text("@book{w1, title = {First}, author = {A, B}}\n", encoding="utf-8")
        with MockServer(st) as srv:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT),
                    str(bib_path),
                    "--base-url",
                    srv.base_url,
                    "--state-file",
                    str(self.state_path),
                    "--interval",
                    "0.1",
                    "--retry-interval",
                    "0.3",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.time() + 8
                while time.time() < deadline and len(st.items) < 1:
                    time.sleep(0.1)
                self.assertEqual(len(st.items), 1, "watcher did not import initial entry")
                # touch the file with a new entry
                with bib_path.open("a", encoding="utf-8") as fh:
                    fh.write("@book{w2, title = {Second}, author = {C, D}}\n")
                deadline = time.time() + 8
                while time.time() < deadline and len(st.items) < 2:
                    time.sleep(0.1)
                self.assertEqual(len(st.items), 2, "watcher did not pick up appended entry")
                # no duplicate import of the unchanged file
                time.sleep(0.5)
                self.assertEqual(len(st.items), 2)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
        self.assertIn(proc.returncode, (0, -15, 143))


class TestConfig(unittest.TestCase):
    ENV_KEYS = (
        "ZOTERO_WATCHER_BIB",
        "ZOTERO_WATCHER_ATTACHMENTS_ROOT",
        "ZOTERO_WATCHER_COLLECTION",
        "ZOTERO_WATCHER_STATE_FILE",
        "ZOTERO_WATCHER_BASE_URL",
    )

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in self.ENV_KEYS}
        for k in self.ENV_KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_env_defaults_and_cli_precedence(self):
        self.assertIsNone(zw.parse_args([]).file)
        self.assertIsNone(zw.parse_args([]).attachments_root)
        os.environ["ZOTERO_WATCHER_BIB"] = "/tmp/bib.bib"
        os.environ["ZOTERO_WATCHER_ATTACHMENTS_ROOT"] = "/tmp/docs"
        os.environ["ZOTERO_WATCHER_COLLECTION"] = "Papers"
        os.environ["ZOTERO_WATCHER_STATE_FILE"] = "/tmp/state.json"
        os.environ["ZOTERO_WATCHER_BASE_URL"] = "http://127.0.0.1:9999"
        args = zw.parse_args([])
        self.assertEqual(args.file, "/tmp/bib.bib")
        self.assertEqual(args.attachments_root, "/tmp/docs")
        self.assertEqual(args.collection, "Papers")
        self.assertEqual(args.state_file, "/tmp/state.json")
        self.assertEqual(args.base_url, "http://127.0.0.1:9999")
        # CLI overrides env
        args = zw.parse_args(
            ["/other/bib.bib", "--attachments-root", "/other/docs", "--collection", "X"]
        )
        self.assertEqual(args.file, "/other/bib.bib")
        self.assertEqual(args.attachments_root, "/other/docs")
        self.assertEqual(args.collection, "X")

    def test_missing_bib_exits_with_error(self):
        self.assertEqual(zw.main(["--once", "--dry-run"]), 2)

    def test_relative_attachment_without_root_is_missing(self):
        entries, _ = zw.parse_bib("@book{k, title = {T}, file = {sub/a.pdf}}")
        atts, missing = zw.resolve_attachments(entries[0], None)
        self.assertEqual(atts, [])
        self.assertEqual(missing, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
