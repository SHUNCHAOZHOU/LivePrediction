import argparse
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from .market import Binance, DEFAULT_BASE_URL
from .predictor import configured_model
from .service import Engine, worker_lock
from .store import Store
from .timing import HORIZON_MINUTES
from .web import make_server


def main():
    parser = argparse.ArgumentParser(description="Live BTC predictions using Codex and Binance")
    parser.add_argument("--data-dir", default=os.environ.get("LIVEPREDICTION_DATA_DIR", "data"))
    parser.add_argument("--binance-url", default=os.environ.get("BINANCE_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--model", default=os.environ.get("CODEX_MODEL"))
    parser.add_argument("--codex-bin", default=os.environ.get("CODEX_BIN", "codex"))
    parser.add_argument("--timeout", type=int, default=180)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="Check Binance, clock and Codex auth without calling a model")
    once = commands.add_parser("once", help="Prepare one prediction for the next eligible clock boundary")
    once.add_argument("--wait", action="store_true", help=f"Also wait for its {HORIZON_MINUTES}-minute outcome")
    commands.add_parser("settle", help="Resolve due predictions using exact historical prices")
    commands.add_parser("stats", help="Print aggregate evaluation metrics")
    run = commands.add_parser("run", help="Run the scheduler and optional local dashboard")
    run.add_argument("--no-web", action="store_true")
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=8765)
    serve = commands.add_parser("serve", help="Dashboard only; does not call Codex or settle")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.command in {"doctor", "once", "run"}:
        args.model = args.model or configured_model()
    if args.timeout < 10 or args.timeout > 600:
        parser.error("--timeout must be between 10 and 600 seconds")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    market = Binance(args.binance_url)
    if args.command == "doctor":
        binary = shutil.which(args.codex_bin)
        if not binary:
            raise SystemExit("Codex executable not found")
        version = subprocess.run([binary, "--version"], check=True, capture_output=True, text=True, timeout=10)
        print(version.stdout.strip())
        if not os.environ.get("CODEX_API_KEY"):
            auth = subprocess.run([binary, "login", "status"], capture_output=True, text=True, timeout=10)
            print((auth.stdout + auth.stderr).strip())
            if auth.returncode:
                raise SystemExit("Please run codex login or provide CODEX_API_KEY")
        else:
            print("CODEX_API_KEY provided (not displayed)")
        server_ms = market.check_clock()
        quote = market.price_at((server_ms // 1000 - 5) * 1000)
        print(json.dumps({"binance": market.base_url, "symbol": "BTCUSDT", "price": quote["price"],
                          "one_second_candles": True, "clock_ok": True,
                          "model": args.model or "existing Codex configuration"}, ensure_ascii=False))
        return
    data_dir = Path(args.data_dir).resolve()
    store = Store(data_dir / "predictions.sqlite3")
    engine = Engine(store, data_dir, market, args.codex_bin, args.model, args.timeout)
    if args.command == "stats":
        print(json.dumps(store.report(), ensure_ascii=False, indent=2))
    elif args.command == "settle":
        engine.settle_due()
        print(json.dumps(store.report(), ensure_ascii=False, indent=2))
    elif args.command == "once":
        with worker_lock(data_dir):
            store.recover()
            run_id = engine.predict()
            if run_id is None:
                raise SystemExit("A prediction already exists for the next eligible window")
            row = next(r for r in store.all_rows() if r["id"] == run_id)
            if row["status"] == "failed":
                raise SystemExit(1)
            print(json.dumps({"id": run_id, "start_ms": row["start_ms"], "due_ms": row["due_ms"],
                              "status": row["status"]}, ensure_ascii=False, indent=2))
            if args.wait:
                while any(r["id"] == run_id for r in store.pending()):
                    engine.settle_due()
                    time.sleep(5)
                print(json.dumps(store.report(), ensure_ascii=False, indent=2))
    elif args.command == "serve":
        server = make_server(store, args.host, args.port)
        print(f"Dashboard: http://{args.host}:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    elif args.command == "run":
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        server = None
        if not args.no_web:
            server = make_server(store, args.host, args.port)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            logging.info("Dashboard: http://%s:%s", args.host, args.port)
        try:
            engine.run(stop=stop)
        finally:
            if server:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    main()
