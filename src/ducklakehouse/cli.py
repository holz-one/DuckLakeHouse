"""`ducklakehouse` command-line entry point."""

import argparse
import os
import sys
from typing import List, Optional


def _set_config(path: Optional[str]) -> None:
    if path:
        os.environ["DUCKLAKEHOUSE_CONFIG"] = os.path.abspath(os.path.expanduser(path))


def _serve(args: argparse.Namespace) -> int:
    _set_config(args.config)
    if args.gunicorn:
        try:
            from gunicorn.app.wsgiapp import run
        except ImportError:
            print("gunicorn is not installed; install the 'server' extra.", file=sys.stderr)
            return 1
        bind = f"{args.host or '0.0.0.0'}:{args.port or 5000}"
        sys.argv = [
            "gunicorn", "--workers", "1", "--threads", str(args.threads), "--worker-class", "gthread",
            "--bind", bind, "--timeout", "120", "--keep-alive", "5",
            "--access-logfile", "-", "--error-logfile", "-",
            "ducklakehouse.server.app:app",
        ]
        run()
        return 0
    from ducklakehouse.server import app as server_app

    argv: List[str] = []
    if args.host:
        argv += ["--host", args.host]
    if args.port:
        argv += ["--port", str(args.port)]
    if args.no_scan:
        argv.append("--no-scan")
    server_app.main(argv)
    return 0


def _init_db(args: argparse.Namespace) -> int:
    _set_config(args.config)
    from ducklakehouse.server.app import CONFIG, get_pg_connection, init_cert_tables, init_postgres_metadata

    init_postgres_metadata(CONFIG)
    init_cert_tables(get_pg_connection)
    print("PostgreSQL catalog tables verified.")
    return 0


def _import(args: argparse.Namespace) -> int:
    from ducklakehouse import importer

    importer.main(args.importer_args)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="ducklakehouse", description="DuckLakeHouse command-line tool")
    parser.add_argument("--version", action="store_true", help="Print the package version and exit")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("serve", help="Run the web server")
    p.add_argument("--config", help="Path to server.yaml (default: ./server.yaml or /etc/ducklakehouse)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--no-scan", action="store_true", help="Skip the initial storage scan")
    p.add_argument("--gunicorn", action="store_true", help="Run under gunicorn (production)")
    p.add_argument("--threads", type=int, default=4, help="gunicorn threads (with --gunicorn)")
    p.set_defaults(func=_serve)

    p = sub.add_parser("init-db", help="Create or update the PostgreSQL metadata tables")
    p.add_argument("--config")
    p.set_defaults(func=_init_db)

    p = sub.add_parser("import", help="Import SQLite/DuckDB/Parquet/CSV/Excel files into PostgreSQL",
                       add_help=False)
    p.add_argument("importer_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=_import)

    args = parser.parse_args(argv)
    if args.version:
        from ducklakehouse import __version__

        print(__version__)
        return 0
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
