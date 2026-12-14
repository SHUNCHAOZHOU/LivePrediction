"""The independent Binance spot markets researched each quarter hour."""

ASSETS = {
    "BTCUSDT": "Bitcoin BTC",
    "ETHUSDT": "Ethereum ETH",
    "SOLUSDT": "Solana SOL",
    "DOGEUSDT": "Dogecoin DOGE",
}
SYMBOLS = tuple(ASSETS)


def validate_symbol(symbol):
    if symbol not in ASSETS:
        raise ValueError(f"Unsupported symbol: {symbol}")
    return symbol
