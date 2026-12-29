"""CLI: ``statebar-mcp mcp`` / ``statebar-mcp serve`` (派单总纲 §5)."""

from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="statebar-mcp",
        description="Hermes User State Layer — short-term user state for AI agents.",
    )
    parser.add_argument(
        "--db", default=None,
        help="SQLite path (default: ~/.statebar-mcp/user_state.db)",
    )
    sub = parser.add_subparsers(dest="command", required=False)

    p_mcp = sub.add_parser("mcp", help="MCP stdio server (default, no daemon)")
    p_mcp.set_defaults(func=_cmd_mcp)

    p_serve = sub.add_parser("serve", help="REST service (multi-client shared)")
    p_serve.add_argument("--host", default=None, help="bind host (default 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=None, help="bind port (default 8765)")
    p_serve.add_argument("--log-file", default=None, help="append logs to a file (daemon mode)")
    p_serve.set_defaults(func=_cmd_serve)

    p_health = sub.add_parser("health", help="print service health (CLI check)")
    p_health.set_defaults(func=_cmd_health)

    p_prune = sub.add_parser("prune", help="prune expired/terminal states and aged observations")
    p_prune.add_argument("--state-days", type=int, default=7, help="retention days for terminal/expired states (default 7)")
    p_prune.add_argument("--obs-days", type=int, default=30, help="retention days for historical observations (default 30)")
    p_prune.set_defaults(func=_cmd_prune)

    p_purge = sub.add_parser("purge", help="purge dev/test dummy data or filtered records (dry-run by default)")
    p_purge.add_argument("--subject", default=None, help="filter by subject_id")
    p_purge.add_argument("--before", default=None, help="purge records observed before ISO8601 timestamp")
    p_purge.add_argument("--source-platform", default=None, help="filter by source_platform (e.g. cli, dev, test)")
    p_purge.add_argument("--event-prefix", default=None, help="filter by event_id prefix (e.g. dev-, test-)")
    p_purge.add_argument("--include-sleep-and-reports", action="store_true", help="also purge matching sleep_episodes and life_reports")
    p_purge.add_argument("--reset-all", action="store_true", help="wipe all short-term state tables (combine with --include-sleep-and-reports for full reset)")
    p_purge.add_argument("--apply", action="store_true", help="actually delete matched records (without --apply, runs as dry-run)")
    p_purge.set_defaults(func=_cmd_purge)

    p_flush = sub.add_parser("flush", help="flush pending sleep_sync and life_reports outboxes")
    p_flush.add_argument("--subject", default="", help="optional subject_id filter for dead-row reset")
    p_flush.add_argument("--retry-dead", action="store_true", help="reset dead-letter rows and retry")
    p_flush.add_argument("--sleep-limit", type=int, default=50, help="max sleep_sync rows (default 50)")
    p_flush.add_argument("--report-limit", type=int, default=100, help="max life_reports rows (default 100)")
    p_flush.set_defaults(func=_cmd_flush)

    args = parser.parse_args(argv)
    if args.command is None:
        return _cmd_mcp(args)
    return args.func(args)


def _build_service(db_override=None, *, auto_flush_on_start: bool = True):
    import os

    if db_override:
        os.environ["DSH_USER_STATE_DB"] = db_override
    from .config import build_persistent_extractor, load_config
    from .core.service import UserStateService
    from .core.store import SQLiteStore

    cfg = load_config()
    store = SQLiteStore(str(cfg.db_path))
    extractor = build_persistent_extractor(cfg)
    service = UserStateService(
        store,
        persistent_extractor=extractor,
        auto_flush_on_start=auto_flush_on_start,
    )
    return service, cfg


def _cmd_mcp(args) -> int:
    from .transports.mcp_stdio import run_stdio

    service, _cfg = _build_service(args.db)
    try:
        run_stdio(service)
    finally:
        service.close()
    return 0


def _cmd_serve(args) -> int:
    import logging

    from .config import is_loopback_host
    from .transports.rest import run_server

    handlers = [logging.StreamHandler()]
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    service, cfg = _build_service(args.db)
    host = args.host or cfg.serve.host
    port = args.port or cfg.serve.port
    token = cfg.serve.auth_token

    # Fail-closed: never expose user state on a network interface without
    # authentication. Loopback + no token is the only open configuration.
    if not is_loopback_host(host) and not token:
        logging.error(
            "refusing to bind %s without an auth token: user state must not be "
            "exposed on the network unauthenticated. Set DSH_USER_STATE_SERVE_TOKEN "
            "(or serve.auth_token in config.json), or bind 127.0.0.1.",
            host,
        )
        service.close()
        return 2

    try:
        run_server(service, host, port, auth_token=token,
                   max_body_bytes=cfg.serve.max_body_bytes)
    finally:
        service.close()
    return 0


def _cmd_health(args) -> int:
    import json

    service, cfg = _build_service(args.db, auto_flush_on_start=False)
    try:
        print(json.dumps(service.healthcheck(), ensure_ascii=False, indent=2))
    finally:
        service.close()
    return 0


def _cmd_prune(args) -> int:
    import json

    service, _cfg = _build_service(args.db, auto_flush_on_start=False)
    try:
        result = service.prune_expired(
            state_retention_days=args.state_days,
            observation_retention_days=args.obs_days,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        service.close()
    return 0


def _cmd_purge(args) -> int:
    import json
    from .core.models import parse_dt

    service, _cfg = _build_service(args.db, auto_flush_on_start=False)
    try:
        before_dt = parse_dt(args.before) if args.before else None
        result = service.purge(
            subject_id=args.subject,
            before=before_dt,
            source_platform=args.source_platform,
            event_prefix=args.event_prefix,
            include_sleep_and_reports=bool(args.include_sleep_and_reports),
            reset_all=bool(args.reset_all),
            dry_run=not bool(args.apply),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    finally:
        service.close()
    return 0


def _cmd_flush(args) -> int:
    import json

    service, _cfg = _build_service(args.db, auto_flush_on_start=False)
    try:
        result = service.flush_health_sync(
            sleep_limit=args.sleep_limit,
            report_limit=args.report_limit,
            retry_dead=bool(args.retry_dead),
            subject_id=str(args.subject or "").strip(),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    finally:
        service.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
