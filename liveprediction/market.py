import json
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from urllib.request import Request, urlopen


DEFAULT_BASE_URL = "https://data-api.binance.vision"


def now_ms():
    return time.time_ns() // 1_000_000


def positive_price(value):
    try:
        price = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid Binance price") from exc
    if not price.is_finite() or price <= 0:
        raise ValueError("Invalid Binance price")
    return price


class Binance:
    def __init__(self, base_url=DEFAULT_BASE_URL, timeout=10):
        if base_url.rstrip("/") not in {
            DEFAULT_BASE_URL, "https://api.binance.com"
        }:
            raise ValueError("Use an official Binance spot market endpoint")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def get(self, path, **params):
        url = self.base_url + path
        if params:
            url += "?" + urlencode(params)
        request = Request(url, headers={"User-Agent": "LivePrediction/0.1"})
        with urlopen(request, timeout=self.timeout) as response:
            data = json.load(response)
        if isinstance(data, dict) and "code" in data:
            raise ValueError(f"Binance error: {data['code']}")
        return data

    def server_time(self):
        return int(self.get("/api/v3/time")["serverTime"])

    def check_clock(self):
        before = now_ms()
        server = self.server_time()
        after = now_ms()
        if after - before > 5_000 or abs((before + after) // 2 - server) > 5_000:
            raise ValueError("Clock differs from Binance or request took over 5 seconds")
        return server

    def price_at(self, timestamp_ms, symbol="BTCUSDT"):
        """Open of an exact, closed 1-second candle. Never substitute latest price."""
        if timestamp_ms % 1000:
            raise ValueError("Price timestamp must be aligned to a second")
        if self.server_time() < timestamp_ms + 1000:
            raise ValueError("Reference candle has not closed yet")
        rows = self.get(
            "/api/v3/klines", symbol=symbol, interval="1s",
            startTime=timestamp_ms, endTime=timestamp_ms + 999, limit=1,
        )
        if not rows or int(rows[0][0]) != timestamp_ms:
            raise ValueError("Exact reference candle unavailable; retry later")
        candle = rows[0]
        if int(candle[6]) != timestamp_ms + 999:
            raise ValueError("Unexpected Binance candle interval")
        positive_price(candle[1])
        return {"price": str(candle[1]), "candle": candle, "fetched_ms": now_ms()}
