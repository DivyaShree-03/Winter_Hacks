"""CLI entrypoint for local SQLite pipeline runs and the localhost read-only demo API."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import sys

from backend.local.demo_server import (
    create_local_api_server,
    import_replay_snapshot_file,
    run_local_pipeline,
)
from backend.local.sqlite_store import DEFAULT_LOCAL_DB_PATH, SQLitePersistenceStore


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.tools.local_demo",
        description="Pala local demonstration runner and localhost read-only API server (SQLite).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Fetch forecasts, score, and persist into local SQLite.")
    p_run.add_argument("--db", type=Path, default=DEFAULT_LOCAL_DB_PATH)
    p_run.add_argument("--mode", choices=("LIVE", "TEST"), default="TEST")
    p_run.add_argument("--night-date", default=None, help="Target canonical night_date (YYYY-MM-DD).")
    p_run.add_argument("--run-id", default=None, help="Optional explicit run_id.")
    p_run.add_argument("--location", action="append", dest="locations", default=None)
    p_run.add_argument(
        "--mock-telegram",
        action="store_true",
        help="Exercise alert handler locally with mocked offline Telegram HTTP (no real sends).",
    )

    p_serve = sub.add_parser("serve", help="Run localhost-only HTTP server over local SQLite.")
    p_serve.add_argument("--db", type=Path, default=DEFAULT_LOCAL_DB_PATH)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)

    p_rep = sub.add_parser(
        "import-replay",
        help="Import validated Gate 3 REPLAY snapshot JSON files into local SQLite.",
    )
    p_rep.add_argument("--db", type=Path, default=DEFAULT_LOCAL_DB_PATH)
    p_rep.add_argument(
        "--path",
        type=Path,
        required=True,
        help="Path to a REPLAY JSON file or directory tree containing REPLAY_*.json snapshots.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    store = SQLitePersistenceStore(args.db)
    try:
        if args.command == "run":
            result = run_local_pipeline(
                store=store,
                mode=args.mode,
                night_date=args.night_date,
                run_id=args.run_id,
                location_ids=args.locations,
                run_mock_alert=args.mock_telegram,
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0

        if args.command == "serve":
            server = create_local_api_server(store, host=args.host, port=args.port)
            actual_host, actual_port = server.server_address[:2]
            print(
                f"Pala local read-only demo API listening at http://{actual_host}:{actual_port} "
                f"(db={args.db}, Telegram mocked, GET-only)",
                flush=True,
            )

            def _stop(_sig: int, _frame: object) -> None:
                raise KeyboardInterrupt()

            signal.signal(signal.SIGINT, _stop)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
            return 0

        if args.command == "import-replay":
            target: Path = args.path
            files = (
                [target]
                if target.is_file()
                else sorted(target.rglob("REPLAY_*.json"))
            )
            if not files:
                raise FileNotFoundError(f"No REPLAY snapshot files found under {target}.")
            imported = [
                import_replay_snapshot_file(store=store, snapshot_path=fp)
                for fp in files
            ]
            print(json.dumps({"imported_count": len(imported), "results": imported}, indent=2))
            return 0
    finally:
        store.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
