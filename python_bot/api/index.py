"""Vercel Health & Readiness Endpoint (GET / atau GET /api/index)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse
import httpx

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from bot.config import BotConfig
from bot.feeds import check_api_endpoints_health
from bot.storage import validate_upstash_rest_url


async def _run_api_probe(cfg: BotConfig) -> dict:
    async with httpx.AsyncClient(
        headers={"User-Agent": "CorridorDeskVercel/8.2"},
        follow_redirects=False,
    ) as client:
        return await check_api_endpoints_health(client, cfg)


class handler(BaseHTTPRequestHandler):
    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_GET(self) -> None:
        cfg = BotConfig.from_env()
        has_upstash = bool(
            validate_upstash_rest_url(cfg.upstash_redis_rest_url)
            and cfg.upstash_redis_rest_token
        )
        qs = parse_qs(urlparse(self.path).query)
        probe_requested = (qs.get("probe") or [""])[0].strip().lower() in {"1", "true", "yes"}
        api_probe = asyncio.run(_run_api_probe(cfg)) if probe_requested else None

        payload = {
            "service": "smart-money-fomo-radar-v2",
            "engine_version": "8.2",
            "architecture": "penta-track + low-mc-revival-v8.2 + post-grad-reclaim-v8.1 + public-launchpad-exemption + transfer-hub-filter + universal-syndicate-shield + diamond-hands",
            "runtime": "vercel_serverless" if cfg.is_vercel else "python_http",
            "ready": bool(
                cfg.telegram_bot_token and cfg.telegram_chat_id and cfg.cron_secret
            ),
            "checks": {
                "telegram_bot_token": bool(cfg.telegram_bot_token),
                "telegram_chat_id": bool(cfg.telegram_chat_id),
                "cron_secret": bool(cfg.cron_secret),
                "telegram_webhook_secret": bool(cfg.telegram_webhook_secret),
                "persistent_storage": "upstash_redis" if has_upstash else "sqlite_tmp_ephemeral",
            },
            "api_endpoints": {
                "dexscreener": list(cfg.dexscreener_base_urls()),
                "geckoterminal": list(cfg.geckoterminal_base_urls()),
                "rugcheck": list(cfg.rugcheck_base_urls()),
                "jupiter": list(cfg.jupiter_base_urls()),
                "goplus": list(cfg.goplus_base_urls()),
                "solana_rpc": list(cfg.solana_rpc_urls()),
            },
            "endpoints": {
                "health": "/api/index",
                "health_with_api_probe": "/api/index?probe=1",
                "cron_scan": "/api/scan",
                "telegram_webhook": "/api/webhook",
            },
        }
        if api_probe is not None:
            payload["api_health"] = api_probe
            payload["all_apis_healthy"] = all(bool(v.get("ok")) for v in api_probe.values())

        body = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
