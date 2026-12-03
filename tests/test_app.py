import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))
TEMP = tempfile.TemporaryDirectory()
DOWNLOAD_ROOT = Path(TEMP.name) / "cinder"
DOWNLOAD_ROOT.mkdir()
os.environ.update(
    BRIDGE_API_KEY="x" * 32,
    PROWLARR_API_KEY="prowlarr-key",
    SABNZBD_API_KEY="sab-key",
    DOWNLOAD_ROOT=str(DOWNLOAD_ROOT),
    STATE_FILE=str(Path(TEMP.name) / "state.json"),
)
spec = importlib.util.spec_from_file_location("bridge", ROOT / "app.py")
app = importlib.util.module_from_spec(spec)
class StartupResponse:
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, limit): return json.dumps({"config": {"categories": [{"name": "cinder", "dir": "."}]}, "status": {"completedir": "/downloads"}}).encode()
with patch("urllib.request.urlopen", return_value=StartupResponse()):
    spec.loader.exec_module(app)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        app.search_cache = app.ExpiringCache()
        app.jobs.clear()
        DOWNLOAD_ROOT.mkdir(parents=True, exist_ok=True)
        app.DOWNLOAD_ROOT = DOWNLOAD_ROOT.resolve()
        app.STATE_FILE.unlink(missing_ok=True)

    def test_usenet_media_search_filters_torrents_and_categories(self):
        releases = [
            {"guid": "one", "indexerId": 1, "protocol": "usenet", "title": "Example EPUB", "downloadUrl": "http://prowlarr/nzb/one", "categories": [{"id": 7020}], "size": 1234},
            {"guid": "two", "indexerId": 1, "protocol": "torrent", "title": "Torrent", "downloadUrl": "http://prowlarr/torrent", "categories": [{"id": 7020}]},
            {"guid": "three", "indexerId": 1, "protocol": "usenet", "title": "Wrong category", "downloadUrl": "http://prowlarr/nzb/three", "categories": [{"id": 2000}]},
        ]
        with patch.object(app, "prowlarr", return_value=releases):
            items = app.search_releases("example", 1, "ebook")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["contentType"], "ebook")
        self.assertEqual(items[0]["format"], "epub")
        self.assertEqual(items[0]["formatLabel"], "EPUB")
        self.assertNotIn("downloadUrl", items[0])
        self.assertNotIn("apikey", json.dumps(items).lower())

    def test_multiple_prowlarr_indexers_are_supported_without_alt_hub_assumptions(self):
        captured = []
        releases = [
            {"guid": "source-a", "indexerId": 7, "protocol": "usenet", "indexer": "Indexer A", "title": "Book A EPUB", "downloadUrl": "http://prowlarr/7/download?guid=a", "categories": [{"id": 7020}]},
            {"guid": "source-b", "indexerId": 23, "protocol": "usenet", "indexer": "Another Newznab", "title": "Book B EPUB", "downloadUrl": "http://prowlarr/23/download?guid=b", "categories": [{"id": 7020}]},
            {"guid": "source-c", "indexerId": 99, "protocol": "usenet", "indexer": "Third Indexer", "title": "Book C EPUB", "downloadUrl": "http://prowlarr/99/download?guid=c", "categories": [{"id": 7020}]},
        ]
        def fake_search(endpoint, params=None, timeout=30):
            captured.append((endpoint, params))
            return releases
        with patch.object(app, "prowlarr", side_effect=fake_search):
            items = app.search_releases("book", 1, "ebook")
        self.assertEqual(len(items), 3)
        self.assertEqual([item["source"] for item in items], ["Indexer A", "Another Newznab", "Third Indexer"])
        self.assertNotIn("indexerIds", captured[0][1])
        self.assertEqual(captured[0][0], "/api/v1/search")
        self.assertNotIn("indexer.example", app.__file__)

    def test_all_supported_categories(self):
        rows = [
            (3030, "Example M4B", "audiobook"),
            (7020, "Example EPUB", "ebook"),
            (7010, "Example Magazine", "magazine"),
            (7030, "Western Comic", "comic"),
            (7030, "Example Manhwa", "manga"),
        ]
        for category, title, expected in rows:
            row = {"guid": title, "indexerId": 1, "protocol": "usenet", "title": title, "downloadUrl": "http://prowlarr/nzb", "categories": [{"id": category}]}
            self.assertEqual(app.map_release(row, expected)["contentType"], expected)

    def test_queue_completion_and_safe_file_download(self):
        record = {"guid": "one", "indexerId": 1, "title": "Example", "downloadUrl": "http://prowlarr/nzb/one", "kind": "ebook", "size": 12}
        key = "a" * 40
        with app.state_lock:
            state = app.load_state()
            state["releases"][key] = record
            app.save_state(state)
        folder = DOWNLOAD_ROOT / ("Cinder-" + key)
        folder.mkdir()
        (folder / "book.epub").write_bytes(b"epub-data")
        (folder / "notes.txt").write_text("not exposed")
        calls = []

        def sab_mock(params, timeout=30):
            calls.append(params)
            if params["mode"] == "addurl":
                self.assertEqual(params["name"], record["downloadUrl"])
                self.assertEqual(params["cat"], "cinder")
                self.assertEqual(params["nzbname"], "Cinder-" + key)
                return {"status": True, "nzo_ids": ["SABnzbd_nzo_test"]}
            if params["mode"] == "history" and "nzo_ids" in params:
                return {"history": {"slots": [{"nzo_id": "SABnzbd_nzo_test", "name": "Cinder-" + key, "category": "cinder", "status": "Completed", "storage": str(folder)}]}}
            return {params["mode"]: {"slots": []}}

        with patch.object(app, "sab", side_effect=sab_mock):
            queued = app.grab_and_queue(key)
            self.assertEqual(queued["status"], "ready")
            app.track_job(queued["id"])
            status = app.job_status(queued["id"])
        self.assertEqual(status["status"], "ready")
        self.assertEqual(status["fileName"], "book.epub")
        token = status["url"].rsplit("/", 1)[-1]
        record = app.validate_download(token)
        self.assertEqual(record["path"].read_bytes(), b"epub-data")
        self.assertNotIn("apikey", json.dumps(status).lower())

    def test_audiobook_tracks_have_natural_order(self):
        folder = DOWNLOAD_ROOT / "audio"
        folder.mkdir()
        for name in ("Track 10.mp3", "Track 2.mp3", "Track 1.mp3", "cover.jpg"):
            (folder / name).write_bytes(b"audio")
        files = app.collect_files(folder, "audiobook")
        self.assertEqual([item["name"] for item in files], ["Track 1.mp3", "Track 2.mp3", "Track 10.mp3"])

    def test_rejects_traversal_symlinks_and_other_categories(self):
        outside = Path(TEMP.name) / "secret.epub"
        outside.write_bytes(b"secret")
        with self.assertRaises(app.BridgeError):
            app.collect_files(DOWNLOAD_ROOT, "ebook")
        folder = DOWNLOAD_ROOT / "job"
        folder.mkdir(exist_ok=True)
        (folder / "linked.epub").symlink_to(outside)
        with self.assertRaises(app.BridgeError):
            app.collect_files(folder, "ebook")
        with self.assertRaises(app.BridgeError):
            app.normalize_storage({"name": "Cinder-" + "a" * 40, "category": "movies", "storage": str(folder)}, "unknown")

    def test_file_selection_and_actual_format(self):
        files = [
            {"path": "collection.zip", "format": "zip"},
            {"path": "actual-book.epub", "format": "epub"},
        ]
        self.assertEqual(app.choose_file_index(files, "ebook"), 1)
        self.assertEqual(app.choose_file_index(files, "ebook", 0), 0)
        with self.assertRaises(ValueError):
            app.choose_file_index(files, "ebook", 4)
        job = {"files": [{"name": "actual-book.epub", "format": "epub", "size": 42}], "kind": "ebook", "selectedFile": 0}
        self.assertEqual(app.selected_job_index(job), 0)

    def test_cleanup_only_deletes_owned_completed_job(self):
        key = "a" * 40
        folder = DOWNLOAD_ROOT / ("Cinder-" + key)
        folder.mkdir()
        (folder / "book.epub").write_bytes(b"epub")
        app.jobs["b" * 32] = {"id": "b" * 32, "releaseKey": key, "kind": "ebook", "status": "ready", "folder": str(folder)}
        self.assertTrue(app.cleanup_job("b" * 32, "test"))
        self.assertFalse(folder.exists())
        self.assertEqual(app.jobs["b" * 32]["status"], "deleted")

    def test_cleanup_refuses_unrelated_or_unfinished_paths(self):
        unrelated = DOWNLOAD_ROOT / "other-user"
        unrelated.mkdir()
        (unrelated / "keep.epub").write_bytes(b"keep")
        app.jobs["c" * 32] = {"id": "c" * 32, "releaseKey": "a" * 40, "kind": "ebook", "status": "ready", "folder": str(unrelated)}
        with self.assertRaises(app.BridgeError):
            app.cleanup_job("c" * 32, "test")
        self.assertTrue((unrelated / "keep.epub").exists())
        app.jobs["c" * 32] = {"id": "c" * 32, "releaseKey": "a" * 40, "kind": "ebook", "status": "downloading", "folder": str(unrelated)}
        self.assertFalse(app.cleanup_job("c" * 32, "test"))
        self.assertTrue((unrelated / "keep.epub").exists())

    def test_retention_is_opt_in(self):
        with patch.object(app, "CLEANUP_AFTER_DAYS", 0), patch.object(app, "cleanup_job") as cleanup:
            app.cleanup_expired_jobs()
            cleanup.assert_not_called()

    def test_download_root_is_discovered_from_sabnzbd_category(self):
        def sab_mock(params, timeout=30):
            if params["mode"] == "get_config":
                return {"config": {"categories": [{"name": "cinder", "dir": "cinder"}]}}
            return {"status": {"completedir": "/downloads/complete"}}
        with patch.object(app, "sab", side_effect=sab_mock):
            self.assertEqual(app.configured_download_root(), Path("/downloads/complete/cinder"))
        def sab_fallback(params, timeout=30):
            if params["mode"] == "get_config":
                return {"config": {"categories": []}}
            return {"status": {"completedir": "/downloads/complete"}}
        with patch.object(app, "sab", side_effect=sab_fallback):
            self.assertEqual(app.configured_download_root(), Path("/downloads/complete/cinder"))

    def test_configuration_is_required(self):
        with patch.object(app, "BRIDGE_API_KEY", "short"):
            with self.assertRaises(app.BridgeError):
                app.require_bridge_config()


if __name__ == "__main__":
    unittest.main()
