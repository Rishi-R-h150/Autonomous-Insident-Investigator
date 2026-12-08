"""Command-line client for the fault injector API.

Examples::

    faults types
    faults trigger connection_leak --duration 180
    faults status
    faults revert flt_0123456789ab
    faults deploy payments v1.9.1 --config '{"pool_size": 50}'
    faults deployments --service payments
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import httpx

DEFAULT_URL = os.environ.get("FAULT_INJECTOR_URL", "http://localhost:8090")


def _print(data: Any) -> None:
    print(json.dumps(data, indent=2))


def _call(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    response = client.request(method, path, **kwargs)
    if response.status_code >= 400:
        detail = response.json().get("detail", response.text) if response.content else ""
        raise SystemExit(f"error {response.status_code}: {detail}")
    return response.json()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="faults", description="Fault injector CLI")
    parser.add_argument("--url", default=DEFAULT_URL, help="fault injector base URL")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("types", help="list available faults")

    trigger = sub.add_parser("trigger", help="start a fault")
    trigger.add_argument("fault_type")
    trigger.add_argument("--duration", type=int, default=180, help="seconds before auto-revert")

    status = sub.add_parser("status", help="show recent faults and their ground truth")
    status.add_argument("--limit", type=int, default=10)

    revert = sub.add_parser("revert", help="revert a fault now")
    revert.add_argument("fault_id")

    deploy = sub.add_parser("deploy", help="deploy a version (and config) to a service")
    deploy.add_argument("service")
    deploy.add_argument("version")
    deploy.add_argument("--config", help="JSON object; omit to keep the current config")
    deploy.add_argument("--sha", help="git SHA being deployed")
    deploy.add_argument("--by", default=os.environ.get("USER", "manual"))
    deploy.add_argument("--reason")

    deployments = sub.add_parser("deployments", help="show deploy history")
    deployments.add_argument("--service")
    deployments.add_argument("--limit", type=int, default=20)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    with httpx.Client(base_url=args.url, timeout=30.0) as client:
        match args.command:
            case "types":
                _print(_call(client, "GET", "/faults/types"))
            case "trigger":
                _print(
                    _call(
                        client,
                        "POST",
                        "/faults",
                        json={"fault_type": args.fault_type, "duration_s": args.duration},
                    )
                )
            case "status":
                _print(_call(client, "GET", "/faults", params={"limit": args.limit}))
            case "revert":
                _print(_call(client, "POST", f"/faults/{args.fault_id}/revert"))
            case "deploy":
                config = json.loads(args.config) if args.config else None
                _print(
                    _call(
                        client,
                        "POST",
                        "/deployments",
                        json={
                            "service": args.service,
                            "version": args.version,
                            "config": config,
                            "git_sha": args.sha,
                            "deployed_by": args.by,
                            "reason": args.reason,
                        },
                    )
                )
            case "deployments":
                params: dict[str, Any] = {"limit": args.limit}
                if args.service:
                    params["service"] = args.service
                _print(_call(client, "GET", "/deployments", params=params))
    return 0


if __name__ == "__main__":
    sys.exit(main())
