import json
import math
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from .assets import SYMBOLS, validate_symbol
from .baseline import COIN_TABLE_SCHEMA, COIN_TRIGGERS, coin_metrics, toss_coin
from .market import now_ms, positive_price
from .timing import DEADLINE_MARGIN_MS, HORIZON_MS, HORIZON_MINUTES, INTERVAL_MINUTES, INTERVAL_MS


TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
    id TEXT PRIMARY KEY,
    slot_ms INTEGER,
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
    error TEXT,
    UNIQUE(symbol, slot_ms)
);
"""
INDEXES_AND_TRIGGERS = (
    "CREATE INDEX IF NOT EXISTS pending_due ON predictions(status, due_ms)",
    """CREATE TRIGGER IF NOT EXISTS immutable_forecast
BEFORE UPDATE OF forecast_json, prepared_ms, start_ms, due_ms, model, prompt_version, source, symbol
ON predictions
WHEN OLD.forecast_json IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'Published forecasts are immutable');
END;""",
    """CREATE TRIGGER IF NOT EXISTS immutable_publication_time
BEFORE UPDATE OF issued_ms ON predictions WHEN OLD.issued_ms IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'Publication time is immutable');
END;""",
    """CREATE TRIGGER IF NOT EXISTS immutable_outcome
BEFORE UPDATE ON predictions WHEN OLD.status = 'settled'
BEGIN
    SELECT RAISE(ABORT, 'Settled results are immutable');
