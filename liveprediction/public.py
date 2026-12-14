"""A small, explicit set of fields safe to publish to website visitors."""

import json

from .market import now_ms


PUBLIC_FIELDS = (
    "id", "status", "symbol", "created_ms", "prepared_ms", "issued_ms", "start_ms", "due_ms",
    "start_price", "end_price", "actual_direction", "correct", "return_pct", "settled_ms",
)


def public_predictions(store, limit=500):
    result = []
    for row in store.public_rows()[:limit]:
        public = {key: row[key] for key in PUBLIC_FIELDS}
        public["forecast"] = json.loads(row["forecast_json"]) if row["forecast_json"] else None
        public["error"] = None
        if row["error"]:
            public["error"] = ("本轮调研未能按时完成，已记为失败。" if row["status"] == "failed"
                               else "参考价格暂时不可用，后台正在重试结算。")
        result.append(public)
    return result


def public_snapshot(store):
    return {"generated_at_ms": now_ms(), "stats": store.report(), "predictions": public_predictions(store)}
