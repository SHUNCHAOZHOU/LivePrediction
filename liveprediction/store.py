import json
import math
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from .market import now_ms, positive_price
from .timing import DEADLINE_MARGIN_MS, HORIZON_MS, HORIZON_MINUTES, INTERVAL_MS


SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
    id TEXT PRIMARY KEY,
    slot_ms INTEGER UNIQUE,
    created_ms INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('researching','ready','pending','settled','failed')),
    symbol TEXT NOT NULL DEFAULT 'BTCUSDT',
    source TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    prepared_ms INTEGER,
    issued_ms INTEGER,
    start_ms INTEGER,
    due_ms INTEGER,
    forecast_json TEXT,
    usage_json TEXT,
    duration_seconds REAL,
    start_price TEXT,
    end_price TEXT,
    start_candle_json TEXT,
    end_candle_json TEXT,
    actual_direction TEXT,
    correct INTEGER,
    return_pct REAL,
    settled_ms INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS pending_due ON predictions(status, due_ms);
CREATE TRIGGER IF NOT EXISTS immutable_forecast
BEFORE UPDATE OF forecast_json, prepared_ms, start_ms, due_ms, model, prompt_version, source, symbol
ON predictions
WHEN OLD.forecast_json IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'Published forecasts are immutable');
END;
CREATE TRIGGER IF NOT EXISTS immutable_publication_time
BEFORE UPDATE OF issued_ms ON predictions WHEN OLD.issued_ms IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'Publication time is immutable');
END;
CREATE TRIGGER IF NOT EXISTS immutable_outcome
BEFORE UPDATE ON predictions WHEN OLD.status = 'settled'
BEGIN
    SELECT RAISE(ABORT, 'Settled results are immutable');
