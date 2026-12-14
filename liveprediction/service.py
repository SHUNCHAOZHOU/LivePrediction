import fcntl
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .assets import SYMBOLS, validate_symbol
from .market import Binance, now_ms
from .predictor import DEFAULT_MODEL, PROMPT_VERSION, run_codex
from .timing import DEADLINE_MARGIN_MS, HORIZON_MS, INTERVAL_MINUTES, INTERVAL_MS, RESEARCH_LEAD_MS, next_window_start


LOG = logging.getLogger(__name__)


@contextmanager
def worker_lock(data_dir):
    path = Path(data_dir) / "worker.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another prediction worker is already running for this data directory") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class Engine:
    def __init__(self, store, data_dir, market=None, binary="codex", model=None, timeout=180):
        self.store = store
        self.data_dir = Path(data_dir).resolve()
        self.market = market or Binance()
        self.binary, self.model, self.timeout = binary, model or DEFAULT_MODEL, timeout

    def predict(self, slot_ms=None, symbol="BTCUSDT"):
        validate_symbol(symbol)
        slot_ms = next_window_start(now_ms()) if slot_ms is None else slot_ms
        run_id = f"slot-{slot_ms}-{symbol}"
        if not self.store.create(run_id, slot_ms, self.market.base_url,
                                 self.model, PROMPT_VERSION, symbol):
            return None
        LOG.info("Research started: %s", run_id)
        try:
            server_ms = self.market.check_clock()
            budget = (slot_ms - DEADLINE_MARGIN_MS - max(server_ms, now_ms())) / 1000
            if budget < 10:
                raise ValueError("Too late to research this fixed window")
            self.store.prepare_coin(run_id, server_ms)
            forecast, usage, duration = run_codex(
                self.data_dir / "runs" / run_id,
                datetime.now(timezone.utc).isoformat(),
                window_start_ms=slot_ms, window_end_ms=slot_ms + HORIZON_MS,
                symbol=symbol,
                binary=self.binary, model=self.model, timeout=min(self.timeout, budget),
            )
            server_ms = self.market.check_clock()
            if server_ms >= slot_ms - DEADLINE_MARGIN_MS:
                raise ValueError("Missed fixed-window deadline")
            self.store.prepare(run_id, forecast, slot_ms, usage, duration)
            LOG.info("%s prediction locked for %s to %s", symbol,
                     datetime.fromtimestamp(slot_ms/1000, timezone.utc).isoformat(),
                     datetime.fromtimestamp((slot_ms + HORIZON_MS)/1000, timezone.utc).isoformat())
        except Exception as exc:
            self.store.fail(run_id, str(exc))
            LOG.error("Prediction failed: %s: %s", run_id, exc)
        return run_id

    def predict_batch(self, slot_ms=None):
        """Run one independent Codex process per asset for the same fixed window."""
        slot_ms = next_window_start(now_ms()) if slot_ms is None else slot_ms
        with ThreadPoolExecutor(max_workers=len(SYMBOLS), thread_name_prefix="prediction") as pool:
            futures = [pool.submit(self.predict, slot_ms, symbol) for symbol in SYMBOLS]
            return [future.result() for future in futures]

    def backfill_coins(self):
        created = self.store.backfill_coins()
        models = {row["id"]: row for row in self.store.all_rows()}
        for coin in self.store.coin_rows(pending_only=True):
            model = models.get(coin["id"])
            if coin["origin"] != "backfill" or not model or model["status"] != "settled":
                continue
            try:
                # Reuse the exact archived reference candles already used by Codex.
                self.store.record_coin_start(coin["id"], json.loads(model["start_candle_json"]))
                self.store.settle_coin(coin["id"], json.loads(model["end_candle_json"]))
            except Exception as exc:
                self.store.coin_settlement_error(coin["id"], str(exc))
                LOG.warning("Historical coin verification will retry for %s: %s", coin["id"], exc)
        self.settle_due()
        return created

    def settle_due(self):
        self.store.activate_ready()
        quotes = {}

        def reference(row, timestamp):
            key = (row["source"], row["symbol"], timestamp)
            if key not in quotes:
                market = self.market if row["source"] == self.market.base_url else Binance(row["source"])
                try:
                    quotes[key] = market.price_at(timestamp, row["symbol"])
                except Exception as exc:
                    quotes[key] = exc
            if isinstance(quotes[key], Exception):
                raise quotes[key]
            return quotes[key]

        # Both methods use identical source candles. A failed model run does not
        # cancel the independent coin baseline or remove it from its own totals.
        groups = (
            (self.store.pending(), self.store.record_start, self.store.settle, self.store.settlement_error, "prediction"),
            (self.store.coin_rows(pending_only=True), self.store.record_coin_start,
             self.store.settle_coin, self.store.coin_settlement_error, "coin flip"),
        )
        for rows, record_start, settle, record_error, label in groups:
            for row in rows:
                if row["status"] == "ready":
                    continue
                try:
                    current = now_ms()
                    if row["start_price"] is None and current >= row["start_ms"] + 1_000:
                        record_start(row["id"], reference(row, row["start_ms"]))
                    if current >= row["due_ms"] + 1_000:
                        settle(row["id"], reference(row, row["due_ms"]))
                        LOG.info("Settled %s: %s", label, row["id"])
                except Exception as exc:
                    record_error(row["id"], str(exc))
                    LOG.warning("Settlement will retry for %s %s: %s", label, row["id"], exc)

    def run(self, stop=None):
        stop = stop or threading.Event()
        with worker_lock(self.data_dir):
            self.store.recover()
            current = now_ms()
            next_slot = next_window_start(current)
            LOG.info("Worker ready; fixed %s-minute windows for %s; %s parallel researchers, starting 3 minutes before each boundary",
                     INTERVAL_MINUTES, ", ".join(SYMBOLS), len(SYMBOLS))
            with ThreadPoolExecutor(max_workers=len(SYMBOLS), thread_name_prefix="prediction") as pool:
                futures = {}
                while not stop.is_set():
                    self.settle_due()
                    current = now_ms()
                    if current >= next_slot - RESEARCH_LEAD_MS:
                        for symbol in SYMBOLS:
                            future = futures.get(symbol)
                            if current < next_slot - DEADLINE_MARGIN_MS - 10_000 and (future is None or future.done()):
                                futures[symbol] = pool.submit(self.predict, next_slot, symbol)
                            else:
                                run_id = f"slot-{next_slot}-{symbol}"
                                if self.store.create(run_id, next_slot, self.market.base_url,
                                                     self.model, PROMPT_VERSION, symbol):
                                    self.store.fail(run_id, "Scheduled slot missed or this asset's researcher still busy")
                        next_slot += INTERVAL_MS
                        if next_slot - RESEARCH_LEAD_MS < current:
                            next_slot = next_window_start(current)
                    stop.wait(0.5)
