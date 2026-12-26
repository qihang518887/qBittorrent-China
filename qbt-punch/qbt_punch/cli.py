"""Read-only probe/capability CLI plus safe state-file recovery. Never auto-applies overrides."""

from __future__ import annotations

import argparse
import json
import sys

from .override import OverrideError, check_capabilities, restore_from_state
from .stun import probe_mapping
from .webapi import QBittorrentWebClient, WebAPIError


def _add_client_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--url", required=True, help="loopback Web API URL, e.g. http://127.0.0.1:18080"
    )
    parser.add_argument("--username", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--host-header", default=None)


def _client_from_args(args: argparse.Namespace) -> QBittorrentWebClient:
    return QBittorrentWebClient(
        args.url,
        username=args.username,
        password=args.password,
        api_key=args.api_key,
        timeout=args.timeout,
        host_header=args.host_header,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qbt_punch",
        description="Local-isolated TCP STUN probe and safe announce restore (stdlib only)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser(
        "probe", help="Run TCP STUN probes and print consistency JSON (never writes qBittorrent)"
    )
    p_probe.add_argument(
        "--server", action="append", required=True, help="STUN server host:port (repeatable; loopback only)"
    )
    p_probe.add_argument("--min-success", type=int, default=2)
    p_probe.add_argument("--require-all", action="store_true")
    p_probe.add_argument("--source-port", type=int, default=0)
    p_probe.add_argument("--bind-ip", default=None)
    p_probe.add_argument("--expected-port", type=int, default=None)
    p_probe.add_argument("--timeout", type=float, default=3.0)

    p_check = sub.add_parser(
        "check", help="Read preferences/buildInfo and report announce_ip/announce_port capabilities"
    )
    _add_client_args(p_check)

    p_restore = sub.add_parser(
        "restore",
        help="Restore baseline settings from a state file without overwriting newer user changes",
    )
    _add_client_args(p_restore)
    p_restore.add_argument("--state-file", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "probe":
            result = probe_mapping(
                args.server,
                min_success=args.min_success,
                require_all=args.require_all,
                source_port=args.source_port,
                bind_ip=args.bind_ip,
                expected_port=args.expected_port,
                timeout=args.timeout,
            )
            print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
            return 0 if result.consistent else 2

        client = _client_from_args(args)
        if args.command == "check":
            report = check_capabilities(client)
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            return 0 if report.ok else 2

        if args.command == "restore":
            report = restore_from_state(client, args.state_file)
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            return 0 if report.verified else 2
    except OSError as exc:
        print(
            json.dumps(
                {"error": f"state file I/O error (OSError): {exc}"}, ensure_ascii=False
            ),
            file=sys.stderr,
        )
        return 1
    except (ValueError, OverrideError, WebAPIError) as exc:
        print(
            json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
