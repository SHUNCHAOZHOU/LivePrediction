"""Export the public dashboard and continuously publish snapshots for GitHub Pages."""

import argparse
import base64
import hashlib
import html
import json
import logging
import re
import signal
import subprocess
import threading
from pathlib import Path
from urllib.parse import urlparse

from .market import now_ms
from .public import public_snapshot
from .service import worker_lock
from .store import Store


LOG = logging.getLogger(__name__)


def export_site(output, data_url):
    url = urlparse(data_url)
    if url.scheme != "https" or url.hostname != "raw.githubusercontent.com" or url.username:
        raise ValueError("Use the HTTPS raw.githubusercontent.com snapshot URL")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
    source = source.replace("<head>", '<head>\n  <meta name="prediction-data-url" content="'
                            + html.escape(data_url, quote=True) + '">', 1)
    (output / "index.html").write_text(source, encoding="utf-8")
    (output / ".nojekyll").write_text("", encoding="utf-8")


def github(gh_bin, endpoint, *, method="GET", body=None):
    command = [gh_bin, "api", "--hostname", "github.com", "--method", method, endpoint]
    if body is not None:
        command.extend(["--input", "-"])
    result = subprocess.run(command, input=json.dumps(body) if body is not None else None,
                            capture_output=True, text=True, timeout=45)
    if result.returncode:
        raise RuntimeError(f"GitHub API request failed ({method} {endpoint}); check gh auth status and repository permissions")
    return json.loads(result.stdout) if result.stdout.strip() else None


class PagesPublisher:
    def __init__(self, store, data_dir, repo, gh_bin="gh"):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Repository must use owner/name format")
        self.store, self.repo, self.gh_bin = store, repo, gh_bin
        self.state_path = Path(data_dir) / "pages-publisher.json"
        self.last_hash = None
        self.last_uploaded_ms = 0
        if self.state_path.exists():
            state = json.loads(self.state_path.read_text())
            if state.get("repo") == repo:
                self.last_hash = state.get("content_hash")
                self.last_uploaded_ms = state.get("uploaded_ms", 0)

    def sync(self, force=False):
        snapshot = public_snapshot(self.store)
        semantic = {"stats": snapshot["stats"], "predictions": snapshot["predictions"]}
        content_hash = hashlib.sha256(json.dumps(semantic, sort_keys=True).encode()).hexdigest()
        current = now_ms()
        if not force and content_hash == self.last_hash and current - self.last_uploaded_ms < 300_000:
            return False
        # The data branch is separate so updates do not rebuild the Pages website.
        endpoint = f"repos/{self.repo}/contents/snapshot.json"
        existing = github(self.gh_bin, endpoint + "?ref=live-data")
        content = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        github(self.gh_bin, endpoint, method="PUT", body={
            "message": "Update public prediction snapshot", "branch": "live-data",
            "sha": existing["sha"], "content": base64.b64encode(content.encode()).decode(),
        })
        self.last_hash, self.last_uploaded_ms = content_hash, current
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"repo": self.repo, "content_hash": content_hash,
                                        "uploaded_ms": current}), encoding="utf-8")
        temporary.replace(self.state_path)
        LOG.info("Published prediction snapshot to %s/live-data", self.repo)
        return True

    def run(self, stop):
        # Separate lock from the prediction worker: publishing cannot stall predictions.
        with worker_lock(self.state_path.parent / "pages-publisher-lock"):
            while not stop.is_set():
                try:
                    self.sync()
                except Exception as exc:
                    LOG.error("Snapshot sync will retry: %s", exc)
                stop.wait(10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export")
    export.add_argument("--output", default="docs")
    export.add_argument("--data-url", required=True)
    sync = commands.add_parser("sync")
    sync.add_argument("--repo", required=True)
    sync.add_argument("--gh-bin", default="gh")
    sync.add_argument("--data-dir", default="data")
    sync.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.command == "export":
        export_site(args.output, args.data_url)
        print(f"Pages files ready in {args.output}")
        return
    data_dir = Path(args.data_dir).resolve()
    publisher = PagesPublisher(Store(data_dir / "predictions.sqlite3"), data_dir, args.repo, args.gh_bin)
    if args.once:
        publisher.sync(force=True)
        return
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    publisher.run(stop)


if __name__ == "__main__":
    main()