END;""",
)


class Store:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            # Rebuild the old slot-only UNIQUE constraint atomically. Every historical
            # value is copied unchanged, including pending ten-minute outcomes.
            db.execute("BEGIN IMMEDIATE")
            legacy = False
            for index in db.execute("PRAGMA index_list(predictions)").fetchall():
                columns = [row["name"] for row in db.execute(
                    "SELECT name FROM pragma_index_info(?)", (index["name"],)
                )]
                legacy |= bool(index["unique"] and columns == ["slot_ms"])
            if legacy:
                db.execute("ALTER TABLE predictions RENAME TO predictions_legacy")
            db.execute(TABLE_SCHEMA)
            if legacy:
                columns = ",".join(row["name"] for row in db.execute("PRAGMA table_info(predictions)"))
                db.execute(f"INSERT INTO predictions ({columns}) SELECT {columns} FROM predictions_legacy")
                db.execute("DROP TABLE predictions_legacy")
            for statement in INDEXES_AND_TRIGGERS:
                db.execute(statement)
            db.execute(COIN_TABLE_SCHEMA)
            if "origin" not in {row["name"] for row in db.execute("PRAGMA table_info(coin_flips)")}:
                db.execute("ALTER TABLE coin_flips ADD COLUMN origin TEXT NOT NULL DEFAULT 'live' "
                           "CHECK(origin IN ('live','backfill'))")
            for statement in COIN_TRIGGERS:
                db.execute(statement)
            db.execute("PRAGMA user_version=4")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, run_id, slot_ms, source, model, prompt_version, symbol="BTCUSDT"):
        validate_symbol(symbol)
        with self.connect() as db:
            result = db.execute(
                "INSERT OR IGNORE INTO predictions "
                "(id,slot_ms,created_ms,status,symbol,source,model,prompt_version,start_ms,due_ms) "
                "VALUES (?,?,?,'researching',?,?,?,?,?,?)",
                (run_id, slot_ms, now_ms(), symbol, source, model, prompt_version,
                 slot_ms, slot_ms + HORIZON_MS if slot_ms is not None else None),
            )
            return result.rowcount == 1

    def prepare_coin(self, run_id, server_ms):
        """Toss once before the window, independently of the model's outcome."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM coin_flips WHERE id=?", (run_id,)).fetchone():
                return False
            row = db.execute("SELECT * FROM predictions WHERE id=?", (run_id,)).fetchone()
            if row is None or row["start_ms"] is None or row["start_ms"] % INTERVAL_MS:
                raise ValueError("Coin baseline requires a fixed clock window")
            if row["due_ms"] - row["start_ms"] != HORIZON_MS:
                raise ValueError("Coin baseline requires the current prediction horizon")
            created = now_ms()
            if max(created, server_ms) >= row["start_ms"] - DEADLINE_MARGIN_MS:
                raise ValueError("Too late to create a coin baseline for this window")
            db.execute(
                "INSERT INTO coin_flips (id,symbol,source,start_ms,due_ms,created_ms,direction,status) "
                "VALUES (?,?,?,?,?,?,?,'ready')",
                (run_id, row["symbol"], row["source"], row["start_ms"], row["due_ms"], created, toss_coin()),
            )
            if now_ms() >= row["start_ms"] - DEADLINE_MARGIN_MS:
                raise ValueError("Missed coin submission deadline")
            return True

    def backfill_coins(self):
        """Draw once for missing completed windows, without consulting their outcomes."""
        created = now_ms()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Select window metadata only; recorded returns do not influence draws.
            rows = db.execute(
                "SELECT p.id,p.symbol,p.source,p.start_ms,p.due_ms FROM predictions p "
                "LEFT JOIN coin_flips c ON c.id=p.id WHERE c.id IS NULL "
                "AND p.due_ms-p.start_ms=? AND p.start_ms % ?=0 AND p.due_ms<=? "
                "ORDER BY p.start_ms,p.symbol", (HORIZON_MS, INTERVAL_MS, created - 1000),
            ).fetchall()
            for row in rows:
                db.execute(
                    "INSERT INTO coin_flips "
                    "(id,symbol,source,start_ms,due_ms,created_ms,direction,status,issued_ms,origin) "
                    "VALUES (?,?,?,?,?,?,?,'pending',?,'backfill')",
                    (row["id"], row["symbol"], row["source"], row["start_ms"], row["due_ms"],
                     created, toss_coin(), created),
                )
            return [row["id"] for row in rows]

    def prepare(self, run_id, forecast, start_ms, usage, duration_seconds):
        prepared = now_ms()
        if start_ms % INTERVAL_MS:
            raise ValueError(f"Prediction window must begin at a {INTERVAL_MINUTES}-minute clock boundary")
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
            db.execute(
                "UPDATE coin_flips SET status='pending', issued_ms=? WHERE status='ready' AND start_ms<=?",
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
        self._record_start("predictions", run_id, quote)

    def record_coin_start(self, run_id, quote):
        self._record_start("coin_flips", run_id, quote)

    def _record_start(self, table, run_id, quote):
        with self.connect() as db:
            row = db.execute(f"SELECT * FROM {table} WHERE id=?", (run_id,)).fetchone()
            if row is None or row["status"] != "pending":
                return
            if int(quote["candle"][0]) != row["start_ms"]:
                raise ValueError("Incorrect starting reference timestamp")
            positive_price(quote["price"])
            db.execute(
                f"UPDATE {table} SET start_price=?, start_candle_json=?, error=NULL "
                "WHERE id=? AND status='pending' AND start_price IS NULL",
                (quote["price"], json.dumps(quote), run_id),
            )

    def settlement_error(self, run_id, error):
        with self.connect() as db:
            db.execute("UPDATE predictions SET error=? WHERE id=? AND status='pending'",
                       (str(error)[:2000], run_id))

    def coin_settlement_error(self, run_id, error):
        with self.connect() as db:
            db.execute("UPDATE coin_flips SET error=? WHERE id=? AND status='pending'",
                       (str(error)[:2000], run_id))

    def settle(self, run_id, quote):
        self._settle("predictions", run_id, quote)

    def settle_coin(self, run_id, quote):
        self._settle("coin_flips", run_id, quote)

    def _settle(self, table, run_id, quote):
        with self.connect() as db:
            row = db.execute(f"SELECT * FROM {table} WHERE id=?", (run_id,)).fetchone()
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
            direction = row["direction"] if table == "coin_flips" else json.loads(row["forecast_json"])["direction"]
            correct = None if actual == "flat" else int(direction == actual)
            db.execute(
                f"UPDATE {table} SET status='settled', end_price=?, end_candle_json=?, "
                "actual_direction=?, correct=?, return_pct=?, settled_ms=?, error=NULL WHERE id=?",
                (str(end), json.dumps(quote), actual, correct,
                 float((end / start - Decimal(1)) * 100), now_ms(), run_id),
            )

    def coin_rows(self, pending_only=False):
        where = "WHERE status IN ('ready','pending')" if pending_only else ""
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                f"SELECT * FROM coin_flips {where} ORDER BY start_ms DESC, symbol"
            )]

    def all_rows(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM predictions ORDER BY created_ms DESC, symbol"
            )]

    def public_rows(self):
        rows = self.all_rows()
        for row in rows:
            if row["issued_ms"] is None:
                row["forecast_json"] = None
        return rows

    def report(self):
        rows = self.all_rows()
        current_horizon = [r for r in rows if r["start_ms"] is not None and r["due_ms"] is not None
                           and r["due_ms"] - r["start_ms"] == HORIZON_MS]
        report = self._metrics(current_horizon)
        coins = [r for r in self.coin_rows() if r["due_ms"] - r["start_ms"] == HORIZON_MS]
        report["coin_flip"] = coin_metrics(coins, current_horizon)
        report["by_symbol"] = {
            symbol: {
                **self._metrics([r for r in current_horizon if r["symbol"] == symbol]),
                "coin_flip": coin_metrics([r for r in coins if r["symbol"] == symbol], current_horizon),
            }
            for symbol in SYMBOLS
        }
        report["legacy_total"] = len(rows) - len(current_horizon)
        return report

    @staticmethod
    def _metrics(rows):
        scored = [r for r in rows if r["status"] == "settled" and r["correct"] is not None]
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
            "ties": sum(r["actual_direction"] == "flat" for r in rows),
            "failed": sum(r["status"] == "failed" for r in rows),
            "pending": sum(r["status"] in {"pending", "ready", "researching"} for r in rows),
            "published_rate": sum(r["issued_ms"] is not None for r in rows)/len(rows) if rows else None,
        }