END;
"""


class Store:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, run_id, slot_ms, source, model, prompt_version):
        with self.connect() as db:
            result = db.execute(
                "INSERT OR IGNORE INTO predictions "
                "(id,slot_ms,created_ms,status,source,model,prompt_version,start_ms,due_ms) "
                "VALUES (?,?,?,'researching',?,?,?,?,?)",
                (run_id, slot_ms, now_ms(), source, model, prompt_version,
                 slot_ms, slot_ms + HORIZON_MS if slot_ms is not None else None),
            )
            return result.rowcount == 1

    def prepare(self, run_id, forecast, start_ms, usage, duration_seconds):
        prepared = now_ms()
        if start_ms % INTERVAL_MS:
            raise ValueError("Prediction window must begin at a ten-minute clock boundary")
        if start_ms - DEADLINE_MARGIN_MS <= prepared:
            raise ValueError("Missed prediction submission deadline")
        with self.connect() as db:
            result = db.execute(
                "UPDATE predictions SET status='ready', prepared_ms=?, start_ms=?, due_ms=?, "
                "forecast_json=?, usage_json=?, duration_seconds=?, error=NULL "
                "WHERE id=? AND status='researching' AND (start_ms IS NULL OR start_ms=?)",
                (prepared, start_ms, start_ms + HORIZON_MS, json.dumps(forecast, ensure_ascii=False),
                 json.dumps(usage), duration_seconds, run_id, start_ms),
            )
            if result.rowcount != 1:
                raise ValueError("Run is no longer awaiting a forecast")
            if now_ms() >= start_ms - DEADLINE_MARGIN_MS:
                raise ValueError("Missed prediction submission deadline")

    def activate_ready(self):
        current = now_ms()
        with self.connect() as db:
            db.execute(
                "UPDATE predictions SET status='pending', issued_ms=? "
                "WHERE status='ready' AND start_ms<=?",
                (current, current),
            )

    def fail(self, run_id, error):
        with self.connect() as db:
            db.execute(
                "UPDATE predictions SET status='failed', error=? WHERE id=? AND status='researching'",
                (str(error)[:2000], run_id),
            )

    def recover(self):
        with self.connect() as db:
            db.execute(
                "UPDATE predictions SET status='failed', error='Worker stopped before publication' "
                "WHERE status='researching'"
            )

    def pending(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM predictions WHERE status IN ('ready','pending') ORDER BY start_ms"
            )]

    def record_start(self, run_id, quote):
        with self.connect() as db:
            row = db.execute("SELECT * FROM predictions WHERE id=?", (run_id,)).fetchone()
            if row is None or row["status"] != "pending":
                return
            if int(quote["candle"][0]) != row["start_ms"]:
                raise ValueError("Incorrect starting reference timestamp")
            positive_price(quote["price"])
            db.execute(
                "UPDATE predictions SET start_price=?, start_candle_json=?, error=NULL "
                "WHERE id=? AND status='pending' AND start_price IS NULL",
                (quote["price"], json.dumps(quote), run_id),
            )

    def settlement_error(self, run_id, error):
        with self.connect() as db:
            db.execute("UPDATE predictions SET error=? WHERE id=? AND status='pending'",
                       (str(error)[:2000], run_id))

    def settle(self, run_id, quote):
        with self.connect() as db:
            row = db.execute("SELECT * FROM predictions WHERE id=?", (run_id,)).fetchone()
            if row is None or row["status"] != "pending":
                return
            if now_ms() < row["due_ms"] + 1000:
                raise ValueError("Outcome is not due")
            if row["start_price"] is None:
                raise ValueError("Missing starting reference price")
            if int(quote["candle"][0]) != row["due_ms"]:
                raise ValueError("Incorrect ending reference timestamp")
            start, end = positive_price(row["start_price"]), positive_price(quote["price"])
            actual = "up" if end > start else "down" if end < start else "flat"
            forecast = json.loads(row["forecast_json"])
            correct = None if actual == "flat" else int(forecast["direction"] == actual)
            db.execute(
                "UPDATE predictions SET status='settled', end_price=?, end_candle_json=?, "
                "actual_direction=?, correct=?, return_pct=?, settled_ms=?, error=NULL WHERE id=?",
                (str(end), json.dumps(quote), actual, correct,
                 float((end / start - Decimal(1)) * 100), now_ms(), run_id),
            )

    def all_rows(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM predictions ORDER BY created_ms DESC")]

    def public_rows(self):
        rows = self.all_rows()
        for row in rows:
            if row["issued_ms"] is None:
                row["forecast_json"] = None
        return rows

    def report(self):
        rows = self.all_rows()
        current_horizon = [r for r in rows if r["start_ms"] is not None
                           and r["due_ms"] - r["start_ms"] == HORIZON_MS]
        scored = [r for r in current_horizon if r["correct"] is not None]
        wins, n = sum(r["correct"] for r in scored), len(scored)
        interval = None
        if n:
            z = 1.959963984540054
            p = wins / n
            centre = (p + z*z/(2*n)) / (1 + z*z/n)
            margin = z * math.sqrt(p*(1-p)/n + z*z/(4*n*n)) / (1 + z*z/n)
            interval = [centre - margin, centre + margin]
        brier = sum(
            (json.loads(r["forecast_json"])["probability_up"] - (r["actual_direction"] == "up"))**2
            for r in scored
        ) / n if n else None
        return {
            "horizon_minutes": HORIZON_MINUTES,
            "total": len(rows), "scored": n, "correct": wins,
            "accuracy": wins/n if n else None, "wilson_95": interval,
            "always_up_accuracy": sum(r["actual_direction"] == "up" for r in scored)/n if n else None,
            "brier_score": brier,
            "ties": sum(r["actual_direction"] == "flat" for r in current_horizon),
            "failed": sum(r["status"] == "failed" for r in rows),
            "pending": sum(r["status"] in {"pending", "ready", "researching"} for r in rows),
            "published_rate": sum(r["issued_ms"] is not None for r in rows)/len(rows) if rows else None,
        }
