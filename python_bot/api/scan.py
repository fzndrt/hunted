"""Vercel Cron / Scheduler Endpoint (GET & POST /api/scan) — 8-Feed Radar + Exit Guard."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import sys
import time
from http.server import BaseHTTPRequestHandler
import httpx

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from bot.config import BotConfig
from bot.feeds import fetch_pair_for_mint
from bot.pipeline import run_scan_cycle
from bot.storage import create_store
from bot.telegram_notifier import (
    TelegramNotifier,
    format_entry_alert,
    format_exit_alert,
)

logger = logging.getLogger("corridor-desk.scan")
SCAN_HARD_TIMEOUT_SEC = 22.0


def is_authorized_cron_request(
    expected_secret: str, auth_header: str, cron_header: str
) -> bool:
    """Verifikasi CRON_SECRET secara constant-time dari Bearer atau X-Cron-Secret header."""
    if not expected_secret:
        return False
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    elif cron_header:
        token = cron_header.strip()
    if not token:
        return False
    return hmac.compare_digest(token, expected_secret)


async def execute_scan_and_exit_guard(cfg: BotConfig) -> dict:
    started = time.time()
    store = create_store(cfg)
    tg = TelegramNotifier(cfg)

    alerts_sent = 0
    exit_alerts_sent = 0
    exits_checked = 0
    alert_diagnostics: list[dict] = []

    async with httpx.AsyncClient(
        headers={"User-Agent": "CorridorDeskVercel/8.1"},
        follow_redirects=False,
    ) as client:
        # 1. Tarik Watchlist Auto-Rescan (2 jam) + Graduation Incubator (lulusan DEX 0–24 jam) secara paralel
        watchlist_mints, incubator_mints = await asyncio.gather(
            store.list_watchlist_mints(limit=15),
            store.list_incubator_mints(limit=35),
        )
        new_incubator_mints: list[str] = []

        # 2. Jalankan siklus pemindaian v8.1 (Post-Grad Reclaim + Public Launchpad Exemption + Transfer-Hub Filter + >=8 Intraday Slots)
        results, feed_notes = await run_scan_cycle(
            client,
            cfg,
            max_stage2=14,
            watchlist_mints=watchlist_mints,
            incubator_mints=incubator_mints,
            new_incubator_out=new_incubator_mints,
        )
        ready = [r for r in results if r.verdict == "ENTRY_READY"]
        watch = [r for r in results if r.verdict == "WATCH_PULLBACK"]
        mega_hype_ready = [r for r in ready if r.signal_track == "MEGA_HYPE_CONVICTION"]
        fresh_grad_ready = [r for r in ready if r.signal_track == "FRESH_GRAD_IGNITION"]
        micro_ready = [r for r in ready if r.signal_track == "MICRO_SCALP"]
        early_ready = [r for r in ready if r.signal_track == "EARLY_MICROCAP"]
        veteran_ready = [r for r in ready if r.signal_track == "VETERAN_SWING"]

        # Simpan kandidat WATCH_PULLBACK yang SUDAH lolos Layer 1 Security ke Watchlist 2 jam
        for w in watch:
            if w.security.passed:
                await store.add_watchlist_mint(w.pair.mint, ttl_minutes=120)

        # Simpan lulusan baru DEX yang bersih ke Graduation Incubator 24 jam (tangkap reclaim & second-wave grind $HAMX/$SOLCAT/$DAUNTLESS)
        ready_mints_set = {r.pair.mint for r in ready}
        incubator_added = 0
        for im in new_incubator_mints[:12]:
            if im not in ready_mints_set:
                await store.add_incubator_mint(im, ttl_minutes=1440)
                incubator_added += 1

        for audit in ready:
            alert_kind = (
                "MEGA_HYPE_CONVICTION"
                if audit.signal_track == "MEGA_HYPE_CONVICTION"
                else (
                    "VETERAN_SWING"
                    if audit.signal_track == "VETERAN_SWING"
                    else (
                        "FRESH_GRAD_IGNITION"
                        if audit.signal_track == "FRESH_GRAD_IGNITION"
                        else ("MICRO_SCALP" if audit.signal_track == "MICRO_SCALP" else "ENTRY_READY")
                    )
                )
            )
            target_chat = tg.target_chat_for_audit(audit)
            if not tg.enabled:
                alert_diagnostics.append(
                    {
                        "symbol": audit.pair.symbol,
                        "signal_track": audit.signal_track,
                        "status": "skipped_telegram_disabled",
                    }
                )
                continue
            if await store.should_send_alert(
                audit.pair.mint, alert_kind, cfg.alert_cooldown_min
            ):
                sent = await tg.send_message(
                    client, format_entry_alert(audit), chat_id=target_chat
                )
                if sent:
                    alerts_sent += 1
                    await store.remove_watchlist_mint(audit.pair.mint)
                    await store.remove_incubator_mint(audit.pair.mint)
                    alert_diagnostics.append(
                        {
                            "symbol": audit.pair.symbol,
                            "signal_track": audit.signal_track,
                            "status": "sent",
                        }
                    )
                else:
                    # Batalkan cooldown agar bisa dicoba ulang di siklus berikutnya
                    await store.release_alert_cooldown(audit.pair.mint, alert_kind)
                    alert_diagnostics.append(
                        {
                            "symbol": audit.pair.symbol,
                            "signal_track": audit.signal_track,
                            "status": "telegram_failed",
                            "reason": tg.last_error or "unknown",
                        }
                    )
            else:
                alert_diagnostics.append(
                    {
                        "symbol": audit.pair.symbol,
                        "signal_track": audit.signal_track,
                        "status": "skipped_cooldown",
                    }
                )

        # 3. Jalankan Exit Guard untuk seluruh posisi aktif dalam invocation yang sama
        positions = await store.list_positions()
        for pos in positions:
            live_pair = await fetch_pair_for_mint(client, pos.mint, ("exit_guard",), cfg=cfg)
            if not live_pair:
                continue
            exits_checked += 1
            updated = await store.update_position_state(pos, live_pair)
            if updated.signal != "HOLDING_SAFE":
                cooldown = (
                    3
                    if updated.signal in {"HARD_STOP_LOSS", "LP_PULL_EMERGENCY"}
                    else 15
                )
                if tg.enabled and await store.should_send_alert(
                    updated.mint, updated.signal, cooldown
                ):
                    sent = await tg.send_message(client, format_exit_alert(updated))
                    if sent:
                        exit_alerts_sent += 1
                    else:
                        await store.release_alert_cooldown(updated.mint, updated.signal)

    return {
        "ok": True,
        "engine_version": "8.1",
        "storage_mode": getattr(store, "mode", "sqlite"),
        "telegram_enabled": tg.enabled,
        "telegram_last_error": tg.last_error or None,
        "watchlist_rescanned": len(watchlist_mints),
        "incubator_rescanned": len(incubator_mints),
        "incubator_added": incubator_added,
        "audited": len(results),
        "entry_ready": len(ready),
        "mega_hype_ready": len(mega_hype_ready),
        "fresh_grad_ready": len(fresh_grad_ready),
        "micro_scalp_ready": len(micro_ready),
        "early_microcap_ready": len(early_ready),
        "veteran_swing_ready": len(veteran_ready),
        "watch_pullback": len(watch),
        "entry_alerts_sent": alerts_sent,
        "alert_diagnostics": alert_diagnostics,
        "exits_checked": exits_checked,
        "exit_alerts_sent": exit_alerts_sent,
        "duration_ms": int((time.time() - started) * 1000),
        "feeds": feed_notes,
        "top_ready": [
            {
                "symbol": r.pair.symbol,
                "mint": r.pair.mint,
                "score": r.total_score,
                "signal_track": r.signal_track,
                "mega_hype_conviction": r.anti_top.is_mega_hype_conviction,
                "fresh_grad_ignition": r.anti_top.is_fresh_grad_ignition,
                "micro_scalp": r.anti_top.is_micro_scalp,
                "sleeper_revival": r.anti_top.is_sleeper_revival,
                "hyper_viral_fasttrack": r.anti_top.is_hyper_viral_fasttrack,
                "steady_climber": r.anti_top.is_steady_organic_climber,
                "veteran_swing": r.anti_top.is_veteran_swing,
            }
            for r in ready[:6]
        ],
    }


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _check_auth(self, cfg: BotConfig) -> tuple[int, dict] | None:
        if not cfg.cron_secret:
            return (
                503,
                {
                    "ok": False,
                    "error_code": "MISSING_CRON_SECRET",
                    "error": "CRON_SECRET belum diatur di Vercel Environment Variables. Tambahkan lalu klik Redeploy.",
                },
            )

        auth_header = self.headers.get("Authorization", "")
        cron_header = self.headers.get("X-Cron-Secret", "")
        if not is_authorized_cron_request(cfg.cron_secret, auth_header, cron_header):
            return (
                401,
                {
                    "ok": False,
                    "error_code": "INVALID_CRON_SECRET",
                    "error": "Header Authorization: Bearer <CRON_SECRET> atau X-Cron-Secret tidak cocok.",
                },
            )
        return None

    def _handle(self) -> None:
        cfg = BotConfig.from_env()
        auth_err = self._check_auth(cfg)
        if auth_err is not None:
            status, payload = auth_err
            self._send_json(status, payload)
            return

        try:
            summary = asyncio.run(
                asyncio.wait_for(
                    execute_scan_and_exit_guard(cfg),
                    timeout=SCAN_HARD_TIMEOUT_SEC,
                )
            )
            self._send_json(200, summary)
        except asyncio.TimeoutError:
            logger.warning("Siklus /api/scan melebihi timeout %.1fs", SCAN_HARD_TIMEOUT_SEC)
            self._send_json(
                504,
                {
                    "ok": False,
                    "error_code": "SCAN_TIMEOUT",
                    "error": "Siklus scan melebihi batas waktu 22 detik (upstream DEX/RugCheck lambat).",
                },
            )
        except Exception as exc:
            logger.exception("Error /api/scan")
            self._send_json(
                500,
                {
                    "ok": False,
                    "error_code": "SCAN_ERROR",
                    "error_type": type(exc).__name__,
                    "error": "Gagal menjalankan siklus scan. Cek Vercel Function Logs untuk detail.",
                },
            )

    def do_HEAD(self) -> None:
        cfg = BotConfig.from_env()
        auth_err = self._check_auth(cfg)
        if auth_err is not None:
            self._send_empty(auth_err[0])
            return
        self._send_empty(200)

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()
