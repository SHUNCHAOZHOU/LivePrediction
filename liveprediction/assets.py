"""The independent Binance spot markets researched each quarter hour."""

ASSETS = {
    "BTCUSDT": "比特币 BTC",
    "ETHUSDT": "以太坊 ETH",
    "SOLUSDT": "Solana SOL",
    "DOGEUSDT": "狗狗币 Dogecoin DOGE",
}
SYMBOLS = tuple(ASSETS)


def validate_symbol(symbol):
    if symbol not in ASSETS:
        raise ValueError(f"Unsupported symbol: {symbol}")
    return symbol
