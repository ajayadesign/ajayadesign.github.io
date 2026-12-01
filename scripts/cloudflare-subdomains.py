#!/usr/bin/env python3
"""Configure Cloudflare DNS records and 301 Redirect Rules for AjayaDesign subdomains.

Default mode is --dry-run (reads nothing destructive and prints the planned API actions).
Pass --apply after adding CLOUDFLARE_API_TOKEN to the environment or ~/.env.secrets.

Required Cloudflare API Token permissions for zone ajayadesign.com:
  - Zone:DNS:Edit
  - Zone:Single Redirect:Edit (or Zone Rulesets:Edit)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ZONE_NAME = "ajayadesign.com"
API_BASE = "https://api.cloudflare.com/client/v4"

REDIRECT_SUBDOMAINS = [
    {
        "host": "web.ajayadesign.com",
        "name": "web",
        "target_prefix": "https://ajayadesign.com/web",
        "description": "Redirect web.ajayadesign.com -> https://ajayadesign.com/web",
    },
    {
        "host": "ai.ajayadesign.com",
        "name": "ai",
        "target_prefix": "https://ajayadesign.com/ai-automation",
        "description": "Redirect ai.ajayadesign.com -> https://ajayadesign.com/ai-automation",
    },
    {
        "host": "3d-print.ajayadesign.com",
        "name": "3d-print",
        "target_prefix": "https://ajayadesign.com/3D-print",
        "description": "Redirect 3d-print.ajayadesign.com -> https://ajayadesign.com/3D-print",
    },
]

DRONE_RECORD = {
    "type": "CNAME",
    "name": "drones.ajayadesign.com",
    "content": "aj-builds-drone.github.io",
}


def load_token() -> str | None:
    """Read CLOUDFLARE_API_TOKEN from env or ~/.env.secrets without echoing it."""
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if token:
        return token.strip()
    secrets_path = Path.home() / ".env.secrets"
    if secrets_path.exists():
        for raw_line in secrets_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key.strip() == "CLOUDFLARE_API_TOKEN":
                return val.strip().strip('"').strip("'")
    return None


def cf_request(method: str, path: str, token: str, payload: Any = None) -> dict[str, Any]:
    """Perform an authenticated Cloudflare API v4 JSON request."""
    url = f"{API_BASE}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "ajayadesign-cloudflare-setup/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Cloudflare API {method} {path} failed ({exc.code}): {err_body}") from exc
    if not body.get("success", False):
        raise RuntimeError(f"Cloudflare API {method} {path} returned errors: {body.get('errors')}")
    return body


def get_zone_id(token: str) -> str:
    """Resolve the Cloudflare zone ID for ajayadesign.com."""
    res = cf_request("GET", f"/zones?name={ZONE_NAME}", token)
    zones = res.get("result", [])
    if not zones:
        raise RuntimeError(f"Zone {ZONE_NAME} not found in this Cloudflare account.")
    return zones[0]["id"]


def build_planned_dns(proxy_drones: bool) -> list[dict[str, Any]]:
    """Return the desired DNS records for all AjayaDesign subdomains."""
    records: list[dict[str, Any]] = [
        {
            "type": DRONE_RECORD["type"],
            "name": DRONE_RECORD["name"],
            "content": DRONE_RECORD["content"],
            "proxied": proxy_drones,
            "ttl": 1,
            "comment": "Custom Drones & Autonomous UAV site (GitHub Pages CNAME)",
        }
    ]
    for item in REDIRECT_SUBDOMAINS:
        records.append(
            {
                "type": "A",
                "name": item["host"],
                "content": "192.0.2.1",
                "proxied": True,
                "ttl": 1,
                "comment": f"Proxied placeholder for Cloudflare Single Redirect ({item['target_prefix']})",
            }
        )
    return records


def build_planned_redirect_rules() -> list[dict[str, Any]]:
    """Return Cloudflare http_request_dynamic_redirect rules preserving path & query."""
    rules: list[dict[str, Any]] = []
    for item in REDIRECT_SUBDOMAINS:
        host = item["host"]
        prefix = item["target_prefix"]
        rules.append(
            {
                "description": item["description"],
                "expression": f'(http.host eq "{host}")',
                "action": "redirect",
                "action_parameters": {
                    "from_value": {
                        "status_code": 301,
                        "target_url": {
                            "expression": f'concat("{prefix}", http.request.uri.path)'
                        },
                        "preserve_query_string": True,
                    }
                },
                "enabled": True,
            }
        )
    return rules


def upsert_dns_records(zone_id: str, token: str, planned: list[dict[str, Any]]) -> None:
    """Idempotently create or update DNS records for each subdomain."""
    for rec in planned:
        existing = cf_request(
            "GET",
            f"/zones/{zone_id}/dns_records?name={rec['name']}",
            token,
        ).get("result", [])
        if existing:
            rec_id = existing[0]["id"]
            cf_request("PUT", f"/zones/{zone_id}/dns_records/{rec_id}", token, rec)
            print(f"  [UPDATED] DNS {rec['type']} {rec['name']} -> {rec['content']} (proxied={rec['proxied']})")
        else:
            cf_request("POST", f"/zones/{zone_id}/dns_records", token, rec)
            print(f"  [CREATED] DNS {rec['type']} {rec['name']} -> {rec['content']} (proxied={rec['proxied']})")


def upsert_redirect_rules(zone_id: str, token: str, desired_rules: list[dict[str, Any]]) -> None:
    """Idempotently update the zone http_request_dynamic_redirect phase ruleset."""
    entrypoint_path = f"/zones/{zone_id}/rulesets/phases/http_request_dynamic_redirect/entrypoint"
    existing_rules: list[dict[str, Any]] = []
    try:
        current = cf_request("GET", entrypoint_path, token).get("result", {})
        existing_rules = current.get("rules", []) or []
    except RuntimeError as exc:
        if "(404)" not in str(exc):
            raise

    managed_descriptions = {r["description"] for r in desired_rules}
    preserved = [
        {
            k: v
            for k, v in r.items()
            if k in {"description", "expression", "action", "action_parameters", "enabled"}
        }
        for r in existing_rules
        if r.get("description") not in managed_descriptions
    ]
    merged_rules = preserved + desired_rules

    payload = {
        "name": "default",
        "description": "AjayaDesign Subdomain 301 Redirects",
        "rules": merged_rules,
    }
    cf_request("PUT", entrypoint_path, token, payload)
    for rule in desired_rules:
        print(f"  [SET 301] {rule['description']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage AjayaDesign Cloudflare subdomains.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Print planned changes without calling Cloudflare API (default)")
    mode.add_argument("--apply", action="store_true", help="Apply DNS records and redirect rules via Cloudflare API")
    parser.add_argument(
        "--proxy-drones",
        action="store_true",
        help="Set proxied=true on drones.ajayadesign.com CNAME (enable only after GitHub Pages provisions HTTPS cert)",
    )
    args = parser.parse_args()

    planned_dns = build_planned_dns(proxy_drones=args.proxy_drones)
    planned_redirects = build_planned_redirect_rules()

    if not args.apply:
        print(f"DRY RUN — Cloudflare plan for zone: {ZONE_NAME}")
        print("\n1. DNS Records:")
        for rec in planned_dns:
            print(f"   - {rec['type']:5s} {rec['name']:28s} -> {rec['content']} (proxied={rec['proxied']})")
        print("\n2. Single Redirect Rules (301 permanent, path + query preserved):")
        for rule in planned_redirects:
            expr = rule["action_parameters"]["from_value"]["target_url"]["expression"]
            print(f"   - {rule['expression']} => 301 {expr}")
        print("\nNext: add CLOUDFLARE_API_TOKEN to ~/.env.secrets (Zone:DNS:Edit + Zone:Single Redirect:Edit),")
        print("      then run: python3 scripts/cloudflare-subdomains.py --apply")
        return 0

    token = load_token()
    if not token:
        print("ERROR: CLOUDFLARE_API_TOKEN is missing from env and ~/.env.secrets.", file=sys.stderr)
        print("Create a scoped token in Cloudflare Dashboard with Zone:DNS:Edit and Zone:Single Redirect:Edit.", file=sys.stderr)
        return 1

    zone_id = get_zone_id(token)
    print(f"Applying changes to zone {ZONE_NAME} ({zone_id})...")
    upsert_dns_records(zone_id, token, planned_dns)
    upsert_redirect_rules(zone_id, token, planned_redirects)
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
