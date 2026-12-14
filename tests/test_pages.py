import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from liveprediction.pages import PagesPublisher, export_site
from liveprediction.public import public_snapshot
from liveprediction.store import Store
from test_workflow import FORECAST, START


class PublicPagesTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.directory.name) / "predictions.sqlite3")

    def tearDown(self):
        self.directory.cleanup()

    def test_public_snapshot_hides_future_answers_and_internal_details(self):
        self.store.create("ready", START, "https://data-api.binance.vision", "PRIVATE_MODEL", "PRIVATE_PROMPT")
        with patch("liveprediction.store.now_ms", return_value=START - 10_000):
            self.store.prepare("ready", FORECAST, START, {"input_tokens": 9999}, 1)
        self.store.create("failed", None, "https://data-api.binance.vision", "PRIVATE_MODEL", "PRIVATE_PROMPT")
        self.store.fail("failed", "Private diagnostic /home/user/secret-file")
        snapshot = public_snapshot(self.store)
        serialized = json.dumps(snapshot)
        for private in ["PRIVATE_MODEL", "PRIVATE_PROMPT", "input_tokens", "secret-file", FORECAST["summary"]]:
            self.assertNotIn(private, serialized)
        self.assertIsNone(next(r for r in snapshot["predictions"] if r["id"] == "ready")["forecast"])
        with patch("liveprediction.store.now_ms", return_value=START):
            self.store.activate_ready()
        rows = public_snapshot(self.store)["predictions"]
        self.assertEqual(next(r for r in rows if r["id"] == "ready")["forecast"], FORECAST)

    def test_sync_deduplicates_changes_and_retries_failed_writes(self):
        publisher = PagesPublisher(self.store, self.directory.name, "owner/repo")
        current = START
        with patch("liveprediction.pages.now_ms", side_effect=lambda: current), \
             patch("liveprediction.pages.github", side_effect=[{"sha": "old"}, {"commit": "new"}]) as api:
            self.assertTrue(publisher.sync())
            self.assertFalse(publisher.sync())
            body = api.call_args.kwargs["body"]
            self.assertEqual(body["branch"], "live-data")
            uploaded = json.loads(base64.b64decode(body["content"]))
            self.assertEqual(uploaded["stats"]["total"], 0)
            self.assertEqual(api.call_count, 2)
        saved = publisher.state_path.read_text()
        current += 300_000
        with patch("liveprediction.pages.now_ms", return_value=current), \
             patch("liveprediction.pages.github", side_effect=[{"sha": "old"}, RuntimeError("offline")]):
            with self.assertRaises(RuntimeError):
                publisher.sync()
        self.assertEqual(publisher.state_path.read_text(), saved)
        with patch("liveprediction.pages.now_ms", return_value=current), \
             patch("liveprediction.pages.github", side_effect=[{"sha": "old"}, {"commit": "new"}]):
            self.assertTrue(publisher.sync())

    def test_static_export_uses_public_data_url_without_embedded_predictions(self):
        output = Path(self.directory.name) / "docs"
        export_site(output, "https://raw.githubusercontent.com/owner/repo/live-data/snapshot.json")
        page = (output / "index.html").read_text()
        self.assertIn('name="prediction-data-url"', page)
        self.assertIn("https://raw.githubusercontent.com/owner/repo/live-data/snapshot.json", page)
        self.assertNotIn(FORECAST["summary"], page)
        self.assertTrue((output / ".nojekyll").exists())
        with self.assertRaises(ValueError):
            export_site(output, "http://127.0.0.1:8765/api/predictions")


if __name__ == "__main__":
    unittest.main()
