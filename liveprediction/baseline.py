"""Independent fair-coin draws, with explicit provenance for historical backfills."""

import secrets


def toss_coin():
    return "up" if secrets.randbits(1) else "down"


COIN_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS coin_flips (
    id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    source TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    due_ms INTEGER NOT NULL,
    created_ms INTEGER NOT NULL,
    origin TEXT NOT NULL DEFAULT 'live' CHECK(origin IN ('live','backfill')),
    direction TEXT NOT NULL CHECK(direction IN ('up','down')),
    status TEXT NOT NULL CHECK(status IN ('ready','pending','settled')),
    issued_ms INTEGER,
    start_price TEXT,
    end_price TEXT,
    start_candle_json TEXT,
    end_candle_json TEXT,
    actual_direction TEXT,
    correct INTEGER,
    return_pct REAL,
    settled_ms INTEGER,
    error TEXT,
    UNIQUE(symbol, start_ms)
);
"""
COIN_TRIGGERS = (
    "CREATE INDEX IF NOT EXISTS coin_pending_due ON coin_flips(status, due_ms)",
    """CREATE TRIGGER IF NOT EXISTS immutable_coin_origin
BEFORE UPDATE OF origin ON coin_flips
BEGIN SELECT RAISE(ABORT, 'Coin provenance is immutable'); END;""",
    """CREATE TRIGGER IF NOT EXISTS immutable_coin_choice
BEFORE UPDATE OF id, symbol, source, start_ms, due_ms, created_ms, direction ON coin_flips
BEGIN SELECT RAISE(ABORT, 'Coin choices and windows are immutable'); END;""",
    """CREATE TRIGGER IF NOT EXISTS immutable_coin_publication
BEFORE UPDATE OF issued_ms ON coin_flips WHEN OLD.issued_ms IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'Coin publication time is immutable'); END;""",
    """CREATE TRIGGER IF NOT EXISTS immutable_coin_outcome
BEFORE UPDATE ON coin_flips WHEN OLD.status = 'settled'
BEGIN SELECT RAISE(ABORT, 'Coin outcomes are immutable'); END;""",
    """CREATE TRIGGER IF NOT EXISTS immutable_coin_history
BEFORE DELETE ON coin_flips
BEGIN SELECT RAISE(ABORT, 'Coin history cannot be deleted'); END;""",
)


def coin_metrics(coins, predictions):
    scored = [r for r in coins if r["status"] == "settled" and r["correct"] is not None]
    correct = sum(r["correct"] for r in scored)
    models = {r["id"]: r for r in predictions}
    paired = [(r, models[r["id"]]) for r in scored if r["id"] in models
              and models[r["id"]]["status"] == "settled" and models[r["id"]]["correct"] is not None]
    n = len(paired)
    coin_wins = sum(coin["correct"] for coin, _ in paired)
    model_wins = sum(model["correct"] for _, model in paired)
    return {
        "total": len(coins), "scored": len(scored), "correct": correct,
        "accuracy": correct / len(scored) if scored else None,
        "pending": sum(r["status"] != "settled" for r in coins),
        "ties": sum(r["actual_direction"] == "flat" for r in coins),
        "first_window_ms": min((r["start_ms"] for r in coins), default=None),
        "live_total": sum(r["origin"] == "live" for r in coins),
        "backfilled_total": sum(r["origin"] == "backfill" for r in coins),
        "paired_scored": n, "paired_coin_correct": coin_wins, "paired_codex_correct": model_wins,
        "paired_coin_accuracy": coin_wins / n if n else None,
        "paired_codex_accuracy": model_wins / n if n else None,
    }
