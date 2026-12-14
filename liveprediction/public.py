"""A small, explicit set of fields safe to publish to website visitors."""

import hashlib
import json
from pathlib import Path

from .market import now_ms


PUBLIC_FIELDS = (
    "id", "status", "symbol", "created_ms", "prepared_ms", "issued_ms", "start_ms", "due_ms",
    "start_price", "end_price", "actual_direction", "correct", "return_pct", "settled_ms",
)
TRANSLATIONS = json.loads(Path(__file__).with_name("translations_en.json").read_text(encoding="utf-8"))


def public_predictions(store, limit=500):
    result = []
    coins = {r["id"]: r for r in store.coin_rows()}
    for row in store.public_rows()[:limit]:
        public = {key: row[key] for key in PUBLIC_FIELDS}
        coin = coins.get(row["id"])
        public["coin_flip"] = None
        if coin:
            public["coin_flip"] = {key: coin[key] for key in (
                "status", "origin", "created_ms", "issued_ms", "correct", "settled_ms",
                "start_price", "end_price", "actual_direction",
            )}
            public["coin_flip"]["direction"] = coin["direction"] if coin["issued_ms"] is not None else None
            public["coin_flip"]["error"] = (
                "Reference prices are temporarily unavailable. Verification will retry." if coin["error"] else None
            )
        public["forecast"] = json.loads(row["forecast_json"]) if row["forecast_json"] else None
        public["translated"] = False
        if public["forecast"] is not None:
            translation = TRANSLATIONS.get(hashlib.sha256(row["forecast_json"].encode()).hexdigest())
            if translation:
                # Translate presentation text only. The original forecast, direction,
                # probability, source URLs and scoring records remain untouched.
                forecast = public["forecast"]
                forecast["summary"] = translation["summary"]
                forecast["counterargument"] = translation["counterargument"]
                forecast["news"]["summary"] = translation["news_summary"]
                for source in forecast["sources"]:
                    source["evidence"] = translation["evidence"][source["url"]]
                public["translated"] = True
        public["error"] = None
        if row["error"]:
            public["error"] = ("Research did not complete in time; this forecast is marked as failed."
                               if row["status"] == "failed"
                               else "Reference prices are temporarily unavailable. Verification will retry.")
        result.append(public)
    return result


def public_snapshot(store):
    return {"generated_at_ms": now_ms(), "stats": store.report(), "predictions": public_predictions(store)}
