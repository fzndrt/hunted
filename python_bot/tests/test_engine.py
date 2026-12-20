"""Unit test verifikasi seluruh perbaikan kritis arsitektur 5-layer."""

from __future__ import annotations

import asyncio
import math
import tempfile
import os

from bot.anti_top import compute_effective_min_tx_24h, evaluate_anti_top
from bot.config import BotConfig, SOL_MINT
from bot.execution import evaluate_execution_quotes
from bot.exit_guard import (
    ExitGuardStore,
    compute_real_lp_retention_pct,
    evaluate_position_exit,
)
from bot.models import PairSnapshot, TrackedPosition
from bot.pumpportal_stream import (
    build_subscribe_token_trade_payload,
    compute_pumpfun_bonding_progress_pct,
    parse_pumpportal_trade_event,
)
from bot.security import evaluate_security


def _make_pair(**overrides) -> PairSnapshot:
    now_ms = 1_750_000_000_000
    base = dict(
        mint="BzPyyYCTmQNq2BcfQ4ANAvCYk54rnmQEXMFvFT8RhWMi",
        pair_address="Pair1111111111111111111111111111111111111111",
        dex_id="pumpswap",
        symbol="MCAT",
        name="Moon Cat",
        quote_mint=SOL_MINT,
        quote_symbol="SOL",
        price_usd=0.00005,
        market_cap=50_000.0,
        liquidity_usd=18_000.0,
        vol_m5=12_000.0,
        vol_h1=70_000.0,
        vol_h24=95_000.0,
        buys_m5=25,
        sells_m5=15,
        buys_h1=45,
        sells_h1=25,
        buys_h6=120,
        sells_h6=80,
        buys_h24=120,
        sells_h24=80,
        price_change_m5=12.0,
        price_change_h1=40.0,
        price_change_h24=40.0,
        pair_created_at_ms=now_ms - 45 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_pumpswap"),
    )
    base.update(overrides)
    return PairSnapshot(**base)


def _clean_rugcheck() -> dict:
    return {
        "rugged": False,
        "score_normalised": 12,
        "totalHolders": 420,
        "creator": "DevWallet1111111111111111111111111111111111",
        "token": {"mintAuthority": None, "freezeAuthority": None},
        "token_extensions": {},
        "risks": [],
        "markets": [{"marketType": "raydium", "lp": {"lpLockedPct": 98.5, "lpLockedUSD": 24000}}],
        "topHolders": [
            {"owner": "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1", "pct": 35.0},  # Raydium LP
            {"owner": "HolderA11111111111111111111111111111111111", "pct": 3.8},
            {"owner": "HolderB11111111111111111111111111111111111", "pct": 2.9},
            {"owner": "HolderC11111111111111111111111111111111111", "pct": 2.1},
            {"owner": "HolderD11111111111111111111111111111111111", "pct": 1.6},
            {"owner": "HolderE11111111111111111111111111111111111", "pct": 1.2},
        ],
    }


def test_hard_quote_spoof_is_vetoed_even_with_high_liquidity() -> None:
    pair = _make_pair(
        quote_mint="FakeQuoteMint1111111111111111111111111111111",
        quote_symbol="USDC",
        liquidity_usd=250_000.0,
    )
    res = evaluate_security(pair, _clean_rugcheck())
    assert not res.passed
    assert any(c.id == "hard_quote_mint" and not c.passed for c in res.checks)


def test_pareto_detects_nano_swarm_uniform_holders() -> None:
    rc = _clean_rugcheck()
    rc["topHolders"] = [
        {"owner": f"SwarmWallet{i}1111111111111111111111111111111", "pct": 2.05 - i * 0.03}
        for i in range(6)
    ]
    res = evaluate_security(_make_pair(), rc)
    assert not res.passed
    assert res.pareto_status == "NANO_SWARM_DETECTED"


def test_fresh_graduation_age_proportional_tx_threshold() -> None:
    assert compute_effective_min_tx_24h(3.0) == 18
    assert compute_effective_min_tx_24h(10.0) == 30
    assert compute_effective_min_tx_24h(25.0) == 60

    now_ms = 1_750_000_000_000
    fresh_pair = _make_pair(
        buys_h1=14,
        sells_h1=8,
        buys_h24=14,
        sells_h24=8,
        vol_m5=9_500.0,
        vol_h1=60_000.0,
        pair_created_at_ms=now_ms - 4 * 60_000,
    )
    # Secara default koin 4 menit ditahan survival_age >= 20m; jika min_pair_age_minutes=0, cek tx proporsional tetap 18
    res_default = evaluate_anti_top(fresh_pair, BotConfig(), now_ms=now_ms)
    assert not res_default.passed
    assert any(c.id == "survival_age" and not c.passed for c in res_default.checks)

    res_override = evaluate_anti_top(fresh_pair, BotConfig(min_pair_age_minutes=0.0), now_ms=now_ms)
    assert res_override.effective_min_tx_24h == 18
    assert res_override.passed


def test_jupiter_1sol_quote_failure_is_strictly_fail_closed() -> None:
    cfg = BotConfig()
    buy_01 = {"outAmount": "1000000", "priceImpactPct": "0.005"}
    sell_01 = {"outAmount": "98000000", "priceImpactPct": "0.006"}  # -2% loss
    # 1.0 SOL gagal / 429 -> wajib DITOLAK (tidak boleh di-clamp ke 12.5%)
    res = evaluate_execution_quotes(buy_01, sell_01, None, None, cfg)
    assert not res.passed
    assert res.depth_loss_1_sol_pct is None
    assert res.status == "DEPTH_CLIFF_FAIL"


def test_amm_lp_retention_math_and_hard_stop_loss() -> None:
    # Harga naik 4x -> di AMM x*y=k tanpa tarikan LP, USD liquidity naik 2x (sqrt(4))
    assert compute_real_lp_retention_pct(20_000, 40_000, 50_000, 200_000) == 100.0
    # Jika harga tetap tapi LP turun 30% -> LP retention = 70% (< 80% DARURAT)
    assert compute_real_lp_retention_pct(20_000, 14_000, 50_000, 50_000) == 70.0

    pos = TrackedPosition(
        id="pos1",
        mint="BzPyyYCTmQNq2BcfQ4ANAvCYk54rnmQEXMFvFT8RhWMi",
        pair_address="Pair1",
        symbol="MCAT",
        name="Moon Cat",
        entry_mc=50_000.0,
        entry_price_usd=0.00005,
        entry_liq_usd=20_000.0,
        position_usd=200.0,
        hard_stop_pct=15.0,
        tp1_pct=45.0,
        tp2_pct=100.0,
        peak_mc=50_000.0,
    )
    # Slow bleed -20% (LP normal sesuai sqrt(0.8)) -> Wajib picu HARD_STOP_LOSS
    bleed_pair = _make_pair(
        market_cap=40_000.0,
        liquidity_usd=20_000.0 * math.sqrt(40_000.0 / 50_000.0),
    )
    signal, _, pnl, lp_ret, _, _ = evaluate_position_exit(pos, bleed_pair)
    assert signal == "HARD_STOP_LOSS"
    assert pnl == -20.0
    assert lp_ret == 100.0


def test_pumpfun_bonding_curve_and_protocol_exclusion() -> None:
    assert compute_pumpfun_bonding_progress_pct(30.0) == 0.0
    assert compute_pumpfun_bonding_progress_pct(72.5) == 50.0
    assert compute_pumpfun_bonding_progress_pct(115.0) == 100.0

    payload = build_subscribe_token_trade_payload(["BzPyyYCTmQNq2BcfQ4ANAvCYk54rnmQEXMFvFT8RhWMi", "bad"])
    assert payload == {
        "method": "subscribeTokenTrade",
        "keys": ["BzPyyYCTmQNq2BcfQ4ANAvCYk54rnmQEXMFvFT8RhWMi"],
    }

    # Raydium Authority harus diabaikan dari alert whale
    ignored = parse_pumpportal_trade_event(
        {
            "mint": "BzPyyYCTmQNq2BcfQ4ANAvCYk54rnmQEXMFvFT8RhWMi",
            "traderPublicKey": "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",
            "solAmount": 12.0,
            "txType": "buy",
        },
        sol_price_usd=180.0,
    )
    assert ignored is None


def test_sqlite_exit_guard_persistence() -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "test.db")
            store = ExitGuardStore(db)
            created = await store.add_position(
                mint="BzPyyYCTmQNq2BcfQ4ANAvCYk54rnmQEXMFvFT8RhWMi",
                symbol="MCAT",
                name="Moon Cat",
                entry_mc=50_000.0,
                entry_liq_usd=18_000.0,
                position_usd=250.0,
            )
            listed = await store.list_positions()
            assert len(listed) == 1
            assert listed[0].id == created.id
            assert await store.should_send_alert(created.mint, "ENTRY_READY", 30) is True
            assert await store.should_send_alert(created.mint, "ENTRY_READY", 30) is False

    asyncio.run(_run())


def test_sleeper_revival_aged_token_pre_ath_gets_full_score_and_fast_tp1() -> None:
    from bot.scoring import score_and_finalize

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    # Koin lahir 4 hari lalu, baru bangun dengan volume 5m 6x rata-rata 24h, belum dekat ATH
    aged_sleeper = _make_pair(
        market_cap=48_000.0,
        liquidity_usd=18_000.0,
        vol_m5=3_200.0,
        vol_h1=16_000.0,
        vol_h6=20_000.0,
        vol_h24=42_000.0,  # avg 5m = $145.8 -> vol_wake_5m_ratio = 21.9x, vol_h1_share = 38.1%
        buys_m5=18,
        sells_m5=9,
        buys_h1=65,
        sells_h1=40,
        buys_h24=140,
        sells_h24=110,
        price_change_m5=9.5,
        price_change_h1=24.0,
        price_change_h6=28.0,
        price_change_h24=35.0,
        pair_created_at_ms=now_ms - 4 * 24 * 60 * 60_000,  # usia 4 hari
        feed_sources=("gecko_trending_1h", "dex_pumpswap"),
    )
    sec = evaluate_security(aged_sleeper, _clean_rugcheck())
    at = evaluate_anti_top(aged_sleeper, cfg, now_ms=now_ms)
    ex = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.004"},
        {"outAmount": "98500000", "priceImpactPct": "0.005"},
        {"outAmount": "10000000", "priceImpactPct": "0.025"},
        {"outAmount": "940000000", "priceImpactPct": "0.025"},
        cfg,
    )
    audit = score_and_finalize(aged_sleeper, sec, at, ex, cfg)

    assert at.passed
    assert at.is_sleeper_revival is True
    assert at.vol_wake_5m_ratio >= 3.5
    assert audit.verdict == "ENTRY_READY"
    assert audit.pillars[4].score == 10  # Skor penuh Pilar 5 (5 revival + 5 multi-feed)
    assert audit.trade_plan is not None
    assert audit.trade_plan.tp1_pct == 30.0  # Target realistis puluhan persen sebelum ATH
    assert audit.trade_plan.tp2_pct == 65.0
    assert audit.trade_plan.hard_stop_pct == 15.0


def test_aged_token_already_near_ath_is_blocked_to_watch_pullback() -> None:
    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    # Koin usia 4 hari tapi sudah naik +210% dalam 6h / +380% dalam 24h (zona ATH lokal)
    near_ath = _make_pair(
        market_cap=52_000.0,
        liquidity_usd=19_000.0,
        vol_m5=4_000.0,
        vol_h1=20_000.0,
        vol_h6=85_000.0,
        vol_h24=140_000.0,
        buys_m5=20,
        sells_m5=10,
        buys_h1=80,
        sells_h1=45,
        buys_h24=240,
        sells_h24=180,
        price_change_m5=8.0,
        price_change_h1=35.0,
        price_change_h6=210.0,
        price_change_h24=380.0,
        pair_created_at_ms=now_ms - 4 * 24 * 60 * 60_000,
    )
    at = evaluate_anti_top(near_ath, cfg, now_ms=now_ms)
    assert not at.passed
    assert at.wait_dip_only is True
    assert at.is_sleeper_revival is False
    assert any(c.id == "pre_ath_extension" and not c.passed for c in at.checks)


def test_vercel_env_auto_tmp_path_and_cron_secret_auth() -> None:
    from api.scan import is_authorized_cron_request
    from bot.storage import validate_upstash_rest_url

    old_vercel = os.environ.get("VERCEL")
    old_db = os.environ.get("DB_PATH")
    try:
        os.environ["VERCEL"] = "1"
        os.environ["DB_PATH"] = "./data/corridor_desk.db"
        vcfg = BotConfig.from_env()
        assert vcfg.is_vercel is True
        assert vcfg.db_path == "/tmp/corridor_desk.db"
    finally:
        if old_vercel is None:
            os.environ.pop("VERCEL", None)
        else:
            os.environ["VERCEL"] = old_vercel
        if old_db is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = old_db

    # CRON_SECRET auth checks (fail-closed)
    assert is_authorized_cron_request("my-secret-123", "Bearer my-secret-123", "") is True
    assert is_authorized_cron_request("my-secret-123", "", "my-secret-123") is True
    assert is_authorized_cron_request("my-secret-123", "Bearer wrong", "") is False
    assert is_authorized_cron_request("", "Bearer anything", "") is False

    # Upstash URL SSRF/HTTPS validation
    assert validate_upstash_rest_url("https://happy-cat-12345.upstash.io/") == "https://happy-cat-12345.upstash.io"
    assert validate_upstash_rest_url("http://happy-cat-12345.upstash.io") is None
    assert validate_upstash_rest_url("https://127.0.0.1:8080") is None
    assert validate_upstash_rest_url("https://169.254.169.254/latest") is None


def test_alert_cooldown_release_and_upstash_fail_open() -> None:
    from bot.storage import UpstashExitGuardStore

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ExitGuardStore(os.path.join(tmp, "cd.db"))
            mint = "CYhq3NsNoYwQN2T4tZrscyzp4NCJft76sBPFf9Shpump"
            assert await store.should_send_alert(mint, "ENTRY_READY", 30) is True
            assert await store.should_send_alert(mint, "ENTRY_READY", 30) is False
            # Jika Telegram gagal kirim -> release cooldown agar bisa dicoba lagi
            await store.release_alert_cooldown(mint, "ENTRY_READY")
            assert await store.should_send_alert(mint, "ENTRY_READY", 30) is True

        # Simulasi Upstash error/timeout -> wajib fail-open (True), sedangkan NX hit (True, None) -> False
        up = UpstashExitGuardStore("https://demo-redis.upstash.io", "token-xyz")

        async def _fake_err(*_args):
            return (False, None)

        async def _fake_exists(*_args):
            return (True, None)

        async def _fake_ok(*_args):
            return (True, "OK")

        up._cmd_with_status = _fake_err  # type: ignore[method-assign]
        assert await up.should_send_alert("mintA", "ENTRY_READY", 30) is True

        up._cmd_with_status = _fake_exists  # type: ignore[method-assign]
        assert await up.should_send_alert("mintA", "ENTRY_READY", 30) is False

        up._cmd_with_status = _fake_ok  # type: ignore[method-assign]
        assert await up.should_send_alert("mintA", "ENTRY_READY", 30) is True

    asyncio.run(_run())


def test_pumpswap_dynamic_amm_vault_excluded_via_known_accounts_and_markets() -> None:
    """Reproduksi koin Holders: vault Pump Fun AMM (14.77% supply) tidak boleh diveto sebagai Whale."""
    rc = _clean_rugcheck()
    rc["totalHolders"] = 16_886
    rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "LBgqGiqxPumpAmmPoolVault11111111111111111111",
            "lp": {"lpLockedPct": 100.0, "lpLockedUSD": 20700},
        }
    ]
    rc["knownAccounts"] = {
        "LBgqGiqxPumpAmmPoolVault11111111111111111111": {"name": "Pump Fun AMM", "type": "AMM"},
    }
    rc["topHolders"] = [
        {"owner": "LBgqGiqxPumpAmmPoolVault11111111111111111111", "pct": 14.77},
        {"owner": "HolderA11111111111111111111111111111111111", "pct": 4.10},
        {"owner": "HolderB11111111111111111111111111111111111", "pct": 3.05},
        {"owner": "HolderC11111111111111111111111111111111111", "pct": 2.20},
        {"owner": "HolderD11111111111111111111111111111111111", "pct": 1.45},
    ]
    pair = _make_pair(market_cap=74_000.0, liquidity_usd=20_700.0)
    res = evaluate_security(pair, rc)
    assert res.passed, f"Expected PumpSwap AMM vault to be excluded, got: {[c.detail for c in res.checks if not c.passed]}"
    assert res.top1_pct == 4.1
    assert res.total_holders == 16_886


def test_dead_coin_low_5m_velocity_is_hard_vetoed() -> None:
    """Reproduksi koin mati (DUVAL): Vol5m $549 dan tren -6.6% 1h wajib kena HARD VETO."""
    now_ms = 1_750_000_000_000
    dead_pair = _make_pair(
        market_cap=58_000.0,
        liquidity_usd=19_000.0,
        vol_m5=549.0,
        vol_h1=4_200.0,
        vol_h24=18_000.0,
        buys_m5=4,
        sells_m5=3,
        price_change_m5=-2.1,
        price_change_h1=-6.6,
        pair_created_at_ms=now_ms - 45 * 60_000,
    )
    res = evaluate_anti_top(dead_pair, BotConfig(), now_ms=now_ms)
    assert not res.passed
    assert not res.wait_dip_only  # Harus HARD VETO, bukan WATCH_PULLBACK
    assert any(c.id == "orderflow_quality" and not c.passed and "lemah" in c.detail for c in res.checks)


def test_5m_wash_bot_tiny_ticket_is_hard_vetoed() -> None:
    """Reproduksi wash-bot (DONJENSEN): 885 tx dalam 5 menit tapi volume cuma $1,901 ($2.15/tx) wajib VETO."""
    now_ms = 1_750_000_000_000
    wash_pair = _make_pair(
        market_cap=65_000.0,
        liquidity_usd=21_000.0,
        vol_m5=1_901.0,
        vol_h1=28_000.0,
        vol_h24=52_000.0,
        buys_m5=450,
        sells_m5=435,
        price_change_m5=4.0,
        price_change_h1=15.0,
        pair_created_at_ms=now_ms - 50 * 60_000,
    )
    res = evaluate_anti_top(wash_pair, BotConfig(), now_ms=now_ms)
    assert not res.passed
    assert not res.wait_dip_only
    assert res.avg_ticket_5m_usd < 18.0
    assert any(c.id == "orderflow_quality" and not c.passed and "wash-bot" in c.detail for c in res.checks)


def test_whale_absorption_rising_price_passes_anti_top() -> None:
    """Reproduksi koin 4CHAN/PERRO: 104B/119S (46.6% buy count) tapi harga +8.2% 5m & Vol5m besar = Whale Absorption."""
    now_ms = 1_750_000_000_000
    whale_pair = _make_pair(
        market_cap=266_000.0,
        liquidity_usd=39_000.0,
        vol_m5=51_000.0,
        vol_h1=420_000.0,
        vol_h24=1_200_000.0,
        buys_m5=104,
        sells_m5=119,  # 46.6% buy tx count (banyak retail TP kecil, whale makan beli besar)
        buys_h1=2400,
        sells_h1=2111,  # 53.2% buy tx count 1h
        buys_h24=5200,
        sells_h24=4800,
        price_change_m5=8.2,
        price_change_h1=185.0,
        price_change_h6=190.0,
        price_change_h24=210.0,
        pair_created_at_ms=now_ms - 3 * 60 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_pumpswap"),
    )
    res = evaluate_anti_top(whale_pair, BotConfig(), now_ms=now_ms)
    assert res.passed, f"Expected Whale Absorption runner to pass, got: {[c.detail for c in res.checks if not c.passed]}"
    assert res.whale_absorption is True
    assert res.corridor_id == "CORRIDOR_C_EXPANSION"


def test_fresh_overextended_coin_and_dying_volume_are_blocked() -> None:
    """Koin baru (35 menit) yg sudah naik +165% 1h atau volumenya sekarat (accel < 0.55x) wajib diblokir."""
    now_ms = 1_750_000_000_000
    cfg = BotConfig()

    # 1. Koin muda 35m non-viral (Vol5m $8.5K, Vol1h $60K) sudah +165% 1h -> melampaui batas fresh +115% -> WAIT_DIP!
    overextended_fresh = _make_pair(
        market_cap=88_000.0,
        liquidity_usd=22_000.0,
        vol_m5=8_500.0,
        vol_h1=60_000.0,
        price_change_m5=6.0,
        price_change_h1=165.0,
        pair_created_at_ms=now_ms - 35 * 60_000,
    )
    res_peak = evaluate_anti_top(overextended_fresh, cfg, now_ms=now_ms)
    assert not res_peak.passed
    assert any(c.id == "parabolic_cap" and not c.passed for c in res_peak.checks)

    # 2. Koin usia 50m yg Vol1h $180K ($15K/5m) tapi Vol5m anjlok ke $8,100 (accel 0.54x & < $12K) -> HARD VETO!
    dying_vol = _make_pair(
        market_cap=68_000.0,
        liquidity_usd=20_000.0,
        vol_m5=8_100.0,
        vol_h1=180_000.0,
        price_change_m5=2.0,
        price_change_h1=45.0,
        pair_created_at_ms=now_ms - 50 * 60_000,
    )
    res_dying = evaluate_anti_top(dying_vol, cfg, now_ms=now_ms)
    assert not res_dying.passed
    assert not res_dying.wait_dip_only
    assert res_dying.vol_m5_accel_ratio < 0.55
    assert any(c.id == "orderflow_quality" and not c.passed and "sekarat" in c.detail for c in res_dying.checks)


def test_ohlcv_blowoff_top_and_volume_exhaustion_are_hard_vetoed() -> None:
    """Layer 2B OHLCV 5m: jarum pucuk blow-off (wick >= 48% + DD >= 10%) dan bensin habis wajib HARD VETO."""
    from bot.structure import evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    pair = _make_pair(
        market_cap=110_000.0,
        liquidity_usd=26_000.0,
        vol_m5=9_000.0,
        vol_h1=95_000.0,
        price_change_m5=5.0,
        price_change_h1=92.0,
        pair_created_at_ms=now_ms - 55 * 60_000,
    )
    at = evaluate_anti_top(pair, cfg, now_ms=now_ms)
    assert at.passed

    # Candle 5m [ts, O, H, L, C, V]: lonjakan besar lalu wick atas panjang (High 0.0020, Close 0.00145) & vol anjlok
    blowoff_candles = [
        [1, 0.0008, 0.0010, 0.00078, 0.00098, 45_000],
        [2, 0.00098, 0.00135, 0.00095, 0.00130, 80_000],
        [3, 0.00130, 0.00190, 0.00128, 0.00178, 120_000],  # peak candle vol
        [4, 0.00178, 0.00205, 0.00150, 0.00162, 28_000],   # wick atas 51% + DD 21% + vol collapse!
        [5, 0.00162, 0.00172, 0.00152, 0.00158, 18_000],
    ]
    st = evaluate_candle_structure(pair, at, blowoff_candles, [], cfg)
    assert not st.passed
    assert not st.wait_dip_only  # HARD VETO!
    assert st.regime == "EXHAUSTION_TOP"


def test_daily_consolidation_distinguishes_bullish_accumulation_vs_bearish_distribution() -> None:
    """Layer 2B Daily Classifier: wajib meloloskan konsolidasi AKUMULASI (naik) & menolak DISTRIBUSI (turun)."""
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()

    # --- KASUS A: KOIN HARIAN (3 HARI) KONSOLIDASI AKUMULASI (AKAN NAIK) ---
    # Box ketat ~22%, Higher Lows (low naik dari 0.00100 -> 0.00108), volume hijau dominan, wick atas kecil,
    # candle terakhir breakout di posisi ~104% box dengan ekspansi volume 2.8x!
    bullish_1h = [
        [1, 0.00105, 0.00116, 0.00100, 0.00104, 4_200],
        [2, 0.00104, 0.00114, 0.00101, 0.00110, 5_100],
        [3, 0.00110, 0.00118, 0.00104, 0.00107, 3_600],
        [4, 0.00107, 0.00115, 0.00103, 0.00112, 4_800],
        [5, 0.00112, 0.00120, 0.00108, 0.00116, 5_500],  # paruh ke-2: Higher Low (0.00108 > 0.00100)
        [6, 0.00116, 0.00121, 0.00110, 0.00114, 3_200],  # koreksi ringan volume kecil
        [7, 0.00114, 0.00121, 0.00111, 0.00119, 6_400],  # akumulasi hijau
        [8, 0.00119, 0.00122, 0.00114, 0.00120, 6_800],
        [9, 0.00120, 0.00125, 0.00118, 0.00123, 16_500],  # BREAKOUT bersih di atas box (pos ~104%, vol 3.4x)
    ]
    bull_pair = _make_pair(
        market_cap=115_000.0,
        liquidity_usd=28_000.0,
        vol_m5=4_500.0,
        vol_h1=32_000.0,
        vol_h6=62_000.0,
        vol_h24=105_000.0,
        buys_m5=28,
        sells_m5=15,
        buys_h1=130,
        sells_h1=82,
        buys_h6=320,
        sells_h6=220,  # 59.3% buy 6h -> akumulasi nyata!
        buys_h24=720,
        sells_h24=580,
        price_change_m5=5.5,
        price_change_h1=14.0,
        price_change_h6=18.0,
        price_change_h24=24.0,
        pair_created_at_ms=now_ms - 3 * 24 * 60 * 60_000,
        feed_sources=("gecko_trending_6h", "dex_pumpswap"),
    )
    sec_b = evaluate_security(bull_pair, _clean_rugcheck())
    at_b = evaluate_anti_top(bull_pair, cfg, now_ms=now_ms)
    st_b = evaluate_candle_structure(bull_pair, at_b, [], bullish_1h, cfg)
    ex_b = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.004"},
        {"outAmount": "98600000", "priceImpactPct": "0.005"},
        {"outAmount": "10000000", "priceImpactPct": "0.020"},
        {"outAmount": "945000000", "priceImpactPct": "0.022"},
        cfg,
    )
    audit_b = score_and_finalize(bull_pair, sec_b, at_b, ex_b, cfg, structure=st_b)
    assert at_b.passed, f"Bullish daily anti_top failed: {[c.detail for c in at_b.checks if not c.passed]}"
    assert st_b.passed, f"Bullish daily structure failed: {[c.detail for c in st_b.checks if not c.passed]}"
    assert st_b.regime == "BULLISH_CONSOLIDATION_BREAKOUT"
    assert audit_b.verdict == "ENTRY_READY"
    assert audit_b.total_score >= cfg.min_score

    # --- KASUS B: KOIN HARIAN (3 HARI) KONSOLIDASI DISTRIBUSI (AKAN TURUN) ---
    # Lower Highs, wick atas panjang (> 45%), volume merah besar, harga duduk di bawah box (pos ~20%) -> HARD VETO!
    bearish_1h = [
        [1, 0.00125, 0.00145, 0.00120, 0.00126, 9_500],   # wick atas panjang
        [2, 0.00126, 0.00142, 0.00118, 0.00121, 12_000],  # merah volume besar
        [3, 0.00121, 0.00136, 0.00117, 0.00119, 11_000],  # lower high + merah
        [4, 0.00119, 0.00130, 0.00115, 0.00118, 8_500],
        [5, 0.00118, 0.00126, 0.00113, 0.00114, 13_000],  # lower high + merah berat
        [6, 0.00114, 0.00125, 0.00112, 0.00113, 14_000],  # wick atas panjang
        [7, 0.00113, 0.00123, 0.00111, 0.00112, 12_500],  # wick atas panjang + merah
        [8, 0.00112, 0.00121, 0.00110, 0.00111, 13_500],  # distribusi terus
        [9, 0.00111, 0.00122, 0.00110, 0.00114, 7_500],   # dead-cat bounce kecil di bawah box (wick 67%!)
    ]
    bear_pair = _make_pair(
        market_cap=110_000.0,
        liquidity_usd=27_000.0,
        vol_m5=3_500.0,
        vol_h1=28_000.0,
        vol_h6=85_000.0,
        vol_h24=180_000.0,
        buys_m5=20,
        sells_m5=15,
        buys_h1=90,
        sells_h1=88,
        buys_h6=210,
        sells_h6=270,  # 43.8% buy 6h -> distribusi turun!
        buys_h24=600,
        sells_h24=650,
        price_change_m5=2.5,
        price_change_h1=1.0,
        price_change_h6=-8.0,
        price_change_h24=-14.0,
        pair_created_at_ms=now_ms - 3 * 24 * 60 * 60_000,
    )
    at_bear = evaluate_anti_top(bear_pair, cfg, now_ms=now_ms)
    st_bear = evaluate_candle_structure(bear_pair, at_bear, [], bearish_1h, cfg)
    assert not st_bear.passed
    assert not st_bear.wait_dip_only  # Wajib HARD VETO (bukan WAIT_DIP!)
    assert st_bear.regime == "BEARISH_DISTRIBUTION"
    assert not at_bear.passed  # Juga kena veto 6h sell bleed di Layer 2A!


def test_zero_replay_passes_all_three_golden_entries_with_smart_viral_pareto() -> None:
    """Replay forensik $Zero (DTSkmo3s...pump) pada 3 titik Golden Entry sebelum terbang ke $1.30M!"""
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure
    from bot.telegram_notifier import format_entry_alert

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.003"},
        {"outAmount": "98800000", "priceImpactPct": "0.004"},
        {"outAmount": "10000000", "priceImpactPct": "0.015"},
        {"outAmount": "955000000", "priceImpactPct": "0.018"},
        cfg,
    )

    def _zero_rc(holders: int) -> dict:
        return {
            "rugged": False,
            "score_normalised": 1,
            "totalHolders": holders,
            "creator": "DevZero1111111111111111111111111111111111111",
            "token": {"mintAuthority": None, "freezeAuthority": None},
            "token_extensions": {},
            "risks": [],
            "markets": [
                {
                    "marketType": "pump_fun_amm",
                    "pubkey": "PumpAmmZero11111111111111111111111111111111",
                    "lp": {"lpLockedPct": 100.0, "lpLockedUSD": 76_748, "baseUSD": 38_000, "quoteUSD": 38_000},
                },
                {
                    "marketType": "meteoraDlmm",
                    "pubkey": "MetZeroA11111111111111111111111111111111111",
                    "lp": {"lpLockedPct": 0.0, "lpLockedUSD": 0, "baseUSD": 14_000, "quoteUSD": 14_000},
                },
            ],
            "knownAccounts": {
                "PumpAmmZero11111111111111111111111111111111": {"name": "Pump Fun AMM", "type": "AMM"},
            },
            "topHolders": [
                {"owner": "Czrp1c6Whale1111111111111111111111111111111", "pct": 10.30, "insider": False},
                {"owner": "PumpAmmZero11111111111111111111111111111111", "pct": 4.71, "insider": False},
                {"owner": "HolderZ311111111111111111111111111111111111", "pct": 3.35, "insider": False},
                {"owner": "HolderZ411111111111111111111111111111111111", "pct": 1.78, "insider": False},
                {"owner": "HolderZ511111111111111111111111111111111111", "pct": 1.40, "insider": False},
                {"owner": "HolderZ611111111111111111111111111111111111", "pct": 1.25, "insider": False},
            ],
        }

    # --- GOLDEN ENTRY #1: $244K (age 20m, 1h +740%, pause sehat 5m +0.3%, Vol5m $110K) ---
    zero_e1 = _make_pair(
        mint="DTSkmo3sCCKLCh91dJLiWCpwcKtK3yDBZMqZGSV1pump",
        symbol="Zero",
        name="ZeroSumEnjoyer",
        market_cap=244_000.0,
        liquidity_usd=42_000.0,
        vol_m5=110_000.0,
        vol_h1=480_000.0,
        vol_h24=480_000.0,
        buys_m5=320,
        sells_m5=290,
        buys_h1=1_800,
        sells_h1=1_400,
        buys_h24=1_800,
        sells_h24=1_400,
        price_change_m5=0.3,
        price_change_h1=740.0,
        price_change_h24=740.0,
        pair_created_at_ms=now_ms - 20 * 60_000,
        feed_sources=("gecko_trending_5m", "gecko_trending_1h", "dex_pumpswap"),
        pool_count=3,
        is_boosted=False,
    )
    candles_e1 = [
        [1, 0.000029, 0.000055, 0.000029, 0.000049, 62_000],
        [2, 0.000049, 0.000072, 0.000046, 0.000057, 106_000],
        [3, 0.000057, 0.000175, 0.000056, 0.000168, 131_000],
        [4, 0.000168, 0.000255, 0.000165, 0.000243, 173_000],
        [5, 0.000243, 0.000265, 0.000215, 0.000244, 110_000],  # Pause sehat, upWick ~23%
    ]
    sec1 = evaluate_security(zero_e1, _zero_rc(1_450), now_ms=now_ms)
    at1 = evaluate_anti_top(zero_e1, cfg, now_ms=now_ms)
    st1 = evaluate_candle_structure(zero_e1, at1, candles_e1, [], cfg)
    audit1 = score_and_finalize(zero_e1, sec1, at1, exec_ok, cfg, structure=st1)
    assert sec1.passed and sec1.clean_viral_pareto and sec1.pareto_status == "VIRAL_PARETO_CLEAN"
    assert at1.passed and at1.is_viral_velocity
    assert st1.passed
    assert audit1.verdict == "ENTRY_READY"
    assert audit1.total_score >= 82

    # --- GOLDEN ENTRY #2: $267K (age 45m, pullback -40% dr $443K, Vol5m $50K, accel 0.43x, reclaim hijau!) ---
    zero_e2 = _make_pair(
        mint="DTSkmo3sCCKLCh91dJLiWCpwcKtK3yDBZMqZGSV1pump",
        symbol="Zero",
        name="ZeroSumEnjoyer",
        market_cap=267_000.0,
        liquidity_usd=45_000.0,
        vol_m5=50_000.0,
        vol_h1=1_400_000.0,  # avg 5m = $116.7K -> accel 0.43x (kontraksi pullback sehat!)
        vol_h24=1_400_000.0,
        buys_m5=210,
        sells_m5=180,
        buys_h1=4_200,
        sells_h1=3_600,
        buys_h24=4_200,
        sells_h24=3_600,
        price_change_m5=6.8,
        price_change_h1=820.0,
        price_change_h24=820.0,
        pair_created_at_ms=now_ms - 45 * 60_000,
        feed_sources=("gecko_trending_5m", "gecko_trending_1h", "gecko_trending_6h", "dex_pumpswap"),
        pool_count=4,
        is_boosted=False,
    )
    candles_e2 = [
        [1, 0.000168, 0.000255, 0.000165, 0.000244, 173_000],
        [2, 0.000244, 0.000380, 0.000235, 0.000360, 195_000],
        [3, 0.000360, 0.000443, 0.000340, 0.000410, 220_000],  # Peak $443K
        [4, 0.000410, 0.000415, 0.000310, 0.000320, 115_000],  # Pullback leg 1
        [5, 0.000320, 0.000325, 0.000248, 0.000250, 62_000],   # Higher Low di $248K (> $165K)
        [6, 0.000250, 0.000270, 0.000249, 0.000267, 50_000],   # Reclaim hijau (upWick ~14%)!
    ]
    sec2 = evaluate_security(zero_e2, _zero_rc(2_800), now_ms=now_ms)
    at2 = evaluate_anti_top(zero_e2, cfg, now_ms=now_ms)
    st2 = evaluate_candle_structure(zero_e2, at2, candles_e2, [], cfg)
    audit2 = score_and_finalize(zero_e2, sec2, at2, exec_ok, cfg, structure=st2)
    assert at2.passed and at2.is_pullback_contraction_ok and at2.vol_m5_accel_ratio < 0.55
    assert st2.passed and st2.regime == "PULLBACK_RECLAIM"
    assert audit2.verdict == "ENTRY_READY"
    alert_text = format_entry_alert(audit2)
    assert "5 Bukti Bahan Bakar Kenaikan" in alert_text
    assert "4 pool aktif" in alert_text

    # --- GOLDEN ENTRY #3: $580K Corridor D Viral Base (age 95m, Vol1h $520K, Liq $62K, Holders 4,800) ---
    zero_e3 = _make_pair(
        mint="DTSkmo3sCCKLCh91dJLiWCpwcKtK3yDBZMqZGSV1pump",
        symbol="Zero",
        name="ZeroSumEnjoyer",
        market_cap=580_000.0,
        liquidity_usd=62_000.0,
        vol_m5=42_000.0,
        vol_h1=520_000.0,
        vol_h24=2_400_000.0,
        buys_m5=185,
        sells_m5=145,
        buys_h1=2_100,
        sells_h1=1_800,
        buys_h24=7_200,
        sells_h24=6_100,
        price_change_m5=3.5,
        price_change_h1=140.0,
        price_change_h24=1_900.0,
        pair_created_at_ms=now_ms - 95 * 60_000,
        feed_sources=("gecko_trending_5m", "gecko_trending_1h", "gecko_trending_6h", "dex_pumpswap"),
        pool_count=4,
        is_boosted=False,
    )
    candles_e3 = [
        [1, 0.000540, 0.000575, 0.000530, 0.000560, 48_000],
        [2, 0.000560, 0.000585, 0.000548, 0.000558, 39_000],
        [3, 0.000558, 0.000580, 0.000552, 0.000565, 36_000],
        [4, 0.000565, 0.000590, 0.000560, 0.000580, 42_000],
    ]
    sec3 = evaluate_security(zero_e3, _zero_rc(4_800), now_ms=now_ms)
    at3 = evaluate_anti_top(zero_e3, cfg, now_ms=now_ms)
    st3 = evaluate_candle_structure(zero_e3, at3, candles_e3, [], cfg)
    audit3 = score_and_finalize(zero_e3, sec3, at3, exec_ok, cfg, structure=st3)
    assert sec3.passed
    assert at3.passed and at3.corridor_id == "CORRIDOR_D_VIRAL_BASE" and at3.is_corridor_d_viral_base
    assert st3.passed
    assert audit3.verdict == "ENTRY_READY"


def test_weak_mediocre_launch_and_unqualified_corridor_d_are_hard_vetoed() -> None:
    """v4: Koin lemah ($3.2K/5m, 120H), koin $540K non-viral, & Top1=10.3% berisiko wajib HARD VETO!"""
    now_ms = 1_750_000_000_000
    cfg = BotConfig()

    # 1. Koin lemah/sepi yg dulu lolos v3 -> wajib HARD VETO di Layer 1 & Layer 2A v4!
    weak_pair = _make_pair(
        market_cap=65_000.0,
        liquidity_usd=18_000.0,
        vol_m5=3_200.0,
        vol_h1=22_000.0,
        vol_h24=26_000.0,
        price_change_m5=5.0,
        price_change_h1=45.0,
        pair_created_at_ms=now_ms - 35 * 60_000,
    )
    weak_rc = _clean_rugcheck()
    weak_rc["totalHolders"] = 120
    sec_w = evaluate_security(weak_pair, weak_rc, now_ms=now_ms)
    at_w = evaluate_anti_top(weak_pair, cfg, now_ms=now_ms)
    assert not sec_w.passed  # Holders 120 < 220!
    assert not at_w.passed and not at_w.wait_dip_only  # Vol5m $3.2K < $8K & Vol1h $22K < $55K -> HARD VETO!

    # 2. Koin $540K biasa tanpa volume viral base -> wajib HARD VETO (tidak boleh masuk Corridor D)
    fake_d = _make_pair(
        market_cap=540_000.0,
        liquidity_usd=28_000.0,
        vol_m5=9_000.0,
        vol_h1=95_000.0,
        vol_h24=240_000.0,
        price_change_m5=4.0,
        price_change_h1=30.0,
        pair_created_at_ms=now_ms - 180 * 60_000,
    )
    at_d = evaluate_anti_top(fake_d, cfg, now_ms=now_ms)
    assert not at_d.passed and not at_d.wait_dip_only and not at_d.is_corridor_d_viral_base

    # 3. Top1 = 10.3% pada koin berisiko (RC score=20 / holders=350) -> TIDAK boleh dapat Smart Viral Pareto!
    risky_rc = _clean_rugcheck()
    risky_rc["score_normalised"] = 20
    risky_rc["totalHolders"] = 350
    risky_rc["topHolders"] = [
        {"owner": "WhaleBad11111111111111111111111111111111111", "pct": 10.30},
        {"owner": "HolderB11111111111111111111111111111111111", "pct": 3.00},
        {"owner": "HolderC11111111111111111111111111111111111", "pct": 2.10},
    ]
    sec_r = evaluate_security(_make_pair(), risky_rc, now_ms=now_ms)
    assert not sec_r.passed
    assert not sec_r.clean_viral_pareto
    assert sec_r.pareto_status == "WHALE_CONCENTRATED"


def test_pair_hyper_viral_green_absorption_and_fasttrack_passes_v41() -> None:
    """Replay forensik PAIR (32rBxcFj...pump): lolos di menit 17 (Fast-Track + 1m OHLCV) & menit 23 (Green Viral Absorption wick 59%)."""
    from bot.scoring import score_and_finalize
    from bot.structure import aggregate_1m_to_3m_candles, evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.003"},
        {"outAmount": "98800000", "priceImpactPct": "0.004"},
        {"outAmount": "10000000", "priceImpactPct": "0.015"},
        {"outAmount": "955000000", "priceImpactPct": "0.018"},
        cfg,
    )
    pair_rc = _clean_rugcheck()
    pair_rc["score_normalised"] = 1
    pair_rc["totalHolders"] = 1_972
    pair_rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "qkiYfkcm2QGfpNbEpuXvA5wiXq4F6ZdUWnZk2Y19cym",
            "lp": {"lpLockedPct": 100.0, "lpLockedUSD": 26_786, "baseUSD": 13_400, "quoteUSD": 13_400},
        }
    ]
    pair_rc["topHolders"] = [
        {"owner": "qkiYfkcm2QGfpNbEpuXvA5wiXq4F6ZdUWnZk2Y19cym", "pct": 9.99},
        {"owner": "HolderP1111111111111111111111111111111111111", "pct": 4.37},
        {"owner": "HolderP2111111111111111111111111111111111111", "pct": 2.40},
        {"owner": "HolderP3111111111111111111111111111111111111", "pct": 2.36},
        {"owner": "HolderP4111111111111111111111111111111111111", "pct": 2.27},
        {"owner": "HolderP5111111111111111111111111111111111111", "pct": 1.96},
    ]

    # --- KASUS A: PAIR pada menit ke-23 (5 candle 5m HIJAU beruntun, wick 55-59%, GreenVol 85%, Vol5m $72.9K) ---
    pair_23m = _make_pair(
        mint="32rBxcFjCFnyqZ41CEPM5AL67X1dcw8w83vZt6Kxpump",
        pair_address="qkiYfkcm2QGfpNbEpuXvA5wiXq4F6ZdUWnZk2Y19cym",
        symbol="PAIR",
        name="Paircoin",
        market_cap=128_731.0,
        liquidity_usd=25_984.0,
        vol_m5=72_920.0,
        vol_h1=363_250.0,
        vol_h24=363_250.0,
        buys_m5=1_060,
        sells_m5=800,
        buys_h1=5_543,
        sells_h1=4_215,
        buys_h24=5_543,
        sells_h24=4_215,
        price_change_m5=-0.8,
        price_change_h1=351.0,
        price_change_h24=351.0,
        pair_created_at_ms=now_ms - 23 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_token_profiles"),
    )
    pair_candles_5m = [
        [1, 0.0000282, 0.0000528, 0.0000173, 0.0000493, 48_826],
        [2, 0.0000493, 0.0001135, 0.0000450, 0.0000682, 102_114],
        [3, 0.0000682, 0.0001293, 0.0000582, 0.0001125, 77_341],
        [4, 0.0001125, 0.0001608, 0.0000994, 0.0001265, 142_239],  # HIJAU +12.5%, wick 56%
        [5, 0.0001265, 0.0001549, 0.0001131, 0.0001326, 28_318],   # HIJAU +4.8%, wick 53%
    ]
    sec23 = evaluate_security(pair_23m, pair_rc, now_ms=now_ms)
    at23 = evaluate_anti_top(pair_23m, cfg, now_ms=now_ms)
    st23 = evaluate_candle_structure(pair_23m, at23, pair_candles_5m, [], cfg)
    audit23 = score_and_finalize(pair_23m, sec23, at23, exec_ok, cfg, structure=st23)
    assert sec23.passed
    assert at23.passed and at23.is_viral_velocity
    assert st23.passed, f"PAIR 23m green viral absorption should pass, got: {[c.detail for c in st23.checks if not c.passed]}"
    assert audit23.verdict == "ENTRY_READY"

    # --- KASUS B: PAIR pada menit ke-8 (Early Fast-Track 6-9m + agregasi candle 1m->2m) ---
    pair_8m = _make_pair(
        mint="32rBxcFjCFnyqZ41CEPM5AL67X1dcw8w83vZt6Kxpump",
        pair_address="qkiYfkcm2QGfpNbEpuXvA5wiXq4F6ZdUWnZk2Y19cym",
        symbol="PAIR",
        name="Paircoin",
        market_cap=115_000.0,
        liquidity_usd=24_500.0,
        vol_m5=68_000.0,
        vol_h1=240_000.0,
        vol_h24=240_000.0,
        buys_m5=950,
        sells_m5=720,
        buys_h1=3_800,
        sells_h1=2_900,
        buys_h24=3_800,
        sells_h24=2_900,
        price_change_m5=12.0,
        price_change_h1=310.0,
        price_change_h24=310.0,
        pair_created_at_ms=now_ms - 8 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_token_profiles"),
    )
    candles_1m = [
        [i, 0.000045 + i * 0.000007, 0.000048 + i * 0.0000075, 0.000043 + i * 0.0000068, 0.000047 + i * 0.0000072, 16_000]
        for i in range(8)
    ]
    synth_2m = aggregate_1m_to_3m_candles(candles_1m)
    assert len(synth_2m) == 4

    at8 = evaluate_anti_top(pair_8m, cfg, now_ms=now_ms)
    sec8 = evaluate_security(pair_8m, pair_rc, now_ms=now_ms, require_hyper_viral_holders=at8.is_hyper_viral_fasttrack)
    st8 = evaluate_candle_structure(pair_8m, at8, synth_2m, [], cfg)
    audit8 = score_and_finalize(pair_8m, sec8, at8, exec_ok, cfg, structure=st8)
    assert at8.passed and at8.is_hyper_viral_fasttrack
    assert sec8.passed
    assert st8.passed
    assert audit8.verdict == "ENTRY_READY"

    # Pastikan koin < 10m yang holder sedikit (300H < 500H) DITOLAK di Layer 1 meski lolos Fast-Track L2A
    low_h_rc = dict(pair_rc)
    low_h_rc["totalHolders"] = 300
    sec_low = evaluate_security(pair_8m, low_h_rc, now_ms=now_ms, require_hyper_viral_holders=True)
    assert not sec_low.passed


def test_duk_steady_organic_climber_and_partial_candle_fix_passes_v41() -> None:
    """Replay forensik duk (DG2EJSEt...pump): Steady Organic Climber ($6.9K/5m, $109K/1h) & partial candle terakhir tidak salah VETO."""
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.004"},
        {"outAmount": "98600000", "priceImpactPct": "0.005"},
        {"outAmount": "10000000", "priceImpactPct": "0.018"},
        {"outAmount": "950000000", "priceImpactPct": "0.020"},
        cfg,
    )
    duk_pair = _make_pair(
        mint="DG2EJSEtPBge5F7zBCTZG78p27LTCiq8tUkJ39qupump",
        pair_address="4XVReVDHQDFUM6FfvTmo7FdmEq7ZGWxZ1Jhj7qVA68wx",
        symbol="duk",
        name="duk",
        market_cap=119_887.0,
        liquidity_usd=27_151.0,
        vol_m5=6_982.0,
        vol_h1=109_288.0,
        vol_h6=199_026.0,
        vol_h24=199_026.0,
        buys_m5=76,
        sells_m5=58,
        buys_h1=1_620,
        sells_h1=1_151,
        buys_h6=2_200,
        sells_h6=1_580,
        buys_h24=2_200,
        sells_h24=1_580,
        price_change_m5=8.0,
        price_change_h1=156.0,
        price_change_h6=326.0,
        price_change_h24=326.0,
        pair_created_at_ms=now_ms - 220 * 60_000,
        feed_sources=("watchlist_rescan", "gecko_trending_5m_p2"),
    )
    duk_rc = _clean_rugcheck()
    duk_rc["score_normalised"] = 1
    duk_rc["totalHolders"] = 1_281
    duk_rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "4XVReVDHQDFUM6FfvTmo7FdmEq7ZGWxZ1Jhj7qVA68wx",
            "lp": {"lpLockedPct": 100.0, "lpLockedUSD": 26_685},
        }
    ]
    # Data candle 5m asli duk: candle terakhir baru jalan 2 menit (Vol=$1,871 << pair.vol_m5 $6,982)!
    duk_candles_5m = [
        [1, 0.0000390, 0.0000579, 0.0000324, 0.0000556, 7_871],
        [2, 0.0000556, 0.0001008, 0.0000487, 0.0000932, 13_246],
        [3, 0.0000932, 0.0001195, 0.0000783, 0.0001010, 26_975],
        [4, 0.0001010, 0.0001116, 0.0000896, 0.0000974, 15_528],
        [5, 0.0000974, 0.0001184, 0.0000833, 0.0000888, 11_092],
        [6, 0.0000888, 0.0000925, 0.0000775, 0.0000816, 7_226],
        [7, 0.0000816, 0.0000907, 0.0000765, 0.0000778, 5_478],
        [8, 0.0000778, 0.0000978, 0.0000776, 0.0000917, 2_971],
        [9, 0.0000917, 0.0001146, 0.0000903, 0.0001115, 3_693],
        [10, 0.0001115, 0.0001231, 0.0001100, 0.0001205, 1_871],  # Partial candle 2 menit!
    ]
    at_d = evaluate_anti_top(duk_pair, cfg, now_ms=now_ms)
    sec_d = evaluate_security(duk_pair, duk_rc, now_ms=now_ms, require_steady_climber_holders=at_d.is_steady_organic_climber)
    st_d = evaluate_candle_structure(duk_pair, at_d, duk_candles_5m, [], cfg)
    audit_d = score_and_finalize(duk_pair, sec_d, at_d, exec_ok, cfg, structure=st_d)

    assert at_d.passed and at_d.is_steady_organic_climber, f"duk L2A failed: {[c.detail for c in at_d.checks if not c.passed]}"
    assert sec_d.passed
    assert st_d.passed, f"duk L2B failed (partial candle bug?): {[c.detail for c in st_d.checks if not c.passed]}"
    assert audit_d.verdict == "ENTRY_READY"


def test_watchlist_auto_rescan_persistence_sqlite_and_upstash() -> None:
    """Verifikasi Watchlist Auto-Rescan (simpan, list, auto-prune kedaluwarsa, hapus) di SQLite & Upstash."""
    import time as _time
    from bot.storage import UpstashExitGuardStore

    async def _run() -> None:
        m1 = "DG2EJSEtPBge5F7zBCTZG78p27LTCiq8tUkJ39qupump"
        m2 = "32rBxcFjCFnyqZ41CEPM5AL67X1dcw8w83vZt6Kxpump"
        with tempfile.TemporaryDirectory() as tmp:
            store = ExitGuardStore(os.path.join(tmp, "wl.db"))
            await store.add_watchlist_mint(m1, ttl_minutes=120)
            await store.add_watchlist_mint(m2, ttl_minutes=120)
            listed = await store.list_watchlist_mints(limit=15)
            assert set(listed) == {m1, m2}
            await store.remove_watchlist_mint(m1)
            assert await store.list_watchlist_mints(limit=15) == [m2]

        # Simulasi Upstash Redis HGETALL dengan 1 mint aktif + 1 mint kedaluwarsa
        up = UpstashExitGuardStore("https://demo-redis.upstash.io", "token-xyz")
        future_exp = str(int(_time.time()) + 3600)
        past_exp = str(int(_time.time()) - 60)
        deleted_keys: list[str] = []

        async def _fake_cmd(*args):
            if args[0] == "HGETALL":
                return (True, [m1, future_exp, m2, past_exp])
            if args[0] == "HDEL":
                deleted_keys.extend(args[2:])
                return (True, 1)
            return (True, 1)

        up._cmd_with_status = _fake_cmd  # type: ignore[method-assign]
        active = await up.list_watchlist_mints(limit=15)
        assert active == [m1]
        assert deleted_keys == [m2]

    asyncio.run(_run())


def test_v5_freefall_dead_cat_bounce_below_vwap_and_two_red_cascade_are_vetoed() -> None:
    """v5: Koin terjun bebas (dead-cat micro-bounce di bawah 5m VWAP atau 2 candle merah beruntun) WAJIB HARD VETO."""
    from bot.structure import evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    pair = _make_pair(
        market_cap=145_000.0,
        liquidity_usd=26_000.0,
        vol_m5=18_000.0,
        vol_h1=195_000.0,
        vol_h24=240_000.0,
        buys_m5=110,
        sells_m5=95,
        buys_h1=650,
        sells_h1=540,
        price_change_m5=1.2,
        price_change_h1=45.0,
        price_change_h24=180.0,
        pair_created_at_ms=now_ms - 55 * 60_000,
    )
    at = evaluate_anti_top(pair, cfg, now_ms=now_ms)
    assert at.passed

    # Kasus A: Pump dari $30K ke $250K lalu terjun -42% ke $145K (di bawah 5m VWAP ~$190K) + pantulan tipis dead-cat
    freefall_dead_cat = [
        [1, 0.000030, 0.000060, 0.000028, 0.000055, 15_000],
        [2, 0.000055, 0.000140, 0.000052, 0.000135, 35_000],
        [3, 0.000135, 0.000250, 0.000130, 0.000240, 95_000],  # Puncak besar -> VWAP tinggi (~0.00019)
        [4, 0.000240, 0.000245, 0.000180, 0.000185, 65_000],  # Dump merah 1
        [5, 0.000185, 0.000190, 0.000140, 0.000144, 52_000],  # Dump merah 2
        [6, 0.000144, 0.000150, 0.000141, 0.000146, 12_000],  # Dead-cat micro bounce +1.4% jauh di bawah VWAP
    ]
    st_dead = evaluate_candle_structure(pair, at, freefall_dead_cat, [], cfg)
    assert not st_dead.passed
    assert st_dead.regime == "BREAKDOWN_DUMP"
    assert st_dead.vwap_deviation_pct < -6.0
    assert any(c.id == "anti_freefall_vwap" and not c.passed for c in st_dead.checks)

    # Kasus B: 2 candle 5m merah beruntun pasca-puncak (cascade) meski belum jatuh terlalu dalam
    two_red_cascade = [
        [1, 0.000080, 0.000105, 0.000078, 0.000102, 18_000],
        [2, 0.000102, 0.000130, 0.000100, 0.000126, 26_000],
        [3, 0.000126, 0.000152, 0.000124, 0.000148, 34_000],
        [4, 0.000148, 0.000155, 0.000140, 0.000144, 22_000],
        [5, 0.000144, 0.000146, 0.000135, 0.000137, 25_000],  # Merah 1
        [6, 0.000137, 0.000139, 0.000128, 0.000131, 24_000],  # Merah 2 (Lower Low)
    ]
    st_red = evaluate_candle_structure(pair, at, two_red_cascade, [], cfg)
    assert not st_red.passed
    assert st_red.regime == "BREAKDOWN_DUMP"
    assert any(c.id == "anti_freefall_vwap" and not c.passed for c in st_red.checks)


def test_v5_paid_boost_exit_liquidity_trap_is_hard_vetoed() -> None:
    """v5: Koin DexScreener Paid Boost (single pool / momentum biasa) WAJIB HARD VETO sebagai jebakan exit liquidity."""
    now_ms = 1_750_000_000_000
    cfg = BotConfig()

    boosted_trap = _make_pair(
        market_cap=110_000.0,
        liquidity_usd=22_000.0,
        vol_m5=14_000.0,
        vol_h1=95_000.0,
        buys_m5=72,
        sells_m5=60,
        buys_h1=410,
        sells_h1=350,
        price_change_m5=1.8,
        price_change_h1=38.0,
        is_boosted=True,
        pool_count=1,
        feed_sources=("gecko_trending_5m",),
        pair_created_at_ms=now_ms - 50 * 60_000,
    )
    at_trap = evaluate_anti_top(boosted_trap, cfg, now_ms=now_ms)
    assert not at_trap.passed
    assert any(c.id == "paid_boost_guard" and not c.passed for c in at_trap.checks)

    # Exception ketat: Paid Boost hanya boleh lewat jika multi-pool + 2 feed organik + Vol5m >= $25K + Buy5m >= 55% + 5m >= +2%
    boosted_viral_multi = _make_pair(
        market_cap=165_000.0,
        liquidity_usd=36_000.0,
        vol_m5=34_000.0,
        vol_h1=210_000.0,
        buys_m5=210,
        sells_m5=140,
        buys_h1=1_200,
        sells_h1=880,
        price_change_m5=5.5,
        price_change_h1=65.0,
        is_boosted=True,
        pool_count=2,
        feed_sources=("gecko_trending_5m", "dex_meteora"),
        pair_created_at_ms=now_ms - 55 * 60_000,
    )
    at_ok = evaluate_anti_top(boosted_viral_multi, cfg, now_ms=now_ms)
    assert at_ok.passed, f"Qualified viral multi-pool boosted breakout failed: {[c.detail for c in at_ok.checks if not c.passed]}"


def test_v5_hollow_cabal_shell_and_atx_nano_swarm_are_hard_vetoed() -> None:
    """v5: Hollow Cabal Shell (MC/Holder > $320) & pola ATX (Ya9PEJ: Top10 0.44%, High holder correlation, RC 12901) WAJIB VETO."""
    now_ms = 1_750_000_000_000

    # Kasus A: Hollow Cabal Shell ($180K MC dengan hanya 360 holders = $500/holder > $320/holder)
    hollow_pair = _make_pair(
        market_cap=180_000.0,
        liquidity_usd=32_000.0,
        pair_created_at_ms=now_ms - 50 * 60_000,
    )
    hollow_rc = _clean_rugcheck()
    hollow_rc["totalHolders"] = 360
    sec_hollow = evaluate_security(hollow_pair, hollow_rc, now_ms=now_ms)
    assert not sec_hollow.passed
    assert sec_hollow.mc_per_holder_usd == 500.0
    assert any(c.id == "organic_holders" and not c.passed for c in sec_hollow.checks)

    # Kasus B: Replay forensik ATX (Ya9PEJA9UZmbT5aim46TA6cPCkTNfsqEn1aEVrnpump) — Bundled Nano-Swarm Anomaly!
    atx_pair = _make_pair(
        mint="Ya9PEJA9UZmbT5aim46TA6cPCkTNfsqEn1aEVrnpump",
        symbol="ATX",
        name="ATX",
        market_cap=3_250_000_000.0,
        liquidity_usd=520_000.0,
        vol_m5=1_113.0,
        pair_created_at_ms=now_ms - 72 * 3_600_000,
    )
    atx_rc = _clean_rugcheck()
    atx_rc["score_normalised"] = 12_901
    atx_rc["totalHolders"] = 3_278
    atx_rc["risks"] = [
        {"name": "High holder correlation", "level": "danger"},
        {"name": "High market cap per holder", "level": "warn"},
    ]
    atx_rc["topHolders"] = [
        {"owner": f"AtxSwarm{i}11111111111111111111111111111111", "pct": 0.06 - i * 0.002}
        for i in range(10)
    ]
    sec_atx = evaluate_security(atx_pair, atx_rc, now_ms=now_ms)
    assert not sec_atx.passed
    assert sec_atx.pareto_status == "NANO_SWARM_DETECTED"
    assert any(c.id == "rugcheck_integrity" and not c.passed for c in sec_atx.checks)
    assert any(c.id == "organic_holders" and not c.passed for c in sec_atx.checks)


def test_v5_extreme_wash_churn_superfiona_trap_is_hard_vetoed() -> None:
    """v5: Jebakan wash-bot churn ekstrem ala SuperFIONA (Turn1h=38x, 1h=+23%, 5m=-0.05%) WAJIB HARD VETO."""
    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    wash_pair = _make_pair(
        symbol="SuperFIONA",
        market_cap=140_000.0,
        liquidity_usd=28_000.0,
        vol_m5=82_000.0,
        vol_h1=5_400_000.0,  # Turnover 1h = 38.6x MC!
        vol_h24=5_400_000.0,
        buys_m5=210,
        sells_m5=180,
        buys_h1=5_200,
        sells_h1=4_800,
        price_change_m5=-0.05,
        price_change_h1=23.0,
        price_change_h24=23.0,
        pair_created_at_ms=now_ms - 55 * 60_000,
    )
    at_wash = evaluate_anti_top(wash_pair, cfg, now_ms=now_ms)
    assert not at_wash.passed
    assert any(c.id == "orderflow_quality" and not c.passed for c in at_wash.checks)


def test_v5_early_mihao_and_stonk_winner_dna_pass_with_high_score() -> None:
    """v5: Simulasi fase awal koin DNA Raksasa Organik (mihao / STONK): Non-boosted, Socials+Web, Multi-Pool, $89/holder, Above-VWAP."""
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.003"},
        {"outAmount": "98900000", "priceImpactPct": "0.004"},
        {"outAmount": "10000000", "priceImpactPct": "0.012"},
        {"outAmount": "962000000", "priceImpactPct": "0.014"},
        cfg,
    )
    winner_pair = _make_pair(
        mint="4CxjZyMNoF1p6eXHXHv1TWpS2X47CuUmLwtGe18spump",
        symbol="mihao",
        name="ni hao cat",
        market_cap=165_000.0,
        liquidity_usd=36_500.0,
        vol_m5=28_500.0,
        vol_h1=195_000.0,
        vol_h6=290_000.0,
        vol_h24=290_000.0,
        buys_m5=185,
        sells_m5=125,  # 59.7% buy
        buys_h1=1_280,
        sells_h1=940,  # 57.7% buy
        buys_h6=1_850,
        sells_h6=1_350,
        buys_h24=1_850,
        sells_h24=1_350,
        price_change_m5=6.5,
        price_change_h1=72.0,
        price_change_h24=165.0,
        pool_count=3,
        is_boosted=False,
        has_socials=True,
        social_count=2,
        has_website=True,
        has_image=True,
        pair_created_at_ms=now_ms - 85 * 60_000,
        feed_sources=("gecko_trending_1h", "dex_meteora", "dex_pumpswap"),
    )
    winner_rc = _clean_rugcheck()
    winner_rc["score_normalised"] = 1
    winner_rc["totalHolders"] = 1_850  # $89.2/holder!
    winner_rc["risks"] = []
    winner_rc["topHolders"] = [
        {"owner": "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1", "pct": 14.0},  # LP Vault
        {"owner": "HolderW11111111111111111111111111111111111", "pct": 3.4},
        {"owner": "HolderW21111111111111111111111111111111111", "pct": 2.6},
        {"owner": "HolderW31111111111111111111111111111111111", "pct": 2.0},
        {"owner": "HolderW41111111111111111111111111111111111", "pct": 1.6},
        {"owner": "HolderW51111111111111111111111111111111111", "pct": 1.3},
    ]
    winner_candles_5m = [
        [1, 0.000095, 0.000112, 0.000092, 0.000110, 14_000],
        [2, 0.000110, 0.000130, 0.000108, 0.000126, 18_500],
        [3, 0.000126, 0.000142, 0.000122, 0.000138, 21_000],
        [4, 0.000138, 0.000145, 0.000131, 0.000136, 12_500],  # Pullback sehat volume tipis
        [5, 0.000136, 0.000156, 0.000135, 0.000154, 24_000],  # Reclaim hijau kuat
        [6, 0.000154, 0.000168, 0.000152, 0.000165, 28_500],  # Breakout Above-VWAP
    ]
    sec = evaluate_security(winner_pair, winner_rc, now_ms=now_ms)
    at = evaluate_anti_top(winner_pair, cfg, now_ms=now_ms)
    st = evaluate_candle_structure(winner_pair, at, winner_candles_5m, [], cfg)
    audit = score_and_finalize(winner_pair, sec, at, exec_ok, cfg, structure=st)

    assert sec.passed, f"Winner L1 failed: {[c.detail for c in sec.checks if not c.passed]}"
    assert sec.mc_per_holder_usd < 100.0
    assert at.passed, f"Winner L2A failed: {[c.detail for c in at.checks if not c.passed]}"
    assert st.passed and st.vwap_deviation_pct > 0.0
    assert audit.verdict == "ENTRY_READY"
    assert audit.total_score >= 85, f"Expected >= 85 score for Winner-DNA, got {audit.total_score}"


def test_v51_dexdata_0748_weak_double_top_ath_and_5000pct_late_run_are_vetoed() -> None:
    """v5.1: Replay forensik DEXDATA (63jDWWFw) jam 07:48 WITA (Weak Double-Top ATH $207.9K, vol 22% dr peak) & koin +5000% WAJIB VETO."""
    from bot.structure import evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()

    # Kasus A: Replay candle 5m asli DEXDATA 07:05–07:45 WITA (Puncak #1 $207.6K vol $83.4K -> Retest #2 $207.9K vol cuma $18.3K!)
    dexdata_0748 = _make_pair(
        mint="63jDWWFwp25ChLvsofbVRMprRbhiXuWoWVxrwFfypump",
        symbol="DEXDATA",
        name="DexData.org",
        market_cap=191_891.0,
        liquidity_usd=31_000.0,
        vol_m5=18_329.0,
        vol_h1=260_000.0,
        vol_h24=380_000.0,
        buys_m5=140,
        sells_m5=110,
        buys_h1=1_800,
        sells_h1=1_400,
        price_change_m5=17.1,
        price_change_h1=240.0,
        price_change_h24=520.0,
        pair_created_at_ms=now_ms - 143 * 60_000,
    )
    dexdata_candles_5m = [
        [1, 0.0000367, 0.0000441, 0.0000239, 0.0000287, 5_863],
        [2, 0.0000287, 0.0000403, 0.0000242, 0.0000403, 5_005],
        [3, 0.0000403, 0.0000762, 0.0000342, 0.0000614, 21_479],
        [4, 0.0000614, 0.0001420, 0.0000533, 0.0001315, 40_022],
        [5, 0.0001315, 0.0002076, 0.0001124, 0.0001638, 83_376],  # Puncak #1: Vol $83.4K
        [6, 0.0001638, 0.0001883, 0.0001397, 0.0001481, 43_267],
        [7, 0.0001481, 0.0001594, 0.0001257, 0.0001348, 14_246],
        [8, 0.0001348, 0.0001835, 0.0001255, 0.0001639, 19_202],
        [9, 0.0001639, 0.0002080, 0.0001481, 0.0001919, 18_329],  # Retest ATH #2: Vol anjlok jadi 22% dr peak!
    ]
    at_dd = evaluate_anti_top(dexdata_0748, cfg, now_ms=now_ms)
    st_dd = evaluate_candle_structure(dexdata_0748, at_dd, dexdata_candles_5m, [], cfg)
    assert not st_dd.passed
    assert st_dd.regime == "EXHAUSTION_TOP"
    assert any(c.id == "volume_exhaustion_guard" and not c.passed for c in st_dd.checks)

    # Kasus B: Koin telat yang sudah naik +5,000% (50x) di 24h -> WAJIB HARD VETO di Layer 2A!
    late_5000 = _make_pair(
        market_cap=320_000.0,
        liquidity_usd=48_000.0,
        vol_m5=45_000.0,
        vol_h1=380_000.0,
        buys_m5=210,
        sells_m5=150,
        buys_h1=2_200,
        sells_h1=1_600,
        price_change_m5=8.0,
        price_change_h1=220.0,
        price_change_h6=1_800.0,
        price_change_h24=5_000.0,
        pair_created_at_ms=now_ms - 190 * 60_000,
    )
    at_5000 = evaluate_anti_top(late_5000, cfg, now_ms=now_ms)
    assert not at_5000.passed and not at_5000.wait_dip_only
    assert any(c.id == "pre_ath_extension" and not c.passed for c in at_5000.checks)


def test_v51_early_launch_11m_detected_with_proportional_volume() -> None:
    """v5.1: Koin organik kuat usia 11 menit ($68K MC, Vol5m $14K, Vol1h $28K proporsional) langsung tertangkap di awal!"""
    from bot.scoring import score_and_finalize
    from bot.structure import aggregate_1m_to_3m_candles, evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.004"},
        {"outAmount": "98600000", "priceImpactPct": "0.005"},
        {"outAmount": "10000000", "priceImpactPct": "0.015"},
        {"outAmount": "955000000", "priceImpactPct": "0.018"},
        cfg,
    )
    early_gem = _make_pair(
        symbol="EARLYGEM",
        market_cap=68_000.0,
        liquidity_usd=18_500.0,
        vol_m5=14_500.0,
        vol_h1=32_000.0,  # Baru 11 menit -> proporsional (cukup >= $22K, tidak perlu tunggu $55K!)
        vol_h24=32_000.0,
        buys_m5=85,
        sells_m5=55,
        buys_h1=210,
        sells_h1=140,
        buys_h24=210,
        sells_h24=140,
        price_change_m5=9.5,
        price_change_h1=78.0,
        price_change_h24=78.0,
        pool_count=2,
        is_boosted=False,
        has_socials=True,
        social_count=2,
        has_website=True,
        pair_created_at_ms=now_ms - 11 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_pumpswap"),
    )
    rc = _clean_rugcheck()
    rc["score_normalised"] = 1
    rc["totalHolders"] = 580  # $117/holder!
    candles_1m = [
        [i, 0.000038 + i * 0.0000028, 0.000040 + i * 0.0000030, 0.000037 + i * 0.0000027, 0.0000395 + i * 0.0000029, 3_000]
        for i in range(11)
    ]
    synth_2m = aggregate_1m_to_3m_candles(candles_1m)
    assert len(synth_2m) >= 4

    sec = evaluate_security(early_gem, rc, now_ms=now_ms)
    at = evaluate_anti_top(early_gem, cfg, now_ms=now_ms)
    st = evaluate_candle_structure(early_gem, at, synth_2m, [], cfg)
    audit = score_and_finalize(early_gem, sec, at, exec_ok, cfg, structure=st)

    assert sec.passed, f"Early gem L1 failed: {[c.detail for c in sec.checks if not c.passed]}"
    assert at.passed, f"Early gem L2A failed: {[c.detail for c in at.checks if not c.passed]}"
    assert st.passed, f"Early gem L2B failed: {[c.detail for c in st.checks if not c.passed]}"
    assert audit.verdict == "ENTRY_READY"
    assert audit.total_score >= 82


def test_v52_cavebaby_shooting_star_post_dump_vetoed_while_kibo_1258_passes() -> None:
    """v5.2 Forensik: CaveBaby (13:10 WIB, Shooting Star 61% usai dump -19.2%) WAJIB VETO, sedangkan Kibo (12:58 WIB) WAJIB LOLOS!"""
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.004"},
        {"outAmount": "98600000", "priceImpactPct": "0.005"},
        {"outAmount": "10000000", "priceImpactPct": "0.016"},
        {"outAmount": "952000000", "priceImpactPct": "0.018"},
        cfg,
    )

    # --- KASUS A: CaveBaby (BZUYxH...L5pump) jam 13:05–13:10 WIB (tepat sebelum crash -61% -> rug $1.7K!) ---
    # #06 merah besar -19.2% ($74.9K -> $60.5K), lalu #07 Shooting Star hijau tipis +4.4% dengan wick atas 61% (W/B 6.4x) & Lower-Low!
    cavebaby_pair = _make_pair(
        mint="BZUYxHMqLXCZ5evWoBuagMfpeYtPSXzr8kHvqqL5pump",
        pair_address="CM9YBuuXKFXaLxsKArzS5AybxLfZ2c7zjmS8YAPuFmFs",
        symbol="CaveBaby",
        name="Caveman Baby",
        market_cap=63_200.0,
        liquidity_usd=21_000.0,
        vol_m5=30_100.0,
        vol_h1=169_300.0,
        vol_h24=169_300.0,
        buys_m5=620,
        sells_m5=430,  # 59% buy, $28.7/tx micro-bundler
        buys_h1=3_500,
        sells_h1=2_400,
        buys_h24=3_500,
        sells_h24=2_400,
        price_change_m5=4.4,
        price_change_h1=104.0,
        price_change_h24=104.0,
        pair_created_at_ms=now_ms - 33 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_pumpswap"),
    )
    cavebaby_candles_5m = [
        [1, 0.0000309, 0.0000339, 0.0000284, 0.0000321, 1_300],
        [2, 0.0000321, 0.0000429, 0.0000307, 0.0000385, 17_100],
        [3, 0.0000385, 0.0000533, 0.0000333, 0.0000475, 51_100],
        [4, 0.0000475, 0.0000724, 0.0000466, 0.0000591, 27_200],
        [5, 0.0000591, 0.0000806, 0.0000436, 0.0000749, 25_000],  # Peak #1 $80.6K
        [6, 0.0000749, 0.0000790, 0.0000536, 0.0000605, 17_500],  # Dump merah -19.2%!
        [7, 0.0000605, 0.0000804, 0.0000522, 0.0000632, 30_100],  # Shooting Star Double-Top: wick 61%, W/B 6.4x!
    ]
    at_cb = evaluate_anti_top(cavebaby_pair, cfg, now_ms=now_ms)
    st_cb = evaluate_candle_structure(cavebaby_pair, at_cb, cavebaby_candles_5m, [], cfg)
    assert not st_cb.passed, "CaveBaby Shooting-Star Post-Dump WAJIB DITOLAK!"
    assert not st_cb.wait_dip_only  # HARD VETO!
    assert st_cb.regime == "EXHAUSTION_TOP"
    assert any(c.id == "blowoff_wick_guard" and not c.passed for c in st_cb.checks)

    # --- KASUS B: Kibo / キボウ (7XSYaJ...pump) jam 12:58 WIB (Alert masuk lalu terbang ribuan persen!) ---
    kibo_pair = _make_pair(
        mint="7XSYaJygcuNe6Q3kPvwsJpg4ZrFL1AEUFb8kCuzppump",
        pair_address="HJ4AFisW1oo8HVmyXL2QjjnAv4Y25NThse2LcpCreqtu",
        symbol="Kibo",
        name="キボウ",
        market_cap=49_200.0,
        liquidity_usd=16_500.0,
        vol_m5=21_800.0,
        vol_h1=220_100.0,
        vol_h24=220_100.0,
        buys_m5=195,
        sells_m5=135,  # 59.1% buy, $66/tx organik
        buys_h1=1_850,
        sells_h1=1_350,  # 57.8% buy
        buys_h24=1_850,
        sells_h24=1_350,
        price_change_m5=10.1,
        price_change_h1=51.9,
        price_change_h24=51.9,
        pool_count=2,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        has_image=True,
        pair_created_at_ms=now_ms - 27 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_pumpswap"),
    )
    kibo_rc = _clean_rugcheck()
    kibo_rc["score_normalised"] = 1
    kibo_rc["totalHolders"] = 680  # $72/holder!
    kibo_rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "HJ4AFisW1oo8HVmyXL2QjjnAv4Y25NThse2LcpCreqtu",
            "lp": {"lpLockedPct": 100.0, "lpLockedUSD": 16_500},
        }
    ]
    kibo_rc["topHolders"] = [
        {"owner": "HJ4AFisW1oo8HVmyXL2QjjnAv4Y25NThse2LcpCreqtu", "pct": 11.65},
        {"owner": "4LZoNAug111111111111111111111111111111111111", "pct": 3.39},
        {"owner": "9bGowR83111111111111111111111111111111111111", "pct": 1.81},
        {"owner": "GrnnUMHp111111111111111111111111111111111111", "pct": 1.70},
        {"owner": "21X9Uukb111111111111111111111111111111111111", "pct": 1.62},
        {"owner": "73R2CY8T111111111111111111111111111111111111", "pct": 1.58},
    ]
    # Data candle 5m asli Kibo tepat pada jam 12:58 WIB (3 candle hijau beruntun, wick hanya 7%, Higher Low kuat!)
    kibo_candles_5m_1258 = [
        [1, 0.0000324, 0.0000579, 0.0000249, 0.0000495, 66_700],
        [2, 0.0000495, 0.0000606, 0.0000085, 0.0000185, 73_900],
        [3, 0.0000185, 0.0000327, 0.0000162, 0.0000286, 21_300],
        [4, 0.0000286, 0.0000378, 0.0000155, 0.0000321, 27_100],
        [5, 0.0000321, 0.0000590, 0.0000256, 0.0000480, 21_800],  # Hijau +49.7%, wick 33%
        [6, 0.0000480, 0.0000498, 0.0000412, 0.0000492, 9_300],   # 12:58 WIB: Hammer hijau, wick 7%, Higher Low!
    ]
    sec_k = evaluate_security(kibo_pair, kibo_rc, now_ms=now_ms)
    at_k = evaluate_anti_top(kibo_pair, cfg, now_ms=now_ms)
    st_k = evaluate_candle_structure(kibo_pair, at_k, kibo_candles_5m_1258, [], cfg)
    audit_k = score_and_finalize(kibo_pair, sec_k, at_k, exec_ok, cfg, structure=st_k)

    assert sec_k.passed, f"Kibo L1 failed: {[c.detail for c in sec_k.checks if not c.passed]}"
    assert at_k.passed, f"Kibo L2A failed: {[c.detail for c in at_k.checks if not c.passed]}"
    assert st_k.passed, f"Kibo L2B failed: {[c.detail for c in st_k.checks if not c.passed]}"
    assert audit_k.verdict == "ENTRY_READY"
    assert audit_k.total_score >= 82


def test_v53_vault_caught_early_at_70k_and_engulfing_126k() -> None:
    """v5.3 Forensik: VAULT (4tqzkS...DZpump) WAJIB tertangkap awal di $70K (#04, 17m) & di #08 ($126K Engulfing) tanpa meloloskan CaveBaby."""
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.004"},
        {"outAmount": "98600000", "priceImpactPct": "0.005"},
        {"outAmount": "10000000", "priceImpactPct": "0.015"},
        {"outAmount": "955000000", "priceImpactPct": "0.018"},
        cfg,
    )
    vault_rc = _clean_rugcheck()
    vault_rc["score_normalised"] = 1
    vault_rc["totalHolders"] = 1_570
    vault_rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "GKoXmesnHAitjcfWhESsrGub2uq2CtpPGunhT6XcrVw",
            "lp": {"lpLockedPct": 100.0, "lpLockedUSD": 22_865},
        }
    ]
    vault_rc["topHolders"] = [
        {"owner": "GKoXmesnHAitjcfWhESsrGub2uq2CtpPGunhT6XcrVw", "pct": 11.48},
        {"owner": "AWEZL5HG111111111111111111111111111111111111", "pct": 3.91},
        {"owner": "AacB5VFn111111111111111111111111111111111111", "pct": 1.57},
        {"owner": "DT8u94sm111111111111111111111111111111111111", "pct": 1.54},
        {"owner": "3dTeQyAM111111111111111111111111111111111111", "pct": 1.22},
        {"owner": "HbTVA7t511111111111111111111111111111111111", "pct": 1.14},
    ]
    vault_candles = [
        [1, 28.8e-6, 36.3e-6, 26.3e-6, 34.4e-6, 5_500],
        [2, 34.4e-6, 75.8e-6, 33.9e-6, 60.1e-6, 39_600],
        [3, 60.1e-6, 67.1e-6, 41.3e-6, 59.1e-6, 17_600],
        [4, 59.1e-6, 74.0e-6, 49.2e-6, 70.0e-6, 14_600],  # Early Wave #04: MC $70K, +18.5%, wick 16%!
        [5, 70.0e-6, 77.1e-6, 55.3e-6, 75.5e-6, 9_200],
        [6, 75.5e-6, 127.8e-6, 72.8e-6, 109.5e-6, 26_000],
        [7, 109.5e-6, 141.8e-6, 93.5e-6, 106.2e-6, 43_100],  # Shakeout wick 67%, -3.0%
        [8, 106.2e-6, 135.1e-6, 91.4e-6, 126.2e-6, 21_300],  # Bullish Engulfing #08: +18.9%, wick 20%!
    ]

    # --- KASUS A: VAULT Fase Awal #04 (18:34 WIB, usia 17m, MC $70K, 1h +143%) ---
    vault_early = _make_pair(
        mint="4tqzkSWA9tiWYhzYpSt81We3cVNkrEbkD1tzjFDZpump",
        pair_address="GKoXmesnHAitjcfWhESsrGub2uq2CtpPGunhT6XcrVw",
        symbol="VAULT",
        name="Vault",
        market_cap=70_000.0,
        liquidity_usd=18_500.0,
        vol_m5=14_600.0,
        vol_h1=77_300.0,
        vol_h24=77_300.0,
        buys_m5=260,
        sells_m5=190,
        buys_h1=1_500,
        sells_h1=1_050,
        buys_h24=1_500,
        sells_h24=1_050,
        price_change_m5=18.5,
        price_change_h1=143.0,
        price_change_h24=143.0,
        pool_count=3,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        has_website=True,
        has_image=True,
        pair_created_at_ms=now_ms - 17 * 60_000,
        feed_sources=("dex_token_profiles",),
    )
    rc_early = dict(vault_rc)
    rc_early["totalHolders"] = 820
    sec_e = evaluate_security(vault_early, rc_early, now_ms=now_ms)
    at_e = evaluate_anti_top(vault_early, cfg, now_ms=now_ms)
    st_e = evaluate_candle_structure(vault_early, at_e, vault_candles[:4], [], cfg)
    audit_e = score_and_finalize(vault_early, sec_e, at_e, exec_ok, cfg, structure=st_e)
    assert sec_e.passed, f"VAULT early L1 failed: {[c.detail for c in sec_e.checks if not c.passed]}"
    assert at_e.passed, f"VAULT early L2A failed: {[c.detail for c in at_e.checks if not c.passed]}"
    assert st_e.passed, f"VAULT early L2B failed: {[c.detail for c in st_e.checks if not c.passed]}"
    assert audit_e.verdict == "ENTRY_READY"
    assert audit_e.total_score >= 82

    # --- KASUS B: VAULT Engulfing Breakout #08 (18:54 WIB, usia 37m, MC $127.5K) ---
    vault_engulf = _make_pair(
        mint="4tqzkSWA9tiWYhzYpSt81We3cVNkrEbkD1tzjFDZpump",
        pair_address="GKoXmesnHAitjcfWhESsrGub2uq2CtpPGunhT6XcrVw",
        symbol="VAULT",
        name="Vault",
        market_cap=127_512.0,
        liquidity_usd=24_772.0,
        vol_m5=30_783.0,
        vol_h1=178_290.0,
        vol_h24=178_290.0,
        buys_m5=567,
        sells_m5=438,
        buys_h1=3_283,
        sells_h1=2_233,
        buys_h24=3_283,
        sells_h24=2_233,
        price_change_m5=8.55,
        price_change_h1=344.0,
        price_change_h24=344.0,
        pool_count=5,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        has_website=True,
        has_image=True,
        pair_created_at_ms=now_ms - 37 * 60_000,
        feed_sources=("dex_token_profiles",),
    )
    sec_8 = evaluate_security(vault_engulf, vault_rc, now_ms=now_ms)
    at_8 = evaluate_anti_top(vault_engulf, cfg, now_ms=now_ms)
    st_8 = evaluate_candle_structure(vault_engulf, at_8, vault_candles, [], cfg)
    audit_8 = score_and_finalize(vault_engulf, sec_8, at_8, exec_ok, cfg, structure=st_8)
    assert sec_8.passed
    assert at_8.passed
    assert st_8.passed, f"VAULT #08 engulfing L2B failed: {[c.detail for c in st_8.checks if not c.passed]}"
    assert audit_8.verdict == "ENTRY_READY"
    assert audit_8.total_score >= 85


def test_v54_fullball_and_zhaki_caught_early_before_peak() -> None:
    """v5.4 Forensik: Fullball ($73K-$78K sblm $140K) & Zhaki Revival ($61.7K sblm $370K) WAJIB tertangkap awal!"""
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.004"},
        {"outAmount": "98600000", "priceImpactPct": "0.005"},
        {"outAmount": "10000000", "priceImpactPct": "0.015"},
        {"outAmount": "955000000", "priceImpactPct": "0.018"},
        cfg,
    )

    # --- KASUS A: Fullball (GdDpHW...v5pump) di #07 (03:25 WIB, MC $78K, Above VWAP +33%, 2 candle hijau beruntun sblm ke $140.4K) ---
    fullball_pair = _make_pair(
        mint="GdDpHWwrRLDHR2soP75sEtqzDzY1rkATuVszAHv5pump",
        pair_address="8ruT8oNcToUbsJz3zQcNNsm5n9mWN99Lf3ZkGpzkqmV7",
        symbol="Fullball",
        name="Fullball",
        market_cap=78_000.0,
        liquidity_usd=20_700.0,
        vol_m5=21_400.0,
        vol_h1=275_300.0,
        vol_h24=275_300.0,
        buys_m5=395,
        sells_m5=298,
        buys_h1=5_080,
        sells_h1=3_820,
        buys_h24=5_080,
        sells_h24=3_820,
        price_change_m5=6.3,
        price_change_h1=170.0,
        price_change_h24=170.0,
        pool_count=3,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        has_website=True,
        has_image=True,
        pair_created_at_ms=now_ms - 35 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_pumpswap"),
    )
    fullball_rc = _clean_rugcheck()
    fullball_rc["score_normalised"] = 1
    fullball_rc["totalHolders"] = 2_400
    fullball_candles = [
        [1, 28.9e-6, 46.0e-6, 14.0e-6, 30.4e-6, 72_500],
        [2, 30.4e-6, 60.5e-6, 19.4e-6, 53.4e-6, 28_500],
        [3, 53.4e-6, 81.2e-6, 41.2e-6, 75.0e-6, 34_000],
        [4, 75.0e-6, 104.8e-6, 67.3e-6, 72.7e-6, 54_400],
        [5, 72.7e-6, 84.8e-6, 56.6e-6, 70.6e-6, 34_300],
        [6, 70.6e-6, 79.2e-6, 41.0e-6, 73.3e-6, 30_200],  # Reclaim hijau #1
        [7, 73.3e-6, 89.2e-6, 59.2e-6, 78.0e-6, 21_400],  # Reclaim hijau #2 (+33% di atas VWAP!)
    ]
    sec_f = evaluate_security(fullball_pair, fullball_rc, now_ms=now_ms)
    at_f = evaluate_anti_top(fullball_pair, cfg, now_ms=now_ms)
    st_f = evaluate_candle_structure(fullball_pair, at_f, fullball_candles, [], cfg)
    audit_f = score_and_finalize(fullball_pair, sec_f, at_f, exec_ok, cfg, structure=st_f)
    assert sec_f.passed
    assert at_f.passed, f"Fullball L2A failed: {[c.detail for c in at_f.checks if not c.passed]}"
    assert st_f.passed, f"Fullball L2B failed: {[c.detail for c in st_f.checks if not c.passed]}"
    assert audit_f.verdict == "ENTRY_READY"
    assert audit_f.total_score >= 82

    # --- KASUS B: Zhaki (2YAfPh...JGpump) Revival Koridor A di #55 (01:35 WIB, MC $61.7K, 1h +1075% dari dasar $5.4K, 24h +62% sblm ke $370.1K) ---
    zhaki_pair = _make_pair(
        mint="2YAfPhCrGSW82Ra33sWgurXt4dQ29SwXusvUXdJGpump",
        pair_address="3VrhjGEaG6ixPT58R3G1riM7ZCGUVSZijLhktnRCz1kv",
        symbol="Zhaki",
        name="Baboon Smirk",
        market_cap=61_700.0,
        liquidity_usd=18_300.0,
        vol_m5=12_200.0,
        vol_h1=66_200.0,
        vol_h6=125_000.0,
        vol_h24=125_000.0,
        buys_m5=135,
        sells_m5=104,
        buys_h1=735,
        sells_h1=563,
        buys_h6=1_450,
        sells_h6=1_150,
        buys_h24=1_450,
        sells_h24=1_150,
        price_change_m5=17.3,
        price_change_h1=1_075.0,
        price_change_h6=62.0,
        price_change_h24=62.0,
        pool_count=3,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        has_image=True,
        pair_created_at_ms=now_ms - 340 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_pumpswap"),
    )
    zhaki_rc = _clean_rugcheck()
    zhaki_rc["score_normalised"] = 1
    zhaki_rc["totalHolders"] = 950
    zhaki_candles = [
        [1, 5.4e-6, 5.8e-6, 5.2e-6, 5.6e-6, 400],
        [2, 5.6e-6, 6.2e-6, 5.5e-6, 6.0e-6, 600],
        [3, 6.0e-6, 7.9e-6, 5.9e-6, 7.9e-6, 1_100],
        [4, 7.9e-6, 58.9e-6, 7.8e-6, 52.6e-6, 49_900],  # Revival breakout #54
        [5, 52.6e-6, 67.2e-6, 40.1e-6, 61.7e-6, 12_200],  # Continuation #55: MC $61.7K, +17.3%, wick 20%!
    ]
    sec_z = evaluate_security(zhaki_pair, zhaki_rc, now_ms=now_ms)
    at_z = evaluate_anti_top(zhaki_pair, cfg, now_ms=now_ms)
    st_z = evaluate_candle_structure(zhaki_pair, at_z, zhaki_candles, [], cfg)
    audit_z = score_and_finalize(zhaki_pair, sec_z, at_z, exec_ok, cfg, structure=st_z)
    assert sec_z.passed
    assert at_z.passed, f"Zhaki L2A failed: {[c.detail for c in at_z.checks if not c.passed]}"
    assert st_z.passed, f"Zhaki L2B failed: {[c.detail for c in st_z.checks if not c.passed]}"
    assert audit_z.verdict == "ENTRY_READY"
    assert audit_z.total_score >= 82


def test_v55_blocks_late_ath_and_20m_death_pvp_while_preserving_early_and_wlfi_reclaim() -> None:
    """v5.5: Blokir jebakan ATH +1000% dari lahir & PvP mati 20 menit, tetap tangkap WLFI #09 & Early Corridor A (7m $58K)!"""
    from bot.scoring import score_and_finalize
    from bot.structure import aggregate_1m_to_3m_candles, evaluate_candle_structure

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.004"},
        {"outAmount": "98600000", "priceImpactPct": "0.005"},
        {"outAmount": "10000000", "priceImpactPct": "0.015"},
        {"outAmount": "955000000", "priceImpactPct": "0.018"},
        cfg,
    )

    # --- TRAP 1: PvP ATH +1000% dari lahir (usia 35m, MC $185K, 1h/24h +520% dari migrasi = 37x dari Pump.fun $5K!) ---
    # Dulu lolos v5.4 karena age < 60m & is_viral_velocity ($22K/5m, $180K/1h) membypass h1_too_hot -> lalu mati 20m kemudian!
    pvp_late_ath = _make_pair(
        symbol="PVPTOP",
        market_cap=185_000.0,
        liquidity_usd=28_000.0,
        vol_m5=22_000.0,
        vol_h1=180_000.0,
        vol_h24=180_000.0,
        buys_m5=360,
        sells_m5=285,  # $34/tx
        buys_h1=2_900,
        sells_h1=2_300,
        buys_h24=2_900,
        sells_h24=2_300,
        price_change_m5=7.5,
        price_change_h1=520.0,
        price_change_h24=520.0,
        pool_count=1,
        pair_created_at_ms=now_ms - 35 * 60_000,
    )
    at_pvp = evaluate_anti_top(pvp_late_ath, cfg, now_ms=now_ms)
    assert not at_pvp.passed and not at_pvp.wait_dip_only
    assert any(c.id == "pre_ath_extension" and not c.passed for c in at_pvp.checks)
    assert any(c.id == "orderflow_quality" and not c.passed for c in at_pvp.checks)

    # --- TRAP 2: Micro-Bundler PvP Churn ($25/tx di 5m, MC $85K) -> wajib VETO wash_bot_5m & tanpa viral bypass! ---
    bundler_churn = _make_pair(
        symbol="BUNDLER",
        market_cap=85_000.0,
        liquidity_usd=19_000.0,
        vol_m5=22_500.0,
        vol_h1=175_000.0,
        vol_h24=175_000.0,
        buys_m5=520,
        sells_m5=380,  # 900 tx = $25.0/tx < $28/tx!
        buys_h1=4_100,
        sells_h1=3_200,
        buys_h24=4_100,
        sells_h24=3_200,
        price_change_m5=6.0,
        price_change_h1=160.0,
        price_change_h24=160.0,
        pair_created_at_ms=now_ms - 28 * 60_000,
    )
    at_bund = evaluate_anti_top(bundler_churn, cfg, now_ms=now_ms)
    assert not at_bund.passed and not at_bund.is_viral_velocity
    assert any(c.id == "orderflow_quality" and not c.passed and "wash-bot" in c.detail for c in at_bund.checks)

    # --- TRAP 3: Vertical ATH Chasing di MC $175K (naik lurus +450% tanpa base pullback, menempel puncak DD 2%) ---
    vertical_ath_pair = _make_pair(
        symbol="VERTATH",
        market_cap=175_000.0,
        liquidity_usd=31_000.0,
        vol_m5=28_000.0,
        vol_h1=195_000.0,
        vol_h24=195_000.0,
        buys_m5=290,
        sells_m5=210,  # $56/tx
        buys_h1=2_100,
        sells_h1=1_600,
        buys_h24=2_100,
        sells_h24=1_600,
        price_change_m5=9.0,
        price_change_h1=390.0,
        price_change_h24=390.0,
        pool_count=2,
        pair_created_at_ms=now_ms - 30 * 60_000,
    )
    vertical_candles = [
        [1, 31.0e-6, 48.0e-6, 30.0e-6, 46.0e-6, 18_000],
        [2, 46.0e-6, 76.0e-6, 45.0e-6, 74.0e-6, 26_000],
        [3, 74.0e-6, 112.0e-6, 72.0e-6, 110.0e-6, 34_000],
        [4, 110.0e-6, 148.0e-6, 108.0e-6, 145.0e-6, 32_000],
        [5, 145.0e-6, 178.0e-6, 143.0e-6, 175.0e-6, 28_000],  # Run +464%, DD 1.7%, 0 pullback!
    ]
    at_vert = evaluate_anti_top(vertical_ath_pair, cfg, now_ms=now_ms)
    st_vert = evaluate_candle_structure(vertical_ath_pair, at_vert, vertical_candles, [], cfg)
    assert not st_vert.passed and st_vert.regime == "EXHAUSTION_TOP"
    assert any(c.id == "volume_exhaustion_guard" and not c.passed and "Anti-ATH Chasing" in c.detail for c in st_vert.checks)

    # --- TRAP 4: Thin-Holder Intraday PvP Shell ($160K MC dengan hanya 560H = $285.7/H > $240/H) -> VETO di L1! ---
    thin_shell_rc = _clean_rugcheck()
    thin_shell_rc["totalHolders"] = 560
    sec_thin = evaluate_security(_make_pair(market_cap=160_000.0, pair_created_at_ms=now_ms - 40 * 60_000), thin_shell_rc, now_ms=now_ms)
    assert not sec_thin.passed
    assert any(c.id == "organic_holders" and not c.passed for c in sec_thin.checks)

    # --- WINNER A: WLFI #09 Pullback Reclaim ($135.5K, 4 candle HIJAU beruntun GreenVol4=100% pasca #04/#05 merah) ---
    wlfi_09 = _make_pair(
        mint="HmGQsYJyeiWrV6jABUY2Cb3bEmVxwk6LzVxCchsCpump",
        symbol="WLFI",
        name="World Liberty",
        market_cap=135_500.0,
        liquidity_usd=27_500.0,
        vol_m5=31_000.0,
        vol_h1=310_000.0,
        vol_h24=310_000.0,
        buys_m5=270,
        sells_m5=205,  # 56.8% buy, $65.3/tx
        buys_h1=2_600,
        sells_h1=2_050,
        buys_h24=2_600,
        sells_h24=2_050,
        price_change_m5=8.2,
        price_change_h1=368.0,
        price_change_h24=368.0,
        pool_count=3,
        is_boosted=False,
        has_socials=True,
        social_count=2,
        has_website=True,
        has_image=True,
        pair_created_at_ms=now_ms - 45 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_pumpswap"),
    )
    wlfi_rc = _clean_rugcheck()
    wlfi_rc["score_normalised"] = 1
    wlfi_rc["totalHolders"] = 1_650  # $82/H!
    wlfi_candles = [
        [1, 28.9e-6, 112.0e-6, 28.5e-6, 107.3e-6, 95_000],
        [2, 107.3e-6, 158.0e-6, 104.0e-6, 148.0e-6, 62_000],
        [3, 148.0e-6, 155.0e-6, 118.0e-6, 122.0e-6, 58_000],  # Merah pullback #04 (volume besar!)
        [4, 122.0e-6, 126.0e-6, 98.0e-6, 102.0e-6, 52_000],   # Merah pullback #05 (GreenVol6 turun ke 55%!)
        [5, 102.0e-6, 114.0e-6, 100.0e-6, 111.0e-6, 26_000],  # Hijau reclaim #06
        [6, 111.0e-6, 124.0e-6, 109.0e-6, 119.0e-6, 28_000],  # Hijau reclaim #07
        [7, 119.0e-6, 136.0e-6, 117.0e-6, 125.2e-6, 30_000],  # Hijau reclaim #08 (wick 57%)
        [8, 125.2e-6, 149.0e-6, 124.0e-6, 135.5e-6, 31_000],  # Hijau reclaim #09 (4 hijau beruntun, DD -14.2%, wick 54%!)
    ]
    sec_w = evaluate_security(wlfi_09, wlfi_rc, now_ms=now_ms)
    at_w = evaluate_anti_top(wlfi_09, cfg, now_ms=now_ms)
    st_w = evaluate_candle_structure(wlfi_09, at_w, wlfi_candles, [], cfg)
    audit_w = score_and_finalize(wlfi_09, sec_w, at_w, exec_ok, cfg, structure=st_w)
    assert sec_w.passed, f"WLFI #09 L1 failed: {[c.detail for c in sec_w.checks if not c.passed]}"
    assert at_w.passed, f"WLFI #09 L2A failed: {[c.detail for c in at_w.checks if not c.passed]}"
    assert st_w.passed, f"WLFI #09 L2B failed: {[c.detail for c in st_w.checks if not c.passed]}"
    assert audit_w.verdict == "ENTRY_READY"

    # --- WINNER B: Early Corridor A Fast-Track (usia 7m, MC $58K, 480H, RC=1, 0 risks) sebelum meledak ke $200K! ---
    early_a_7m = _make_pair(
        symbol="EARLY58K",
        market_cap=58_000.0,
        liquidity_usd=16_500.0,
        vol_m5=21_000.0,
        vol_h1=52_000.0,
        vol_h24=52_000.0,
        buys_m5=290,
        sells_m5=210,  # 58% buy, $42/tx
        buys_h1=720,
        sells_h1=520,  # 58.1% buy
        buys_h24=720,
        sells_h24=520,
        price_change_m5=11.0,
        price_change_h1=95.0,
        price_change_h24=95.0,
        pool_count=2,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        has_website=True,
        pair_created_at_ms=now_ms - 7 * 60_000,
        feed_sources=("gecko_trending_5m", "dex_pumpswap"),
    )
    early_a_rc = _clean_rugcheck()
    early_a_rc["score_normalised"] = 1
    early_a_rc["totalHolders"] = 480  # $121/H, >= 400H Koridor A Fast-Track!
    early_1m = [
        [i, 30e-6 + i * 3.8e-6, 32e-6 + i * 4.0e-6, 29e-6 + i * 3.6e-6, 31.5e-6 + i * 3.8e-6, 7_000]
        for i in range(8)
    ]
    synth_2m = aggregate_1m_to_3m_candles(early_1m)
    at_7m = evaluate_anti_top(early_a_7m, cfg, now_ms=now_ms)
    sec_7m = evaluate_security(early_a_7m, early_a_rc, now_ms=now_ms, require_hyper_viral_holders=at_7m.is_hyper_viral_fasttrack)
    st_7m = evaluate_candle_structure(early_a_7m, at_7m, synth_2m, [], cfg)
    audit_7m = score_and_finalize(early_a_7m, sec_7m, at_7m, exec_ok, cfg, structure=st_7m)
    assert at_7m.passed and at_7m.is_hyper_viral_fasttrack, f"Early 7m L2A failed: {[c.detail for c in at_7m.checks if not c.passed]}"
    assert sec_7m.passed, f"Early 7m L1 failed: {[c.detail for c in sec_7m.checks if not c.passed]}"
    assert st_7m.passed, f"Early 7m L2B failed: {[c.detail for c in st_7m.checks if not c.passed]}"
    assert audit_7m.verdict == "ENTRY_READY"


def test_v56_dual_track_veteran_swing_job_and_separate_alerts() -> None:
    """v5.6 Dual-Track: Tangkap koin veteran mapan seperti JOB (Breakout #1 & Pullback Reclaim #2) di Jalur 2 terpisah, tolak puncak/koin baru >$850K!"""
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure
    from bot.telegram_notifier import TelegramNotifier, format_entry_alert

    now_ms = 1_750_000_000_000
    cfg = BotConfig()
    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000", "priceImpactPct": "0.001"},
        {"outAmount": "99300000", "priceImpactPct": "0.001"},
        {"outAmount": "10000000", "priceImpactPct": "0.004"},
        {"outAmount": "988000000", "priceImpactPct": "0.005"},
        cfg,
    )

    job_rc = _clean_rugcheck()
    job_rc["score_normalised"] = 1
    job_rc["risks"] = []
    job_rc["totalHolders"] = 7_692
    job_rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "C3J1V8P3h3q7j7z7k3p2t8w4n5m6r1s9x2y3z4a5b6c7",
            "lp": {"lpLockedPct": 100.0, "lpLockedUSD": 194_920},
        }
    ]
    job_rc["topHolders"] = [
        {"owner": "C3J1V8P3h3q7j7z7k3p2t8w4n5m6r1s9x2y3z4a5b6c7", "pct": 6.10},
        {"owner": "11111111111111111111111111111111111111111112", "pct": 1.04},
        {"owner": "11111111111111111111111111111111111111111113", "pct": 0.92},
        {"owner": "11111111111111111111111111111111111111111114", "pct": 0.88},
        {"owner": "11111111111111111111111111111111111111111115", "pct": 0.81},
        {"owner": "11111111111111111111111111111111111111111116", "pct": 0.78},
        {"owner": "11111111111111111111111111111111111111111117", "pct": 0.74},
        {"owner": "11111111111111111111111111111111111111111118", "pct": 0.72},
        {"owner": "11111111111111111111111111111111111111111119", "pct": 0.71},
        {"owner": "11111111111111111111111111111111111111111120", "pct": 0.70},
        {"owner": "11111111111111111111111111111111111111111121", "pct": 0.68},
    ]

    # --- KASUS 1: JOB Breakout #1 ($1.92M, usia 31 hari, keluar dari kotak konsolidasi $1.55M-$1.86M) ---
    job_breakout = _make_pair(
        mint="9Pq7aLAbhDG2tTnS22cm6kuysZVcZpLFE368HWuypump",
        pair_address="C3J1V8P3h3q7j7z7k3p2t8w4n5m6r1s9x2y3z4a5b6c7",
        symbol="JOB",
        name="DogWifJob",
        market_cap=1_920_000.0,
        liquidity_usd=135_000.0,
        vol_m5=6_500.0,
        vol_h1=48_000.0,
        vol_h6=165_000.0,
        vol_h24=390_000.0,
        buys_m5=58,
        sells_m5=42,  # 58% buy, $65/tx
        buys_h1=420,
        sells_h1=310,  # 57.5% buy
        buys_h6=1_380,
        sells_h6=1_120,  # 55.2% buy
        buys_h24=3_400,
        sells_h24=2_900,
        price_change_m5=3.4,
        price_change_h1=11.5,
        price_change_h6=18.2,
        price_change_h24=22.4,
        pool_count=3,
        is_boosted=True,  # Boost komunitas aktif — diizinkan khusus Veteran >=7hri LP>=$80K
        has_socials=True,
        social_count=2,
        has_website=True,
        pair_created_at_ms=now_ms - 31 * 1440 * 60_000,
        feed_sources=("gecko_trending_24h", "dex_pumpswap"),
    )
    # 16 candle 1h: kotak konsolidasi $1.55M-$1.86M (range 20%) dengan Higher-Low lalu breakout ke $1.92M
    candles_job_b1 = [
        [i, 1.58e-3, 1.66e-3, 1.55e-3, 1.62e-3, 14_000] for i in range(1, 8)
    ] + [
        [i, 1.66e-3, 1.84e-3, 1.64e-3, 1.78e-3, 18_000] for i in range(8, 15)
    ] + [
        [15, 1.78e-3, 1.86e-3, 1.75e-3, 1.83e-3, 24_000],
        [16, 1.83e-3, 1.94e-3, 1.81e-3, 1.92e-3, 48_000],  # Breakout bersih!
    ]
    at_b1 = evaluate_anti_top(job_breakout, cfg, now_ms=now_ms)
    sec_b1 = evaluate_security(job_breakout, job_rc, now_ms=now_ms, require_veteran_swing=at_b1.is_veteran_swing)
    st_b1 = evaluate_candle_structure(job_breakout, at_b1, [], candles_job_b1, cfg)
    audit_b1 = score_and_finalize(job_breakout, sec_b1, at_b1, exec_ok, cfg, structure=st_b1)

    assert at_b1.passed and at_b1.is_veteran_swing and at_b1.signal_track == "VETERAN_SWING", f"JOB B1 L2A failed: {[c.detail for c in at_b1.checks if not c.passed]}"
    assert at_b1.corridor_id == "CORRIDOR_E_VETERAN_SWING"
    assert sec_b1.passed, f"JOB B1 L1 failed: {[c.detail for c in sec_b1.checks if not c.passed]}"
    assert st_b1.passed and st_b1.regime == "BULLISH_CONSOLIDATION_BREAKOUT", f"JOB B1 L2B failed: {[c.detail for c in st_b1.checks if not c.passed]}"
    assert audit_b1.verdict == "ENTRY_READY"
    assert audit_b1.signal_track == "VETERAN_SWING"
    assert audit_b1.trade_plan is not None
    assert audit_b1.trade_plan.hard_stop_pct == 10.0
    assert audit_b1.trade_plan.tp1_pct == 18.0
    assert audit_b1.trade_plan.tp2_pct == 35.0
    msg_b1 = format_entry_alert(audit_b1)
    assert "[JALUR 2 · VETERAN SWING" in msg_b1
    assert "MODE KELUAR-MASUK CEPAT" in msg_b1
    assert "[JALUR 1" not in msg_b1

    # --- KASUS 2: JOB Pullback Reclaim #2 ($2.63M, 24h range lebar 67%, kotak 12h rapi 22%, reclaim hijau +8.3%) ---
    job_reclaim = _make_pair(
        mint="9Pq7aLAbhDG2tTnS22cm6kuysZVcZpLFE368HWuypump",
        pair_address="C3J1V8P3h3q7j7z7k3p2t8w4n5m6r1s9x2y3z4a5b6c7",
        symbol="JOB",
        name="DogWifJob",
        market_cap=2_630_000.0,
        liquidity_usd=172_000.0,
        vol_m5=5_800.0,
        vol_h1=42_000.0,
        vol_h6=195_000.0,
        vol_h24=680_000.0,
        buys_m5=52,
        sells_m5=40,  # 56.5% buy, $63/tx
        buys_h1=390,
        sells_h1=295,  # 56.9% buy
        buys_h6=1_520,
        sells_h6=1_350,  # 53.0% buy
        buys_h24=4_800,
        sells_h24=4_200,
        price_change_m5=2.8,
        price_change_h1=8.3,
        price_change_h6=18.5,
        price_change_h24=52.0,
        pool_count=3,
        is_boosted=True,
        has_socials=True,
        social_count=2,
        has_website=True,
        pair_created_at_ms=now_ms - 31 * 1440 * 60_000,
        feed_sources=("gecko_trending_24h", "dex_pumpswap"),
    )
    # 18 candle 1h: gelombang 1 dari $1.71M -> $2.86M (range 24h = 67% > 58%), lalu 12h terakhir pullback sehat ke $2.43M & reclaim ke $2.63M!
    candles_job_r2 = [
        [1, 1.72e-3, 1.78e-3, 1.71e-3, 1.76e-3, 15_000],
        [2, 1.76e-3, 1.96e-3, 1.75e-3, 1.92e-3, 44_000],
        [3, 1.92e-3, 2.28e-3, 1.90e-3, 2.23e-3, 58_000],
        [4, 2.23e-3, 2.55e-3, 2.20e-3, 2.48e-3, 49_000],
        [5, 2.48e-3, 2.86e-3, 2.45e-3, 2.79e-3, 62_000],  # Peak 24h $2.86M
        [6, 2.79e-3, 2.82e-3, 2.65e-3, 2.68e-3, 28_000],
        [7, 2.68e-3, 2.74e-3, 2.58e-3, 2.61e-3, 24_000],
        [8, 2.61e-3, 2.69e-3, 2.50e-3, 2.54e-3, 22_000],
        [9, 2.54e-3, 2.62e-3, 2.46e-3, 2.58e-3, 25_000],
        [10, 2.58e-3, 2.64e-3, 2.44e-3, 2.49e-3, 21_000],
        [11, 2.49e-3, 2.56e-3, 2.41e-3, 2.52e-3, 26_000],
        [12, 2.52e-3, 2.59e-3, 2.43e-3, 2.46e-3, 19_000],
        [13, 2.46e-3, 2.52e-3, 2.40e-3, 2.43e-3, 18_000],  # Pullback -15%
        [14, 2.43e-3, 2.51e-3, 2.41e-3, 2.48e-3, 22_000],  # Hijau
        [15, 2.48e-3, 2.50e-3, 2.43e-3, 2.44e-3, 16_000],
        [16, 2.44e-3, 2.55e-3, 2.42e-3, 2.51e-3, 27_000],  # Hijau
        [17, 2.51e-3, 2.67e-3, 2.49e-3, 2.63e-3, 42_000],  # Reclaim +4.8% (DD -8.0% dari $2.86M)
    ]
    at_r2 = evaluate_anti_top(job_reclaim, cfg, now_ms=now_ms)
    sec_r2 = evaluate_security(job_reclaim, job_rc, now_ms=now_ms, require_veteran_swing=at_r2.is_veteran_swing)
    st_r2 = evaluate_candle_structure(job_reclaim, at_r2, [], candles_job_r2, cfg)
    audit_r2 = score_and_finalize(job_reclaim, sec_r2, at_r2, exec_ok, cfg, structure=st_r2)

    assert at_r2.passed and at_r2.is_veteran_swing, f"JOB R2 L2A failed: {[c.detail for c in at_r2.checks if not c.passed]}"
    assert sec_r2.passed, f"JOB R2 L1 failed: {[c.detail for c in sec_r2.checks if not c.passed]}"
    assert st_r2.passed and st_r2.regime == "PULLBACK_RECLAIM", f"JOB R2 L2B failed: {[c.detail for c in st_r2.checks if not c.passed]}"
    assert audit_r2.verdict == "ENTRY_READY"
    assert audit_r2.signal_track == "VETERAN_SWING"

    # --- KASUS 3: JOB Titik Exhausted Live ($3.20M, 24h +77.3%, 5m -0.16%, Vol5m $1,866) -> WAJIB DITOLAK / BUKAN ENTRY! ---
    job_peak_exhausted = _make_pair(
        mint="9Pq7aLAbhDG2tTnS22cm6kuysZVcZpLFE368HWuypump",
        symbol="JOB",
        market_cap=3_200_000.0,
        liquidity_usd=194_920.0,
        vol_m5=1_866.0,
        vol_h1=45_000.0,
        vol_h6=240_000.0,
        vol_h24=910_000.0,
        buys_m5=18,
        sells_m5=20,
        buys_h1=320,
        sells_h1=280,
        buys_h6=1_800,
        sells_h6=1_600,
        buys_h24=5_400,
        sells_h24=4_600,
        price_change_m5=-0.16,
        price_change_h1=19.5,
        price_change_h6=42.0,
        price_change_h24=77.3,
        pair_created_at_ms=now_ms - 31 * 1440 * 60_000,
    )
    at_peak = evaluate_anti_top(job_peak_exhausted, cfg, now_ms=now_ms)
    assert not at_peak.passed
    assert any(c.id == "pre_ath_extension" and not c.passed for c in at_peak.checks)
    assert any(c.id == "parabolic_cap" and not c.passed for c in at_peak.checks)
    assert any(c.id == "orderflow_quality" and not c.passed for c in at_peak.checks)

    # --- KASUS 4: Koin baru usia 2 hari (< 7 hari) di MC $1.9M -> WAJIB HARD VETO Late-Stage Top, TIDAK bocor ke Jalur 2! ---
    young_midcap = _make_pair(
        symbol="YOUNG2M",
        market_cap=1_900_000.0,
        liquidity_usd=140_000.0,
        vol_m5=15_000.0,
        vol_h1=120_000.0,
        vol_h24=600_000.0,
        price_change_m5=4.0,
        price_change_h1=12.0,
        price_change_h6=18.0,
        price_change_h24=25.0,
        pair_created_at_ms=now_ms - 2 * 1440 * 60_000,
    )
    at_young = evaluate_anti_top(young_midcap, cfg, now_ms=now_ms)
    assert not at_young.passed and not at_young.wait_dip_only
    assert not at_young.is_veteran_swing
    assert at_young.signal_track == "EARLY_MICROCAP"
    assert any(c.id == "entry_corridor" and not c.passed and "Usia < 7 Hari" in c.detail for c in at_young.checks)

    # --- KASUS 5: Veteran Whale/Cabal (Top1 = 6.0% atau Holders = 900) -> WAJIB VETO di Layer 1! ---
    bad_vet_rc = dict(job_rc)
    bad_vet_rc["topHolders"] = [
        {"owner": "C3J1V8P3h3q7j7z7k3p2t8w4n5m6r1s9x2y3z4a5b6c7", "pct": 6.10},
        {"owner": "11111111111111111111111111111111111111111112", "pct": 6.00},  # > 3.5% Veteran limit!
    ] + job_rc["topHolders"][2:]
    sec_whale = evaluate_security(job_breakout, bad_vet_rc, now_ms=now_ms, require_veteran_swing=True)
    assert not sec_whale.passed
    assert any(c.id == "pareto_distribution" and not c.passed for c in sec_whale.checks)

    thin_vet_rc = dict(job_rc)
    thin_vet_rc["totalHolders"] = 900  # < 2,500 Veteran limit!
    sec_thin = evaluate_security(job_breakout, thin_vet_rc, now_ms=now_ms, require_veteran_swing=True)
    assert not sec_thin.passed
    assert any(c.id == "organic_holders" and not c.passed for c in sec_thin.checks)

    # --- KASUS 6: Track 1 Alert tetap [JALUR 1 ...] & Routing Chat Terpisah (TELEGRAM_SWING_CHAT_ID) ---
    early_pair = _make_pair(
        symbol="TRACK1",
        market_cap=68_000.0,
        liquidity_usd=18_500.0,
        vol_m5=16_000.0,
        vol_h1=70_000.0,
        vol_h24=70_000.0,
        buys_m5=150,
        sells_m5=95,
        buys_h1=620,
        sells_h1=400,
        buys_h24=620,
        sells_h24=400,
        price_change_m5=8.0,
        price_change_h1=65.0,
        price_change_h24=65.0,
        pool_count=2,
        pair_created_at_ms=now_ms - 25 * 60_000,
    )
    t1_rc = _clean_rugcheck()
    t1_rc["score_normalised"] = 1
    t1_rc["totalHolders"] = 650
    at_t1 = evaluate_anti_top(early_pair, cfg, now_ms=now_ms)
    sec_t1 = evaluate_security(early_pair, t1_rc, now_ms=now_ms)
    audit_t1 = score_and_finalize(early_pair, sec_t1, at_t1, exec_ok, cfg)
    assert audit_t1.verdict == "ENTRY_READY"
    assert audit_t1.signal_track == "EARLY_MICROCAP"
    msg_t1 = format_entry_alert(audit_t1)
    assert "[JALUR 1" in msg_t1
    assert "[JALUR 2" not in msg_t1

    cfg_split = BotConfig(telegram_bot_token="tok", telegram_chat_id="111", telegram_swing_chat_id="222")
    tg_split = TelegramNotifier(cfg_split)
    assert tg_split.target_chat_for_audit(audit_t1) == "111"
    assert tg_split.target_chat_for_audit(audit_b1) == "222"

    cfg_single = BotConfig(telegram_bot_token="tok", telegram_chat_id="111", telegram_swing_chat_id="")
    tg_single = TelegramNotifier(cfg_single)
    assert tg_single.target_chat_for_audit(audit_t1) == "111"
    assert tg_single.target_chat_for_audit(audit_b1) == "111"


def test_v57_meteora_dammv2_faucet_and_rugcheck_outage_fallback() -> None:
    """
    Replay v5.7 — Dua Perbaikan Infrastruktur Kritis (Kasus $FAUCET Fkr3YZRN...2nab):
      1) Bug DexScreener /tokens/v1/solana/ yang menyembunyikan pool lulusan Meteora DAMM-v2:
         menggabungkan raw pair v1 (meteoradbc Liq=None) + /latest/dex/tokens/ (3 pool Meteora aktif)
         wajib memilih pool Meteora DAMM-v2 utama ($30.2K LP, pool_count=3) tanpa double-counting.
      2) Outage global RugCheck API (HTTP 400):
         build_fallback_security_report() (Jupiter Token v2 + Solana RPC Token-2022 + GoPlus)
         wajib meloloskan $FAUCET yang bersih sekaligus tetap 100% FAIL-CLOSED pada token berbahaya
         (MintAuth aktif, isSus, Token-2022 tanpa verifikasi RPC, Token-2022 transferFee, LP non-launchpad).
      3) $fortnite2 (Paid Boost + micro-bot) & $offer (1-candle +87% spike / bleed) tetap WAJIB DITOLAK.
    """
    from bot.feeds import _merge_raw_pairs, _needs_latest_dex_fallback, pick_best_solana_pair
    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize
    from bot.security import TOKEN_2022_PROGRAM_ID, build_fallback_security_report

    cfg = BotConfig()
    now_ms = 1_795_914_300_000
    faucet_mint = "Fkr3YZRNvFxvyrJAdLotjkhPDrx6Jtptvp8k347y2nab"

    # 1. Simulasi raw response /tokens/v1/solana/ (hanya 1 pair meteoradbc Liq=None) vs /latest/dex/tokens/ (Meteora DAMM-v2)
    v1_raw = [
        {
            "chainId": "solana",
            "dexId": "meteoradbc",
            "pairAddress": "DwC1CJhoDeadCurvePair11111111111111111111111",
            "baseToken": {"address": faucet_mint, "name": "Faucet", "symbol": "FAUCET"},
            "quoteToken": {"address": SOL_MINT, "symbol": "SOL"},
            "priceUsd": "0.00002934",
            "marketCap": 29343,
            "liquidity": {"usd": None},
            "volume": {"m5": 0, "h1": 0, "h6": 21260, "h24": 21260},
            "txns": {"m5": {"buys": 0, "sells": 0}, "h1": {"buys": 0, "sells": 0}},
            "priceChange": {"m5": 0, "h1": 0, "h6": 1253, "h24": 1253},
            "pairCreatedAt": now_ms - 35 * 60_000,
            "info": {"socials": [{"type": "twitter", "url": "https://x.com/faucet"}], "websites": [{"url": "https://faucetsolana.fun"}]},
        }
    ]
    best_v1 = pick_best_solana_pair(v1_raw, faucet_mint, feed_sources=("gecko_trending_5m",))
    assert _needs_latest_dex_fallback(best_v1) is True

    latest_raw = [
        v1_raw[0],  # duplikat yang harus ter-deduplikasi bersih
        {
            "chainId": "solana",
            "dexId": "meteora",
            "pairAddress": "Ew9jjnxgZ77BMyeW48mhiA1qF76EZ6iM3V4sgBDRfbec",
            "baseToken": {"address": faucet_mint, "name": "Faucet", "symbol": "FAUCET"},
            "quoteToken": {"address": SOL_MINT, "symbol": "SOL"},
            "priceUsd": "0.00009572",
            "marketCap": 95720,
            "liquidity": {"usd": 24500},
            "volume": {"m5": 38582, "h1": 182000, "h6": 220000, "h24": 220000},
            "txns": {
                "m5": {"buys": 395, "sells": 245},
                "h1": {"buys": 1850, "sells": 1220},
                "h6": {"buys": 2100, "sells": 1400},
                "h24": {"buys": 2100, "sells": 1400},
            },
            "priceChange": {"m5": 14.5, "h1": 165.0, "h6": 225.0, "h24": 225.0},
            "pairCreatedAt": now_ms - 35 * 60_000,
        },
        {
            "chainId": "solana",
            "dexId": "meteora",
            "pairAddress": "3mVtpVF5ySpkp4s1zPTPKHsNsPTbEfvrYfBCYfkrLFMK",
            "baseToken": {"address": faucet_mint, "name": "Faucet", "symbol": "FAUCET"},
            "quoteToken": {"address": SOL_MINT, "symbol": "SOL"},
            "priceUsd": "0.00009572",
            "marketCap": 95720,
            "liquidity": {"usd": 2650},
            "volume": {"m5": 2100, "h1": 18000, "h24": 22000},
            "pairCreatedAt": now_ms - 25 * 60_000,
        },
        {
            "chainId": "solana",
            "dexId": "meteora",
            "pairAddress": "2wsg9C5ht4NgFvdnVn4r6MbNzSEX2CvwmJLvNSHN9XE1",
            "baseToken": {"address": faucet_mint, "name": "Faucet", "symbol": "FAUCET"},
            "quoteToken": {"address": SOL_MINT, "symbol": "SOL"},
            "priceUsd": "0.00009572",
            "marketCap": 95720,
            "liquidity": {"usd": 2724},
            "volume": {"m5": 1800, "h1": 14000, "h24": 18000},
            "pairCreatedAt": now_ms - 20 * 60_000,
        },
    ]
    merged = _merge_raw_pairs(v1_raw, latest_raw)
    assert len(merged) == 4  # duplikat pairAddress v1 tidak masuk dua kali
    faucet_pair = pick_best_solana_pair(merged, faucet_mint, feed_sources=("gecko_trending_5m", "dex_meteora"))
    assert faucet_pair is not None
    assert faucet_pair.dex_id == "meteora"
    assert faucet_pair.pair_address == "Ew9jjnxgZ77BMyeW48mhiA1qF76EZ6iM3V4sgBDRfbec"
    assert faucet_pair.liquidity_usd == 24500.0
    assert faucet_pair.pool_count == 3
    assert faucet_pair.has_socials and faucet_pair.has_website

    # 2. Simulasi RugCheck Outage Global (HTTP 400) -> Fallback Jupiter Token v2 pada $FAUCET wajib LOLOS L1 & ENTRY_READY!
    jup_faucet = {
        "id": faucet_mint,
        "symbol": "FAUCET",
        "dev": "Ts7DVJwiukpHrKT2GU9oZRWEKtmRmvqSvNW3M9MV5mZ",
        "tokenProgram": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "holderCount": 1540,
        "organicScore": 69.6,
        "launchpad": "met-dbc",
        "graduatedPool": "Ew9jjnxgZ77BMyeW48mhiA1qF76EZ6iM3V4sgBDRfbec",
        "liquidity": 24500.0,
        "audit": {
            "mintAuthorityDisabled": True,
            "freezeAuthorityDisabled": True,
            "topHoldersPercentage": 18.83,
            "devMigrations": 1,
            "devMints": 1,
        },
    }
    fb_report = build_fallback_security_report(faucet_mint, faucet_pair, jup_faucet)
    assert fb_report is not None
    at_faucet = evaluate_anti_top(faucet_pair, cfg, now_ms=now_ms)
    sec_faucet = evaluate_security(faucet_pair, fb_report, now_ms=now_ms)
    assert at_faucet.passed, f"FAUCET L2A failed: {[c.detail for c in at_faucet.checks if not c.passed]}"
    assert sec_faucet.passed, f"FAUCET L1 Fallback failed: {[c.detail for c in sec_faucet.checks if not c.passed]}"
    assert any("Fallback" in c.actual for c in sec_faucet.checks if c.id == "rugcheck_integrity")

    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(
            GateCheck("jup_rt", "EXECUTION", "RT", True, "PASS", "-1.2%", "<=4.5%", "OK"),
        ),
        round_trip_loss_01_sol_pct=1.2,
        depth_loss_1_sol_pct=4.5,
        buy_impact_01_sol_pct=0.4,
        sell_impact_01_sol_pct=0.8,
    )
    audit_faucet = score_and_finalize(faucet_pair, sec_faucet, at_faucet, exec_ok, cfg)
    assert audit_faucet.verdict == "ENTRY_READY"
    assert audit_faucet.signal_track == "EARLY_MICROCAP"

    # 3. Verifikasi FAIL-CLOSED Fallback pada skenario berbahaya:
    # (a) Mint Authority masih aktif -> VETO
    jup_mint_active = {**jup_faucet, "audit": {**jup_faucet["audit"], "mintAuthorityDisabled": False}}
    sec_mint_bad = evaluate_security(faucet_pair, build_fallback_security_report(faucet_mint, faucet_pair, jup_mint_active), now_ms=now_ms)
    assert not sec_mint_bad.passed
    assert any(c.id == "authorities_revoked" and not c.passed for c in sec_mint_bad.checks)

    # (b) Jupiter isSus=True -> VETO
    jup_sus = {**jup_faucet, "audit": {**jup_faucet["audit"], "isSus": True}}
    sec_sus = evaluate_security(faucet_pair, build_fallback_security_report(faucet_mint, faucet_pair, jup_sus), now_ms=now_ms)
    assert not sec_sus.passed
    assert any(c.id == "rugcheck_integrity" and not c.passed for c in sec_sus.checks)

    # (c) Token-2022 TANPA verifikasi RPC/GoPlus -> WAJIB FAIL-CLOSED VETO!
    jup_t22 = {**jup_faucet, "tokenProgram": TOKEN_2022_PROGRAM_ID}
    sec_t22_unverified = evaluate_security(faucet_pair, build_fallback_security_report(faucet_mint, faucet_pair, jup_t22), now_ms=now_ms)
    assert not sec_t22_unverified.passed
    assert any(c.id == "token2022_extensions" and not c.passed for c in sec_t22_unverified.checks)

    # (d) Token-2022 DENGAN verifikasi RPC bersih (hanya metadataPointer + tokenMetadata) -> LOLOS token2022_extensions!
    rpc_clean_t22 = {
        "result": {
            "value": {
                "data": {
                    "parsed": {
                        "info": {
                            "mintAuthority": None,
                            "freezeAuthority": None,
                            "extensions": [
                                {"extension": "metadataPointer", "state": {}},
                                {"extension": "tokenMetadata", "state": {}},
                            ],
                        }
                    }
                }
            }
        }
    }
    sec_t22_clean = evaluate_security(
        faucet_pair,
        build_fallback_security_report(faucet_mint, faucet_pair, jup_t22, rpc_account_info=rpc_clean_t22),
        now_ms=now_ms,
    )
    assert sec_t22_clean.passed

    # (e) Token-2022 DENGAN transferFee di RPC -> WAJIB VETO!
    rpc_fee_t22 = {
        "result": {
            "value": {
                "data": {
                    "parsed": {
                        "info": {
                            "mintAuthority": None,
                            "freezeAuthority": None,
                            "extensions": [{"extension": "transferFeeConfig", "state": {"fee": 500}}],
                        }
                    }
                }
            }
        }
    }
    sec_t22_fee = evaluate_security(
        faucet_pair,
        build_fallback_security_report(faucet_mint, faucet_pair, jup_t22, rpc_account_info=rpc_fee_t22),
        now_ms=now_ms,
    )
    assert not sec_t22_fee.passed
    assert any(c.id == "token2022_extensions" and not c.passed for c in sec_t22_fee.checks)

    # (f) Pool manual non-launchpad (launchpad=None, graduatedPool=None) -> WAJIB VETO lp_lock!
    jup_manual_pool = {**jup_faucet, "launchpad": None, "graduatedPool": None}
    sec_manual = evaluate_security(
        faucet_pair,
        build_fallback_security_report(faucet_mint, faucet_pair, jup_manual_pool),
        now_ms=now_ms,
    )
    assert not sec_manual.passed
    assert any(c.id == "lp_lock" and not c.passed for c in sec_manual.checks)

    # 4. Pastikan $fortnite2 (Paid Boost + micro-bot) & $offer (bleed/micro-bot) tetap WAJIB DITOLAK di v5.7!
    fortnite2_pair = _make_pair(
        mint="9WX6FsC8DGCvGBn4GYwZuGR4cAGCZqYtpKopRBVxpump",
        symbol="fortnite2",
        market_cap=66_476.0,
        liquidity_usd=17_517.0,
        vol_m5=3_179.0,
        vol_h1=151_071.0,
        vol_h6=376_366.0,
        vol_h24=376_366.0,
        buys_m5=105,
        sells_m5=32,
        buys_h1=2147,
        sells_h1=1302,
        price_change_m5=1.9,
        price_change_h1=-39.9,
        price_change_h6=138.0,
        price_change_h24=138.0,
        pool_count=1,
        is_boosted=True,
        pair_created_at_ms=now_ms - 182 * 60_000,
    )
    at_fn2 = evaluate_anti_top(fortnite2_pair, cfg, now_ms=now_ms)
    assert not at_fn2.passed and not at_fn2.wait_dip_only
    assert any(c.id == "paid_boost_guard" and not c.passed for c in at_fn2.checks)

    offer_spike_pair = _make_pair(
        mint="B4RqTTJu9beiXiZHVPmHQhQ24Vk5bdsG6q8pVgUvpump",
        symbol="offer",
        market_cap=91_889.0,
        liquidity_usd=20_050.0,
        vol_m5=53_773.0,
        vol_h1=58_000.0,
        vol_h6=70_000.0,
        vol_h24=70_000.0,
        buys_m5=210,
        sells_m5=110,
        buys_h1=320,
        sells_h1=200,
        price_change_m5=66.0,
        price_change_h1=65.0,
        price_change_h6=140.0,
        price_change_h24=140.0,
        pool_count=1,
        pair_created_at_ms=now_ms - 160 * 60_000,
    )
    at_offer = evaluate_anti_top(offer_spike_pair, cfg, now_ms=now_ms)
    assert not at_offer.passed
    assert any(c.id == "parabolic_cap" and not c.passed for c in at_offer.checks)


def test_v58_infinite_multipool_enrichment_and_mega_viral_reclaim() -> None:
    """
    Replay v5.8 — Multi-Pool Truncation Enrichment & Mega-Viral Tier B Reclaim ($INFINITE):
      1) DexScreener /tokens/v1/solana/ memotong 29 pair tambahan $INFINITE dan hanya mengembalikan 1 pair PumpSwap
         ($195K MC, Vol1h $1.77M, Vol5m $94K, $46/tx). _needs_latest_dex_fallback() wajib True!
      2) Setelah digabung dengan /latest/dex/tokens/ (2 pool Meteora DLMM $12K + $11.7K), pool_count menjadi 3
         tanpa duplikasi -> LOLOS L2A (Mega-Viral Tier B + bebas single_pool_high_mc_fragile), LOLOS L1, dan ENTRY_READY!
      3) Konsolidasi hijau tipis (5m +0.5%) saat Turn1h 9.1x pada Mega-Viral tetap aman (tidak kena false-veto wash-churn).
      4) Pump 1-pool PvP ($195K, 1 pool, $46/tx), wash-bot $GROKTIMUS ($6.9/tx), dan Veteran Swing overextended (+45% 1h)
         tetap 100% DITOLAK (nol overlap Track 1 vs Track 2).
    """
    from bot.feeds import _merge_raw_pairs, _needs_latest_dex_fallback, pick_best_solana_pair
    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize

    cfg = BotConfig()
    now_ms = 1_795_960_000_000
    inf_mint = "daKZvBEvEvtnX5nhHjoNiuSTWQu5EFWBEJDPkZnm7or"

    # 1. Simulasi /tokens/v1/solana/ hanya mengembalikan 1 pair PumpSwap (pool tambahan terpotong)
    v1_raw = [
        {
            "chainId": "solana",
            "dexId": "pumpswap",
            "pairAddress": "InfPumpSwapMainPool1111111111111111111111111",
            "baseToken": {"address": inf_mint, "name": "FORTNITE INFINITE", "symbol": "INFINITE"},
            "quoteToken": {"address": SOL_MINT, "symbol": "SOL"},
            "priceUsd": "0.000195",
            "marketCap": 195_000,
            "liquidity": {"usd": 48_000},
            "volume": {"m5": 94_000, "h1": 1_770_000, "h6": 1_770_000, "h24": 1_770_000},
            "txns": {
                "m5": {"buys": 1160, "sells": 880},   # 2040 tx -> $46.08/tx, 56.9% buy
                "h1": {"buys": 14200, "sells": 11800},  # 54.6% buy
                "h6": {"buys": 14200, "sells": 11800},
                "h24": {"buys": 14200, "sells": 11800},
            },
            "priceChange": {"m5": 4.2, "h1": 580.0, "h6": 580.0, "h24": 580.0},
            "pairCreatedAt": now_ms - 28 * 60_000,
            "info": {"socials": [{"type": "twitter", "url": "https://x.com/infinite"}]},
        }
    ]
    best_v1 = pick_best_solana_pair(v1_raw, inf_mint, feed_sources=("gecko_trending_5m", "dex_pumpswap"))
    assert best_v1 is not None and best_v1.pool_count == 1
    assert _needs_latest_dex_fallback(best_v1) is True

    # Sebelum enrichment (pool_count=1), 1-pool PvP $195K dengan $46/tx WAJIB tetap ditolak!
    at_single_pool = evaluate_anti_top(best_v1, cfg, now_ms=now_ms)
    assert not at_single_pool.passed
    assert any(c.id == "orderflow_quality" and not c.passed for c in at_single_pool.checks)

    # 2. Gabung dengan /latest/dex/tokens/ (mengandung duplikat v1 + 2 pool Meteora DLMM aktif)
    latest_raw = [
        v1_raw[0],
        {
            "chainId": "solana",
            "dexId": "meteora",
            "pairAddress": "InfMeteoraDlmmPoolA2222222222222222222222222",
            "baseToken": {"address": inf_mint, "name": "FORTNITE INFINITE", "symbol": "INFINITE"},
            "quoteToken": {"address": SOL_MINT, "symbol": "SOL"},
            "priceUsd": "0.000195",
            "marketCap": 195_000,
            "liquidity": {"usd": 12_000},
            "volume": {"m5": 11_000, "h1": 160_000, "h24": 160_000},
            "pairCreatedAt": now_ms - 20 * 60_000,
        },
        {
            "chainId": "solana",
            "dexId": "meteora",
            "pairAddress": "InfMeteoraDlmmPoolB3333333333333333333333333",
            "baseToken": {"address": inf_mint, "name": "FORTNITE INFINITE", "symbol": "INFINITE"},
            "quoteToken": {"address": SOL_MINT, "symbol": "SOL"},
            "priceUsd": "0.000195",
            "marketCap": 195_000,
            "liquidity": {"usd": 11_700},
            "volume": {"m5": 9_500, "h1": 140_000, "h24": 140_000},
            "pairCreatedAt": now_ms - 18 * 60_000,
        },
    ]
    merged = _merge_raw_pairs(v1_raw, latest_raw)
    assert len(merged) == 3
    inf_pair = pick_best_solana_pair(merged, inf_mint, feed_sources=("gecko_trending_5m", "dex_pumpswap"))
    assert inf_pair is not None
    assert inf_pair.pool_count == 3
    assert _needs_latest_dex_fallback(inf_pair) is False

    at_inf = evaluate_anti_top(inf_pair, cfg, now_ms=now_ms)
    assert at_inf.passed, f"INFINITE L2A failed: {[c.detail for c in at_inf.checks if not c.passed]}"
    assert at_inf.signal_track == "EARLY_MICROCAP"

    rug_inf = _clean_rugcheck()
    rug_inf["score_normalised"] = 1
    rug_inf["totalHolders"] = 8752
    rug_inf["markets"] = [{"marketType": "pumpswap", "lp": {"lpLockedPct": 99.8, "lpLockedUSD": 48000}}]
    rug_inf["topHolders"] = [
        {"owner": "InfHolder1111111111111111111111111111111111", "pct": 2.65},
        {"owner": "InfHolder2222222222222222222222222222222222", "pct": 2.10},
        {"owner": "InfHolder3333333333333333333333333333333333", "pct": 1.65},
        {"owner": "InfHolder4444444444444444444444444444444444", "pct": 1.30},
        {"owner": "InfHolder5555555555555555555555555555555555", "pct": 1.05},
        {"owner": "InfHolder6666666666666666666666666666666666", "pct": 0.85},
    ]
    sec_inf = evaluate_security(inf_pair, rug_inf, now_ms=now_ms)
    assert sec_inf.passed, f"INFINITE L1 failed: {[c.detail for c in sec_inf.checks if not c.passed]}"

    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(GateCheck("jup_rt", "EXECUTION", "RT", True, "PASS", "-1.1%", "<=4.5%", "OK"),),
        round_trip_loss_01_sol_pct=1.1,
        depth_loss_1_sol_pct=3.8,
        buy_impact_01_sol_pct=0.4,
        sell_impact_01_sol_pct=0.7,
    )
    audit_inf = score_and_finalize(inf_pair, sec_inf, at_inf, exec_ok, cfg)
    assert audit_inf.verdict == "ENTRY_READY"
    assert audit_inf.signal_track == "EARLY_MICROCAP"

    # 3. Konsolidasi hijau ringan (+0.5% 5m) pada Mega-Viral Multi-Pool Turn1h=9.1x tetap lolos (tidak false-veto wash-churn)
    from dataclasses import replace

    inf_mild_green = replace(inf_pair, price_change_m5=0.5)
    at_mild = evaluate_anti_top(inf_mild_green, cfg, now_ms=now_ms)
    assert at_mild.passed, f"INFINITE mild green reclaim failed: {[c.detail for c in at_mild.checks if not c.passed]}"

    # 4. Wash-bot $GROKTIMUS ($6.9/tx meski multi-pool) tetap 100% VETO!
    grok_pair = replace(
        inf_pair,
        mint="569Mcff7sfW4C1JryZN67YUYjNfE6zMhX1Sx4co8pump",
        symbol="GROKTIMUS",
        vol_m5=69_000.0,
        buys_m5=5500,
        sells_m5=4500,  # 10,000 tx -> $6.9/tx!
    )
    at_grok = evaluate_anti_top(grok_pair, cfg, now_ms=now_ms)
    assert not at_grok.passed and not at_grok.wait_dip_only
    assert any(c.id == "orderflow_quality" and not c.passed for c in at_grok.checks)

    # 5. Nol overlap Jalur 1 vs Jalur 2: Veteran Swing (>=7hri, $2.2M MC) dengan 1h +45% WAJIB tidak lolos viral bypass!
    vet_overheated = _make_pair(
        mint="9Pq7aLAbhDG2tTnS22cm6kuysZVcZpLFE368HWuypump",
        symbol="JOB",
        market_cap=2_200_000.0,
        liquidity_usd=210_000.0,
        vol_m5=70_000.0,
        vol_h1=620_000.0,
        vol_h6=1_200_000.0,
        vol_h24=2_100_000.0,
        buys_m5=520,
        sells_m5=380,  # $77.8/tx
        buys_h1=4100,
        sells_h1=3200,
        buys_h6=8500,
        sells_h6=7200,
        buys_h24=16000,
        sells_h24=14000,
        price_change_m5=6.0,
        price_change_h1=45.0,  # > +28% batas Veteran Swing!
        price_change_h6=28.0,
        price_change_h24=42.0,
        pool_count=3,
        pair_created_at_ms=now_ms - 18 * 24 * 60 * 60_000,
    )
    at_vet = evaluate_anti_top(vet_overheated, cfg, now_ms=now_ms)
    assert at_vet.signal_track == "VETERAN_SWING"
    assert not at_vet.passed
    assert any(c.id == "parabolic_cap" and not c.passed for c in at_vet.checks)


def test_v59_micro_scalp_20k_to_70k_and_tri_track_isolation() -> None:
    """
    Replay v5.9 — Arsitektur Tri-Track Zero Overlap (Jalur 3: MICRO_SCALP $20K-$42K -> TP $68K-$72K):
      1) Koin post-migrasi DEX (PumpSwap) bersih di MC $22K & $34K (LP >= $8.5K & >= 22% MC, 0 Boost,
         5m reclaim hijau, Vol5m >= $3.5K, Vol1h >= $22K, >= 180H, RC <= 15, Dev <= 2%, Jupiter RT lolos)
         -> WAJIB lolos sebagai MICRO_SCALP, verdict ENTRY_READY, SL -18%, TP2 $68K-$72K, dan alert kuning 🟡!
      2) Bonding curve mentah (pumpfun / meteoradbc) di MC $22K -> WAJIB HARD VETO di Layer 2A.
      3) Falling knife (5m -2% atau 1h -25%), Paid Boost, atau wash-bot ($15/tx) di MC $28K-$30K -> WAJIB VETO.
      4) Keamanan lemah di MC $28K (holders=110 < 180, holders=0 fail-closed, RC=22 > 15, atau Dev=2.4% > 2.0%)
         -> WAJIB HARD VETO di Layer 1 (require_micro_scalp=True).
      5) Isolasi nol-overlap Tri-Track:
         - $22K-$42K -> MICRO_SCALP (CORRIDOR_M_MICRO_SCALP)
         - $48K -> EARLY_MICROCAP (CORRIDOR_A_EARLY)
         - $2.2M >=7hri -> VETERAN_SWING (CORRIDOR_E_VETERAN_SWING)
         - Routing TELEGRAM_MICRO_CHAT_ID terpisah (dan fallback ke TELEGRAM_CHAT_ID jika kosong).
    """
    from dataclasses import replace

    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize
    from bot.telegram_notifier import TelegramNotifier, format_entry_alert

    cfg = BotConfig()
    now_ms = 1_796_000_000_000

    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(GateCheck("jup_rt", "EXECUTION", "RT", True, "PASS", "-1.4%", "<=4.5%", "OK"),),
        round_trip_loss_01_sol_pct=1.4,
        depth_loss_1_sol_pct=6.2,
        buy_impact_01_sol_pct=0.5,
        sell_impact_01_sol_pct=0.9,
    )

    clean_micro_rc = _clean_rugcheck()
    clean_micro_rc["score_normalised"] = 3
    clean_micro_rc["risks"] = []
    clean_micro_rc["totalHolders"] = 220  # $100/H at $22K, $154/H at $34K (<= $200/H)
    clean_micro_rc["markets"] = [
        {"marketType": "pumpswap", "lp": {"lpLockedPct": 99.5, "lpLockedUSD": 9_500}}
    ]

    # --- 1A. Koin Post-Migrasi Bersih di MC $22K (Dip-Reclaim) ---
    micro_22k = _make_pair(
        mint="Micro22kCleanPostMigrationDex111111111111111",
        symbol="MICRO22K",
        name="Micro Clean Reclaim",
        dex_id="pumpswap",
        market_cap=22_000.0,
        liquidity_usd=9_500.0,  # 43.2% MC >= 22% & >= $8.5K
        vol_m5=4_800.0,
        vol_h1=32_000.0,        # Turn1h = 1.45x >= 0.65x
        vol_h6=48_000.0,
        vol_h24=48_000.0,
        buys_m5=82,
        sells_m5=58,            # 140 tx -> $34.3/tx, 58.6% buy
        buys_h1=540,
        sells_h1=440,           # 980 tx -> $32.7/tx, 55.1% buy
        buys_h6=820,
        sells_h6=680,
        buys_h24=820,
        sells_h24=680,
        price_change_m5=4.5,
        price_change_h1=-5.0,   # Dip-reclaim sehat dalam [-10%, +140%]
        price_change_h6=12.0,
        price_change_h24=12.0,
        pool_count=1,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        pair_created_at_ms=now_ms - 45 * 60_000,
    )
    at_22 = evaluate_anti_top(micro_22k, cfg, now_ms=now_ms)
    assert at_22.passed, f"MICRO22K L2A failed: {[c.detail for c in at_22.checks if not c.passed]}"
    assert at_22.is_micro_scalp is True
    assert at_22.signal_track == "MICRO_SCALP"
    assert at_22.corridor_id == "CORRIDOR_M_MICRO_SCALP"

    sec_22 = evaluate_security(micro_22k, clean_micro_rc, now_ms=now_ms, require_micro_scalp=True)
    assert sec_22.passed, f"MICRO22K L1 failed: {[c.detail for c in sec_22.checks if not c.passed]}"

    audit_22 = score_and_finalize(micro_22k, sec_22, at_22, exec_ok, cfg)
    assert audit_22.verdict == "ENTRY_READY"
    assert audit_22.signal_track == "MICRO_SCALP"
    assert audit_22.trade_plan is not None
    assert audit_22.trade_plan.hard_stop_pct == 18.0
    assert 68_000.0 <= audit_22.trade_plan.tp2_mc <= 72_000.0

    msg_22 = format_entry_alert(audit_22)
    assert msg_22.startswith("🟡")
    assert "[JALUR 3 · MICRO-SCALP" in msg_22
    assert "jup.ag" in msg_22
    assert "[JALUR 1" not in msg_22 and "[JALUR 2" not in msg_22

    # --- 1B. Koin Post-Migrasi Bersih di MC $34K ---
    micro_34k = replace(
        micro_22k,
        mint="Micro34kCleanPostMigrationDex222222222222222",
        symbol="MICRO34K",
        market_cap=34_000.0,
        liquidity_usd=12_000.0,  # 35.3% MC >= 22%
        vol_m5=6_200.0,
        vol_h1=44_000.0,
        price_change_m5=6.2,
        price_change_h1=28.0,
    )
    at_34 = evaluate_anti_top(micro_34k, cfg, now_ms=now_ms)
    sec_34 = evaluate_security(micro_34k, clean_micro_rc, now_ms=now_ms, require_micro_scalp=True)
    audit_34 = score_and_finalize(micro_34k, sec_34, at_34, exec_ok, cfg)
    assert at_34.passed and at_34.is_micro_scalp and sec_34.passed
    assert audit_34.verdict == "ENTRY_READY"
    assert audit_34.trade_plan is not None
    assert 68_000.0 <= audit_34.trade_plan.tp2_mc <= 72_000.0

    # --- 2. Bonding Curve Mentah (pumpfun / meteoradbc) di $22K -> WAJIB HARD VETO ---
    for bc_dex in ("pumpfun", "meteoradbc"):
        bc_pair = replace(micro_22k, dex_id=bc_dex)
        at_bc = evaluate_anti_top(bc_pair, cfg, now_ms=now_ms)
        assert not at_bc.passed and not at_bc.wait_dip_only
        assert any(c.id == "entry_corridor" and not c.passed for c in at_bc.checks)

    # --- 3. Falling Knife, Paid Boost, & Wash-Bot di $28K-$30K -> WAJIB VETO ---
    knife_5m = replace(micro_22k, market_cap=28_000.0, price_change_m5=-2.0)
    at_k5 = evaluate_anti_top(knife_5m, cfg, now_ms=now_ms)
    assert not at_k5.passed

    knife_1h = replace(micro_22k, market_cap=28_000.0, price_change_h1=-25.0)
    at_k1h = evaluate_anti_top(knife_1h, cfg, now_ms=now_ms)
    assert not at_k1h.passed

    boosted_micro = replace(micro_22k, market_cap=30_000.0, is_boosted=True)
    at_boost = evaluate_anti_top(boosted_micro, cfg, now_ms=now_ms)
    assert not at_boost.passed
    assert any(c.id == "paid_boost_guard" and not c.passed for c in at_boost.checks)

    wash_micro = replace(micro_22k, market_cap=30_000.0, vol_m5=4_500.0, buys_m5=180, sells_m5=120)  # $15/tx < $25/tx
    at_wash = evaluate_anti_top(wash_micro, cfg, now_ms=now_ms)
    assert not at_wash.passed
    assert any(c.id == "orderflow_quality" and not c.passed for c in at_wash.checks)

    # --- 4. Layer 1 Security Fail-Closed untuk Micro-Scalp ---
    micro_28k = replace(micro_22k, market_cap=28_000.0, liquidity_usd=10_500.0)

    rc_low_holders = {**clean_micro_rc, "totalHolders": 110}
    sec_low_h = evaluate_security(micro_28k, rc_low_holders, now_ms=now_ms, require_micro_scalp=True)
    assert not sec_low_h.passed
    assert any(c.id == "organic_holders" and not c.passed for c in sec_low_h.checks)

    rc_zero_holders = {**clean_micro_rc, "totalHolders": 0}
    sec_zero_h = evaluate_security(micro_28k, rc_zero_holders, now_ms=now_ms, require_micro_scalp=True)
    assert not sec_zero_h.passed
    assert any(c.id == "organic_holders" and not c.passed for c in sec_zero_h.checks)

    rc_high_score = {**clean_micro_rc, "score_normalised": 22}
    sec_rc = evaluate_security(micro_28k, rc_high_score, now_ms=now_ms, require_micro_scalp=True)
    assert not sec_rc.passed
    assert any(c.id == "rugcheck_integrity" and not c.passed for c in sec_rc.checks)

    rc_dev_24 = {
        **clean_micro_rc,
        "creator": "DevWalletMicroScalpTest111111111111111111111",
        "topHolders": [
            {"owner": "DevWalletMicroScalpTest111111111111111111111", "pct": 2.4},
            *clean_micro_rc["topHolders"][1:],
        ],
    }
    sec_dev = evaluate_security(micro_28k, rc_dev_24, now_ms=now_ms, require_micro_scalp=True)
    assert not sec_dev.passed
    assert any(c.id == "dev_supply" and not c.passed for c in sec_dev.checks)

    # --- 5. Isolasi Nol-Overlap Tri-Track & Routing Chat Telegram ---
    early_48k = _make_pair(
        symbol="EARLY48K",
        market_cap=48_000.0,
        liquidity_usd=16_000.0,
        vol_m5=12_000.0,
        vol_h1=48_000.0,
        vol_h24=48_000.0,
        buys_m5=110,
        sells_m5=70,
        buys_h1=450,
        sells_h1=320,
        price_change_m5=6.0,
        price_change_h1=45.0,
        price_change_h24=45.0,
        pair_created_at_ms=now_ms - 30 * 60_000,
    )
    at_48 = evaluate_anti_top(early_48k, cfg, now_ms=now_ms)
    assert at_48.corridor_id == "CORRIDOR_A_EARLY"
    assert at_48.signal_track == "EARLY_MICROCAP"
    assert at_48.is_micro_scalp is False

    cfg_split = BotConfig(
        telegram_bot_token="tok",
        telegram_chat_id="111",
        telegram_swing_chat_id="222",
        telegram_micro_chat_id="333",
    )
    tg_split = TelegramNotifier(cfg_split)
    assert tg_split.target_chat_for_audit(audit_22) == "333"

    cfg_fallback = BotConfig(
        telegram_bot_token="tok",
        telegram_chat_id="111",
        telegram_swing_chat_id="222",
        telegram_micro_chat_id="",
    )
    tg_fb = TelegramNotifier(cfg_fallback)
    assert tg_fb.target_chat_for_audit(audit_22) == "111"


def test_v60_jiew_fresh_grad_ignition_and_quad_track_zero_overlap():
    """
    v6.0 Quad-Track Zero-Overlap:
    1) Replay forensik $Jiew (9cR9ZDLU...pump) di menit ke-3 pasca-migrasi ($34.6K MC, Vol5m $27.5K, RC=1, LP Lock 100%)
       -> Lolos Jalur 4 (FRESH_GRAD_IGNITION), judul alert oranye tersendiri [JALUR 4 · FRESH-GRAD IGNITION],
          TP2 $70K–$72K (jauh di atas $60K) sebelum fase peak $151K!
    2) Fresh-Grad bersih di MC $22K menit ke-4 (Vol5m $16K, LP $9.5K, 240H) -> ENTRY_READY dengan TP2 $70,000.
    3) Dead-cat bounce di Jalur 3 ($26K usia 25m, Vol5m $4K vs Vol1h $60K -> accel 0.80x < 1.15x) -> HARD VETO!
    4) Fresh-Grad gagal L1 ultra-ketat (LP Lock 82% < 90%, RC=8 > 5, Dev 1.5% > 1%, Holders 150 < 200) -> HARD VETO!
    5) Nol-overlap 4 jalur & routing TELEGRAM_FRESH_GRAD_CHAT_ID -> TELEGRAM_MICRO_CHAT_ID -> TELEGRAM_CHAT_ID.
    """
    from dataclasses import replace
    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure
    from bot.telegram_notifier import TelegramNotifier, format_entry_alert

    cfg = BotConfig()
    now_ms = 1_770_000_000_000
    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(GateCheck("jup_rt", "EXECUTION", "RT", True, "PASS", "-1.4%", "<=4.5%", "OK"),),
        round_trip_loss_01_sol_pct=1.4,
        depth_loss_1_sol_pct=4.5,
        buy_impact_01_sol_pct=0.25,
        sell_impact_01_sol_pct=0.85,
    )

    clean_jiew_rc = _clean_rugcheck()
    clean_jiew_rc["score_normalised"] = 1
    clean_jiew_rc["risks"] = []
    clean_jiew_rc["totalHolders"] = 320
    clean_jiew_rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "BCXrDd8zJiewPumpSwapPool11111111111111111111",
            "lp": {
                "baseMint": "9cR9ZDLUjFsgWUSV2sPniq86xcddXqxpWsm94qoxpump",
                "quoteMint": "So11111111111111111111111111111111111111112",
                "baseUSD": 5_250.0,
                "quoteUSD": 5_250.0,
                "lpLockedPct": 100.0,
                "lpLockedUSD": 10_500.0,
            },
        }
    ]

    # --- 1. Replay $Jiew di menit ke-3 pasca-migrasi ($34.6K MC, Vol5m $27.5K) ---
    jiew_m3 = _make_pair(
        mint="9cR9ZDLUjFsgWUSV2sPniq86xcddXqxpWsm94qoxpump",
        pair_address="BCXrDd8zJiewPumpSwapPool11111111111111111111",
        dex_id="pumpswap",
        symbol="Jiew",
        name="Jiew",
        market_cap=34_600.0,
        liquidity_usd=10_500.0,  # 30.3% MC >= 22%
        vol_m5=27_500.0,  # Turn5m 0.79x >= 0.45x
        vol_h1=27_500.0,
        vol_h24=27_500.0,
        buys_m5=216,
        sells_m5=144,  # 360 tx >= 60, Buy 60% >= 56%, ticket $76.4 >= $28
        buys_h1=216,
        sells_h1=144,
        buys_h24=216,
        sells_h24=144,
        price_change_m5=12.0,  # [+2%, +22%]
        price_change_h1=15.0,
        price_change_h6=15.0,
        price_change_h24=15.0,
        pool_count=1,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        pair_created_at_ms=now_ms - 3 * 60_000,  # 3 menit pasca-migrasi!
        feed_sources=("jup_organic_5m", "gecko_trending_5m"),
    )
    at_jiew = evaluate_anti_top(jiew_m3, cfg, now_ms=now_ms)
    sec_jiew = evaluate_security(
        jiew_m3,
        clean_jiew_rc,
        now_ms=now_ms,
        require_micro_scalp=at_jiew.is_micro_scalp,
        require_fresh_grad=at_jiew.is_fresh_grad_ignition,
    )
    jiew_candles_1m = [
        [1000, 0.0000310, 0.0000335, 0.0000285, 0.0000300, 9_500.0],
        [1060, 0.0000300, 0.0000330, 0.0000295, 0.0000325, 8_500.0],
        [1120, 0.0000325, 0.0000348, 0.0000320, 0.0000342, 9_500.0],
    ]
    st_jiew = evaluate_candle_structure(jiew_m3, at_jiew, [], [], cfg, candles_1m=jiew_candles_1m)
    audit_jiew = score_and_finalize(jiew_m3, sec_jiew, at_jiew, exec_ok, cfg, structure=st_jiew)

    assert at_jiew.passed, f"Jiew L2A failed: {[c.detail for c in at_jiew.checks if not c.passed]}"
    assert at_jiew.is_fresh_grad_ignition is True
    assert at_jiew.is_micro_scalp is False
    assert at_jiew.signal_track == "FRESH_GRAD_IGNITION"
    assert sec_jiew.passed, f"Jiew L1 failed: {[c.detail for c in sec_jiew.checks if not c.passed]}"
    assert st_jiew.passed, f"Jiew L2B failed: {[c.detail for c in st_jiew.checks if not c.passed]}"
    assert audit_jiew.verdict == "ENTRY_READY"
    assert audit_jiew.signal_track == "FRESH_GRAD_IGNITION"
    assert audit_jiew.trade_plan is not None
    assert 70_000.0 <= audit_jiew.trade_plan.tp2_mc <= 72_000.0
    msg_jiew = format_entry_alert(audit_jiew)
    assert msg_jiew.startswith("🟠")
    assert "[JALUR 4 · FRESH-GRAD IGNITION" in msg_jiew
    assert "jup.ag" in msg_jiew
    assert "[JALUR 3" not in msg_jiew and "[JALUR 1" not in msg_jiew

    # --- 2. Fresh-Grad bersih di MC $22K menit ke-4 -> TP2 $70,000 ---
    fresh_22k = replace(
        jiew_m3,
        mint="Fresh22kIgnitionToken11111111111111111111111",
        symbol="IGN22K",
        market_cap=22_000.0,
        liquidity_usd=9_500.0,  # 43.2% MC >= 22%
        vol_m5=19_000.0,  # v8.0 >= $18K, Turn5m 0.86x >= 0.45x
        vol_h1=19_000.0,
        vol_h24=19_000.0,
        buys_m5=120,
        sells_m5=80,  # 200 tx >= 60, Buy 60%, ticket $80 >= $28
        buys_h1=120,
        sells_h1=80,
        buys_h24=120,
        sells_h24=80,
        price_change_m5=8.5,
        price_change_h1=12.0,
        pair_created_at_ms=now_ms - 4 * 60_000,
    )
    rc_22k = {**clean_jiew_rc, "totalHolders": 240}
    at_f22 = evaluate_anti_top(fresh_22k, cfg, now_ms=now_ms)
    sec_f22 = evaluate_security(fresh_22k, rc_22k, now_ms=now_ms, require_fresh_grad=True)
    audit_f22 = score_and_finalize(fresh_22k, sec_f22, at_f22, exec_ok, cfg)
    assert at_f22.passed and at_f22.is_fresh_grad_ignition and sec_f22.passed
    assert audit_f22.verdict == "ENTRY_READY"
    assert audit_f22.trade_plan is not None
    assert audit_f22.trade_plan.tp2_mc == 70_000.0

    # --- 3. Dead-cat bounce di Jalur 3 ($26K usia 25m, Vol5m $4K vs Vol1h $60K -> accel 0.80x < 1.15x) -> HARD VETO ---
    dead_cat_micro = _make_pair(
        mint="DeadCatMicroScalpTrap11111111111111111111111",
        dex_id="pumpswap",
        symbol="DEADCAT",
        market_cap=26_000.0,
        liquidity_usd=10_000.0,
        vol_m5=4_000.0,  # avg5m = $5K -> accel = 0.80x < 1.15x (bensin mati!)
        vol_h1=60_000.0,
        vol_h24=60_000.0,
        buys_m5=58,
        sells_m5=42,
        buys_h1=580,
        sells_h1=420,
        buys_h24=580,
        sells_h24=420,
        price_change_m5=4.0,
        price_change_h1=10.0,
        pair_created_at_ms=now_ms - 25 * 60_000,
    )
    at_dc = evaluate_anti_top(dead_cat_micro, cfg, now_ms=now_ms)
    assert at_dc.is_micro_scalp is True
    assert not at_dc.passed
    assert any(c.id == "orderflow_quality" and not c.passed for c in at_dc.checks)

    # --- 4. Layer 1 Ultra-Ketat untuk Jalur 4 Fresh-Grad ---
    rc_lock_82 = {
        **clean_jiew_rc,
        "markets": [
            {
                **clean_jiew_rc["markets"][0],
                "lp": {**clean_jiew_rc["markets"][0]["lp"], "lpLockedPct": 82.0, "lpLockedUSD": 8_600.0},
            }
        ],
    }
    sec_lock = evaluate_security(jiew_m3, rc_lock_82, now_ms=now_ms, require_fresh_grad=True)
    assert not sec_lock.passed
    assert any(c.id == "lp_lock" and not c.passed for c in sec_lock.checks)

    sec_rc8 = evaluate_security(jiew_m3, {**clean_jiew_rc, "score_normalised": 8}, now_ms=now_ms, require_fresh_grad=True)
    assert not sec_rc8.passed
    assert any(c.id == "rugcheck_integrity" and not c.passed for c in sec_rc8.checks)

    rc_dev_15 = {
        **clean_jiew_rc,
        "creator": "DevFreshGrad15Pct111111111111111111111111111",
        "topHolders": [
            {"owner": "DevFreshGrad15Pct111111111111111111111111111", "pct": 1.5},
            *clean_jiew_rc["topHolders"][1:],
        ],
    }
    sec_dev15 = evaluate_security(jiew_m3, rc_dev_15, now_ms=now_ms, require_fresh_grad=True)
    assert not sec_dev15.passed
    assert any(c.id == "dev_supply" and not c.passed for c in sec_dev15.checks)

    sec_h150 = evaluate_security(jiew_m3, {**clean_jiew_rc, "totalHolders": 150}, now_ms=now_ms, require_fresh_grad=True)
    assert not sec_h150.passed
    assert any(c.id == "organic_holders" and not c.passed for c in sec_h150.checks)

    # --- 5. Routing Chat Telegram Jalur 4 (Dedicated -> Micro Fallback -> Main Fallback) ---
    cfg_dedicated = BotConfig(
        telegram_bot_token="tok",
        telegram_chat_id="111",
        telegram_swing_chat_id="222",
        telegram_micro_chat_id="333",
        telegram_fresh_grad_chat_id="444",
    )
    assert TelegramNotifier(cfg_dedicated).target_chat_for_audit(audit_jiew) == "444"

    cfg_fb_micro = BotConfig(
        telegram_bot_token="tok",
        telegram_chat_id="111",
        telegram_micro_chat_id="333",
        telegram_fresh_grad_chat_id="",
    )
    assert TelegramNotifier(cfg_fb_micro).target_chat_for_audit(audit_jiew) == "333"

    cfg_fb_main = BotConfig(
        telegram_bot_token="tok",
        telegram_chat_id="111",
        telegram_micro_chat_id="",
        telegram_fresh_grad_chat_id="",
    )
    assert TelegramNotifier(cfg_fb_main).target_chat_for_audit(audit_jiew) == "111"


def test_v61_beat_and_two_fresh_grad_precision_calibration():
    """
    v6.1 Kalibrasi Presisi Jalur 4 (FRESH_GRAD_IGNITION) berbasis 3 runner riil ($Jiew, $BEAT, $TWO):
    1) $BEAT (3yEaiiDX...pump) menit ke-1.5 ($29.3K, LP $8.2K = 28% MC, Vol5m $54.6K, 5m +24.7%) &
       menit ke-2.0 ($38.0K, LP $10.6K, Vol5m $70K, 5m +61.7%) -> Keduanya ENTRY_READY di Jalur 4!
    2) $TWO (7jHGjfwe...pump) menit ke-5 ($40.4K, 5m +133% bounce pasca-dip migrasi, 1h +53%, Vol5m $52K) &
       menit ke-6 ($39.7K, 5m +97.5%, 1h +50.4%, Vol5m $52.9K) -> Keduanya ENTRY_READY di Jalur 4 (tidak bocor ke Jalur 1)!
    3) Pengaman ketat tetap aktif: usia <1m (0.5m), LP tipis ($6K < $7.2K), spike >+135% (+150%), & merah (-5%) TETAP DITOLAK!
    """
    from dataclasses import replace
    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure
    from bot.telegram_notifier import format_entry_alert

    cfg = BotConfig()
    now_ms = 1_797_052_800_000
    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(GateCheck("jup_rt", "EXECUTION", "RT", True, "PASS", "-1.2%", "<=4.5%", "OK"),),
        round_trip_loss_01_sol_pct=1.2,
        depth_loss_1_sol_pct=4.5,
        buy_impact_01_sol_pct=0.25,
        sell_impact_01_sol_pct=0.75,
    )

    clean_rc = _clean_rugcheck()
    clean_rc["score_normalised"] = 1
    clean_rc["risks"] = []
    clean_rc["totalHolders"] = 260
    clean_rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "12y22NrWKkEM7evms59xr8VFcBoLu1aqspmtv77DQXv2",
            "lp": {
                "baseMint": "3yEaiiDXzAsvSkEpoksMH6UPMhoMym1bwDTfqyd4pump",
                "quoteMint": "So11111111111111111111111111111111111111112",
                "baseUSD": 4_100.0,
                "quoteUSD": 4_100.0,
                "lpLockedPct": 99.99,
                "lpLockedUSD": 8_200.0,
            },
        }
    ]

    # --- 1A. v8.0 Anti-Dump: $BEAT di menit ke-1.5 (<3m) & LP $8.2K (<$8.5K) KINI DITAHAN! Lolos di menit ke-3.5 ($8.8K LP) + 3 bar 1m ---
    beat_m1 = _make_pair(
        mint="3yEaiiDXzAsvSkEpoksMH6UPMhoMym1bwDTfqyd4pump",
        pair_address="12y22NrWKkEM7evms59xr8VFcBoLu1aqspmtv77DQXv2",
        dex_id="pumpswap",
        symbol="BEAT",
        name="Heartbeat",
        market_cap=29_300.0,
        liquidity_usd=8_204.0,  # < $8.5K & age 1.5m < 3.0m -> ditahan v8.0 anti-sniper flush!
        vol_m5=54_600.0,
        vol_h1=54_600.0,
        vol_h24=54_600.0,
        buys_m5=360,
        sells_m5=240,  # 600 tx, 60% buy, $91/tx
        buys_h1=360,
        sells_h1=240,
        buys_h24=360,
        sells_h24=240,
        price_change_m5=24.7,
        price_change_h1=24.7,
        price_change_h6=24.7,
        price_change_h24=24.7,
        has_socials=True,
        social_count=1,
        pair_created_at_ms=now_ms - 90_000,  # 1.5 menit -> terlalu dini (< 3m v8.0)
        feed_sources=("jup_organic_5m", "gecko_trending_5m"),
    )
    assert not evaluate_anti_top(beat_m1, cfg, now_ms=now_ms).is_fresh_grad_ignition

    beat_m3 = replace(
        beat_m1,
        liquidity_usd=9_100.0,
        pair_created_at_ms=now_ms - 210_000,  # 3.5 menit pasca-migrasi (lolos flush sniper!)
    )
    beat_1m_clean = [
        [1000, 0.0000270, 0.0000295, 0.0000255, 0.0000270, 16_000.0],
        [1060, 0.0000270, 0.0000290, 0.0000265, 0.0000285, 18_000.0],
        [1120, 0.0000285, 0.0000302, 0.0000282, 0.0000298, 20_600.0],
    ]
    at_b1 = evaluate_anti_top(beat_m3, cfg, now_ms=now_ms)
    sec_b1 = evaluate_security(beat_m3, clean_rc, now_ms=now_ms, require_fresh_grad=at_b1.is_fresh_grad_ignition)
    st_b1 = evaluate_candle_structure(beat_m3, at_b1, [], [], cfg, candles_1m=beat_1m_clean)
    audit_b1 = score_and_finalize(beat_m3, sec_b1, at_b1, exec_ok, cfg, structure=st_b1)
    assert at_b1.passed and at_b1.is_fresh_grad_ignition and at_b1.signal_track == "FRESH_GRAD_IGNITION"
    assert sec_b1.passed and st_b1.passed
    assert audit_b1.verdict == "ENTRY_READY"
    assert audit_b1.trade_plan is not None and 70_000.0 <= audit_b1.trade_plan.tp2_mc <= 72_000.0
    assert format_entry_alert(audit_b1).startswith("🟠")

    # --- 1B. v8.0 Anti-Chase: $BEAT dengan 5m +61.7% (> +45%) KINI DITOLAK; lolos jika 5m +32% terkendali ---
    beat_m2_spike = replace(beat_m3, market_cap=38_000.0, liquidity_usd=10_640.0, vol_m5=70_000.0, vol_h1=70_000.0, price_change_m5=61.7, price_change_h1=61.7)
    assert not evaluate_anti_top(beat_m2_spike, cfg, now_ms=now_ms).is_fresh_grad_ignition

    beat_m2 = replace(beat_m2_spike, price_change_m5=32.0, price_change_h1=38.0)
    at_b2 = evaluate_anti_top(beat_m2, cfg, now_ms=now_ms)
    sec_b2 = evaluate_security(beat_m2, clean_rc, now_ms=now_ms, require_fresh_grad=at_b2.is_fresh_grad_ignition)
    audit_b2 = score_and_finalize(beat_m2, sec_b2, at_b2, exec_ok, cfg, structure=st_b1)
    assert at_b2.passed and at_b2.is_fresh_grad_ignition and audit_b2.verdict == "ENTRY_READY"

    # --- 2. $TWO di menit ke-5: v8.0 menolak kejar spike +133% 5m, namun menangkap saat reclaim terkendali (+38% 5m)! ---
    two_m5_spike = _make_pair(
        mint="7jHGjfwer6d7eMjvPuHJdxpRxsQk7TDZ7BxVyHEFpump",
        pair_address="HdngvFTYVLFETcmv5ND3G3upH4yNR5r6NLyFUJtYD5mo",
        dex_id="pumpswap",
        symbol="TWO",
        name="TwoStrangers",
        market_cap=40_400.0,
        liquidity_usd=11_300.0,
        vol_m5=52_000.0,
        vol_h1=70_100.0,
        vol_h24=70_100.0,
        buys_m5=350,
        sells_m5=230,  # 60.3% buy, $89.6/tx
        buys_h1=520,
        sells_h1=380,
        buys_h24=520,
        sells_h24=380,
        price_change_m5=133.0,  # spike ekstrem -> v8.0 menolak kejar vertikal!
        price_change_h1=53.0,
        price_change_h6=53.0,
        price_change_h24=53.0,
        has_socials=True,
        social_count=1,
        pair_created_at_ms=now_ms - 5 * 60_000,
        feed_sources=("jup_organic_5m", "gecko_trending_5m"),
    )
    assert not evaluate_anti_top(two_m5_spike, cfg, now_ms=now_ms).is_fresh_grad_ignition

    two_m5 = replace(two_m5_spike, price_change_m5=38.0)
    two_rc = {
        **clean_rc,
        "totalHolders": 320,
        "markets": [
            {
                "marketType": "pump_fun_amm",
                "pubkey": "HdngvFTYVLFETcmv5ND3G3upH4yNR5r6NLyFUJtYD5mo",
                "lp": {
                    "baseMint": "7jHGjfwer6d7eMjvPuHJdxpRxsQk7TDZ7BxVyHEFpump",
                    "quoteMint": "So11111111111111111111111111111111111111112",
                    "baseUSD": 5_650.0,
                    "quoteUSD": 5_650.0,
                    "lpLockedPct": 100.0,
                    "lpLockedUSD": 11_300.0,
                },
            }
        ],
    }
    at_t5 = evaluate_anti_top(two_m5, cfg, now_ms=now_ms)
    sec_t5 = evaluate_security(two_m5, two_rc, now_ms=now_ms, require_fresh_grad=at_t5.is_fresh_grad_ignition)
    audit_t5 = score_and_finalize(two_m5, sec_t5, at_t5, exec_ok, cfg, structure=st_b1)
    assert at_t5.passed, f"TWO m+5 L2A failed: {[c.detail for c in at_t5.checks if not c.passed]}"
    assert at_t5.is_fresh_grad_ignition is True
    assert at_t5.corridor_id == "CORRIDOR_M_MICRO_SCALP"
    assert at_t5.signal_track == "FRESH_GRAD_IGNITION"
    assert audit_t5.verdict == "ENTRY_READY"

    two_m6 = replace(
        two_m5,
        market_cap=39_700.0,
        vol_m5=52_900.0,
        price_change_m5=29.5,
        price_change_h1=50.4,
        pair_created_at_ms=now_ms - 6 * 60_000,
    )
    at_t6 = evaluate_anti_top(two_m6, cfg, now_ms=now_ms)
    sec_t6 = evaluate_security(two_m6, two_rc, now_ms=now_ms, require_fresh_grad=at_t6.is_fresh_grad_ignition)
    audit_t6 = score_and_finalize(two_m6, sec_t6, at_t6, exec_ok, cfg, structure=st_b1)
    assert at_t6.passed and at_t6.is_fresh_grad_ignition and audit_t6.verdict == "ENTRY_READY"

    # --- 3. Pengaman negatif tetap menolak koin tidak layak ---
    sub_1m = replace(beat_m1, pair_created_at_ms=now_ms - 30_000)  # 0.5m < 3.0m
    assert not evaluate_anti_top(sub_1m, cfg, now_ms=now_ms).is_fresh_grad_ignition

    thin_lp = replace(beat_m1, liquidity_usd=6_000.0)  # < $7.2K
    at_thin = evaluate_anti_top(thin_lp, cfg, now_ms=now_ms)
    assert not at_thin.passed and not at_thin.is_fresh_grad_ignition

    extreme_spike = replace(two_m5, price_change_m5=150.0)  # > +135%
    assert not evaluate_anti_top(extreme_spike, cfg, now_ms=now_ms).is_fresh_grad_ignition

    red_knife = replace(beat_m1, price_change_m5=-5.0)
    at_red = evaluate_anti_top(red_knife, cfg, now_ms=now_ms)
    assert not at_red.passed and not at_red.is_fresh_grad_ignition


def test_v62_mega_hype_conviction_penta_track_zero_overlap() -> None:
    """
    Test v6.2 Penta-Track Zero-Overlap — JALUR 5 (MEGA_HYPE_CONVICTION · Jupiter Mobile):
      1) Breakout Mega-Runner ($2.4M MC, usia 18 jam, Vol24h $4.5M, 5,200H, 3 pool, LP $260K)
         -> Lolos ENTRY_READY di MEGA_HYPE_CONVICTION (SL -20% / TP1 +60% / TP2 +150%),
            judul alert terpisah `🟣👑 <b>[JALUR 5 · MEGA-HYPE CONVICTION]`, link Jupiter Mobile,
            dan rencana 20% Moonbag.
      2) Established Cult Expansion ($28M MC, usia 14 hari, Vol24h $18M, 18,500H, LP $1.4M)
         -> Lolos ENTRY_READY di MEGA_HYPE_CONVICTION (sebelumnya ditolak sebagai > $10M).
      3) Veteran Mega-Ignition ($3.5M MC, usia 14 hari, 24h +120% > batas +65% J2)
         -> Masuk MEGA_HYPE_CONVICTION (is_veteran_swing=False) dengan ZERO overlap vs J2.
      4) Pengaman negatif & Routing Chat Terpisah (TELEGRAM_MEGA_HYPE_CHAT_ID):
         - Usia < 2 jam (60m di $2M) ditolak
         - Tanpa sosial/website ditolak
         - Hollow shell (800 holders di $4M) ditolak di Layer 1
         - LP tipis ($60K) ditolak
         - Routing TELEGRAM_MEGA_HYPE_CHAT_ID terverifikasi (dedikasi vs fallback)
    """
    from dataclasses import replace

    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure
    from bot.telegram_notifier import TelegramNotifier, format_entry_alert

    cfg = BotConfig()
    now_ms = 1_796_200_000_000
    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(GateCheck("jup_rt", "EXECUTION", "RT", True, "PASS", "-0.6%", "<=4.5%", "OK"),),
        round_trip_loss_01_sol_pct=0.6,
        depth_loss_1_sol_pct=1.8,
        buy_impact_01_sol_pct=0.2,
        sell_impact_01_sol_pct=0.4,
    )

    mega_rc = _clean_rugcheck()
    mega_rc["score_normalised"] = 2
    mega_rc["risks"] = []
    mega_rc["totalHolders"] = 5_200
    mega_rc["creatorBalance"] = 0
    mega_rc["topHolders"] = [
        {"owner": "MegaHypePool11111111111111111111111111111111", "pct": 10.5},  # LP vault
        {"owner": "MegaHolder1111111111111111111111111111111111", "pct": 3.4},
        {"owner": "MegaHolder2222222222222222222222222222222222", "pct": 2.6},
        {"owner": "MegaHolder3333333333333333333333333333333333", "pct": 2.2},
        {"owner": "MegaHolder4444444444444444444444444444444444", "pct": 1.9},
        {"owner": "MegaHolder5555555555555555555555555555555555", "pct": 1.6},
        {"owner": "MegaHolder6666666666666666666666666666666666", "pct": 1.4},
        {"owner": "MegaHolder7777777777777777777777777777777777", "pct": 1.2},
        {"owner": "MegaHolder8888888888888888888888888888888888", "pct": 1.1},
        {"owner": "MegaHolder9999999999999999999999999999999999", "pct": 1.0},
        {"owner": "MegaHolderAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "pct": 0.9},
    ]
    mega_rc["markets"] = [
        {
            "marketType": "raydium_cpmm",
            "pubkey": "MegaHypePool11111111111111111111111111111111",
            "lp": {
                "baseMint": "MegaHypeMint1111111111111111111111111111pump",
                "quoteMint": SOL_MINT,
                "baseUSD": 130_000.0,
                "quoteUSD": 130_000.0,
                "lpLockedPct": 98.5,
                "lpLockedUSD": 256_100.0,
            },
        }
    ]

    # --- 1. Breakout Mega-Runner ($2.4M MC, usia 18 jam) ---
    cult_runner = _make_pair(
        mint="MegaHypeMint1111111111111111111111111111pump",
        pair_address="MegaHypePool11111111111111111111111111111111",
        dex_id="raydium",
        symbol="CULT",
        name="Solana Cult Dog",
        market_cap=2_400_000.0,
        liquidity_usd=260_000.0,  # 10.8% MC >= 3.5% & >= $120K
        vol_m5=85_000.0,
        vol_h1=620_000.0,
        vol_h6=2_100_000.0,
        vol_h24=4_500_000.0,
        buys_m5=240,
        sells_m5=150,  # 390 tx, 61.5% buy, $218/tx
        buys_h1=1_900,
        sells_h1=1_300,  # 59.4% buy, $194/tx
        buys_h6=6_200,
        sells_h6=5_100,  # 54.9% buy
        buys_h24=14_500,
        sells_h24=11_500,  # 26,000 tx
        price_change_m5=4.8,
        price_change_h1=22.0,
        price_change_h6=68.0,
        price_change_h24=185.0,
        pool_count=3,
        has_socials=True,
        social_count=3,
        has_website=True,
        pair_created_at_ms=now_ms - 18 * 60 * 60_000,  # 18 jam (< 7 hari)
        feed_sources=("jup_organic_1h", "jup_trending_24h", "gecko_trending_1h"),
    )
    at_1 = evaluate_anti_top(cult_runner, cfg, now_ms=now_ms)
    sec_1 = evaluate_security(cult_runner, mega_rc, now_ms=now_ms, require_mega_hype=at_1.is_mega_hype_conviction)
    st_1 = evaluate_candle_structure(cult_runner, at_1, [], [], cfg)
    audit_1 = score_and_finalize(cult_runner, sec_1, at_1, exec_ok, cfg, structure=st_1)

    assert at_1.passed, f"Mega-Hype L2A failed: {[c.detail for c in at_1.checks if not c.passed]}"
    assert at_1.is_mega_hype_conviction is True
    assert at_1.is_veteran_swing is False
    assert at_1.corridor_id == "CORRIDOR_F_MEGA_HYPE"
    assert at_1.signal_track == "MEGA_HYPE_CONVICTION"
    assert sec_1.passed, f"Mega-Hype L1 failed: {[c.detail for c in sec_1.checks if not c.passed]}"
    assert st_1.passed, f"Mega-Hype L2B failed: {[c.detail for c in st_1.checks if not c.passed]}"
    assert audit_1.verdict == "ENTRY_READY"
    assert audit_1.signal_track == "MEGA_HYPE_CONVICTION"
    assert audit_1.trade_plan is not None
    assert audit_1.trade_plan.hard_stop_pct == 20.0
    assert audit_1.trade_plan.tp1_pct == 60.0
    assert audit_1.trade_plan.tp2_pct == 150.0

    alert_msg = format_entry_alert(audit_1)
    assert alert_msg.startswith("🟣👑 <b>[JALUR 5 · MEGA-HYPE CONVICTION]")
    assert "Beli di Jupiter Mobile" in alert_msg
    assert f"https://jup.ag/swap/{SOL_MINT}-{cult_runner.mint}" in alert_msg
    assert "20% Moonbag" in alert_msg
    assert "[JALUR 2" not in alert_msg

    # --- 2. Established Cult Expansion ($28M MC, usia 14 hari, 18,500H, LP $1.4M) ---
    cult_28m = replace(
        cult_runner,
        symbol="MEGAWIF",
        market_cap=28_000_000.0,
        liquidity_usd=1_400_000.0,  # 5.0% MC & >= $500K
        vol_m5=210_000.0,
        vol_h1=1_850_000.0,
        vol_h6=6_400_000.0,
        vol_h24=18_000_000.0,
        buys_m5=520,
        sells_m5=360,
        buys_h1=4_200,
        sells_h1=3_100,
        price_change_m5=3.2,
        price_change_h1=16.5,
        price_change_h6=42.0,
        price_change_h24=95.0,
        pair_created_at_ms=now_ms - 14 * 1440 * 60_000,
    )
    rc_28m = {**mega_rc, "totalHolders": 18_500}
    at_2 = evaluate_anti_top(cult_28m, cfg, now_ms=now_ms)
    sec_2 = evaluate_security(cult_28m, rc_28m, now_ms=now_ms, require_mega_hype=at_2.is_mega_hype_conviction)
    st_2 = evaluate_candle_structure(cult_28m, at_2, [], [], cfg)
    audit_2 = score_and_finalize(cult_28m, sec_2, at_2, exec_ok, cfg, structure=st_2)
    assert at_2.passed and at_2.is_mega_hype_conviction and at_2.signal_track == "MEGA_HYPE_CONVICTION"
    assert sec_2.passed and st_2.passed and audit_2.verdict == "ENTRY_READY"

    # --- 3. Veteran Mega-Ignition ($3.5M MC, usia 14 hari, 24h +120% > J2 +65%) -> ZERO OVERLAP ke J5 ---
    vet_ignition = replace(
        cult_runner,
        symbol="IGNITE",
        market_cap=3_500_000.0,
        liquidity_usd=340_000.0,
        price_change_m5=5.5,
        price_change_h1=28.0,
        price_change_h6=52.0,
        price_change_h24=120.0,
        pair_created_at_ms=now_ms - 14 * 1440 * 60_000,
    )
    at_3 = evaluate_anti_top(vet_ignition, cfg, now_ms=now_ms)
    assert at_3.passed and at_3.is_mega_hype_conviction is True and at_3.is_veteran_swing is False
    assert at_3.signal_track == "MEGA_HYPE_CONVICTION"

    # --- 4. Pengaman Negatif & Routing Chat Terpisah ---
    too_young = replace(cult_runner, pair_created_at_ms=now_ms - 60 * 60_000)  # 60m < 120m
    at_young = evaluate_anti_top(too_young, cfg, now_ms=now_ms)
    assert not at_young.passed and not at_young.is_mega_hype_conviction

    no_socials = replace(cult_runner, has_socials=False, social_count=0, has_website=False)
    at_nosoc = evaluate_anti_top(no_socials, cfg, now_ms=now_ms)
    assert not at_nosoc.passed and not at_nosoc.is_mega_hype_conviction

    thin_lp = replace(cult_runner, liquidity_usd=60_000.0)  # < $120K
    at_thin = evaluate_anti_top(thin_lp, cfg, now_ms=now_ms)
    assert not at_thin.passed and not at_thin.is_mega_hype_conviction

    hollow_rc = {**mega_rc, "totalHolders": 800}  # < 3,500H di $2.4M
    sec_hollow = evaluate_security(cult_runner, hollow_rc, now_ms=now_ms, require_mega_hype=True)
    assert not sec_hollow.passed
    assert any(c.id == "organic_holders" and not c.passed for c in sec_hollow.checks)

    cfg_split = BotConfig(
        telegram_bot_token="tok",
        telegram_chat_id="111",
        telegram_mega_hype_chat_id="555",
    )
    assert TelegramNotifier(cfg_split).target_chat_for_audit(audit_1) == "555"
    cfg_fallback = BotConfig(telegram_bot_token="tok", telegram_chat_id="111", telegram_mega_hype_chat_id="")
    assert TelegramNotifier(cfg_fallback).target_chat_for_audit(audit_1) == "111"


def test_v63_fresh_grad_6factor_anti_dump_shield() -> None:
    """
    Test v6.3 Jalur 4 (FRESH_GRAD_IGNITION) — 6-Factor Anti-Dump Early Graduation Shield:
      - Positif: Lolos seluruh 6 faktor -> ENTRY_READY tetap memakai judul Jalur 4 yang sudah ada
        (`🟠 <b>[JALUR 4 · FRESH-GRAD IGNITION $20K–$42K → TP $70K]`) dan menampilkan blok
        `🛡️ 6-Faktor Anti-Dump Fresh-Grad (TERVERIFIKASI)` dengan ke-6 poin.
      - Negatif (Hard Veto individual untuk setiap faktor 1 sampai 6):
        1) Faktor 1: Kluster Jito split-bundle (3 dompet identik 1.8% = 5.4%) & insiderNetworks 18%
        2) Faktor 2: Dev Serial Farmer (12 mints, 1 migrasi) & isSus=True
        3) Faktor 3: OrganicScore rendah (25), NetBuyers <= 0 (-4), & wash-bot (OrgBuy 5 / 80 traders)
        4) Faktor 4: Candle 1m upper rejection wick (58% > 42%) & dump merah jebol lantai (-8% body)
        5) Faktor 5: Kluster burner/fresh-wallet RPC (6/8 < 0.15 SOL = 75%) & cookie-cutter SOL identik
        6) Faktor 6: Koin kosongan (0 sosial, 0 website, 0 metadata Jupiter)
    """
    from dataclasses import replace

    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure
    from bot.telegram_notifier import format_entry_alert

    cfg = BotConfig()
    now_ms = 1_797_100_000_000
    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(GateCheck("jup_rt", "EXECUTION", "RT", True, "PASS", "-1.3%", "<=4.5%", "OK"),),
        round_trip_loss_01_sol_pct=1.3,
        depth_loss_1_sol_pct=4.2,
        buy_impact_01_sol_pct=0.25,
        sell_impact_01_sol_pct=0.80,
    )

    clean_pair = _make_pair(
        mint="Fresh6FactorCleanMint1111111111111111111pump",
        pair_address="Fresh6FactorPool1111111111111111111111111111",
        dex_id="pumpswap",
        symbol="SHIELD",
        name="Shielded Runner",
        market_cap=31_500.0,
        liquidity_usd=9_800.0,
        vol_m5=38_000.0,
        vol_h1=42_000.0,
        vol_h24=42_000.0,
        buys_m5=240,
        sells_m5=155,
        buys_h1=260,
        sells_h1=170,
        buys_h24=260,
        sells_h24=170,
        price_change_m5=18.5,
        price_change_h1=24.0,
        price_change_h6=24.0,
        price_change_h24=24.0,
        has_socials=True,
        social_count=2,
        has_website=True,
        pair_created_at_ms=now_ms - 4 * 60_000,
        feed_sources=("jup_organic_5m", "gecko_trending_5m"),
    )

    clean_rc = _clean_rugcheck()
    clean_rc["score_normalised"] = 1
    clean_rc["risks"] = []
    clean_rc["totalHolders"] = 310
    clean_rc["insiderNetworks"] = []
    clean_rc["graphInsidersDetected"] = 0
    clean_rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "Fresh6FactorPool1111111111111111111111111111",
            "lp": {
                "baseMint": "Fresh6FactorCleanMint1111111111111111111pump",
                "quoteMint": SOL_MINT,
                "baseUSD": 4_900.0,
                "quoteUSD": 4_900.0,
                "lpLockedPct": 100.0,
                "lpLockedUSD": 9_800.0,
            },
        }
    ]

    clean_jup = {
        "id": clean_pair.mint,
        "organicScore": 76.5,
        "twitter": "https://x.com/shieldrunner",
        "telegram": "https://t.me/shieldrunner",
        "audit": {
            "isSus": False,
            "devMints": 2,
            "devMigrations": 2,
            "botHoldersPercentage": 4.5,
        },
        "stats5m": {
            "numTraders": 95,
            "numOrganicBuyers": 48,
            "numNetBuyers": 24,
            "buyVolume": 22_000.0,
            "buyOrganicVolume": 15_500.0,
        },
    }
    healthy_sol_balances = [3.2, 1.8, 0.95, 4.5, 0.65, 2.1, 0.42, 0.12]

    # 1m candles: Post-migration dip to 0.000024 -> Higher Low 0.000027 -> Clean reclaim 0.0000315
    candles_1m_reclaim = [
        [1000, 0.000028, 0.000030, 0.000024, 0.0000255, 6_000.0],
        [1060, 0.0000255, 0.0000285, 0.0000250, 0.0000278, 8_500.0],
        [1120, 0.0000278, 0.0000305, 0.0000272, 0.0000298, 10_200.0],
        [1180, 0.0000298, 0.0000322, 0.0000292, 0.0000315, 13_300.0],
    ]

    # --- POSITIF: Lolos semua 6 faktor + tetap masuk di judul Jalur 4 yang sudah ada ---
    at_ok = evaluate_anti_top(clean_pair, cfg, now_ms=now_ms)
    sec_ok = evaluate_security(
        clean_pair,
        clean_rc,
        now_ms=now_ms,
        require_fresh_grad=True,
        jup_token=clean_jup,
        holder_sol_balances=healthy_sol_balances,
    )
    st_ok = evaluate_candle_structure(clean_pair, at_ok, [], [], cfg, candles_1m=candles_1m_reclaim)
    audit_ok = score_and_finalize(clean_pair, sec_ok, at_ok, exec_ok, cfg, structure=st_ok)

    assert at_ok.passed and at_ok.is_fresh_grad_ignition and at_ok.signal_track == "FRESH_GRAD_IGNITION"
    assert sec_ok.passed and sec_ok.fresh_grad_6factor_passed is True
    assert st_ok.passed and any(c.id == "fresh_grad_1m_reclaim" and c.passed for c in st_ok.checks)
    assert audit_ok.verdict == "ENTRY_READY"
    alert_html = format_entry_alert(audit_ok)
    assert alert_html.startswith("🟠 <b>[JALUR 4 · FRESH-GRAD IGNITION $20K–$42K → TP $70K]")
    assert "6-Faktor Anti-Dump Fresh-Grad (TERVERIFIKASI)" in alert_html
    assert "1. Anti-Bundle/Insider:" in alert_html
    assert "2. Rekam Jejak Dev:" in alert_html
    assert "3. Pembeli Unik Bersih:" in alert_html
    assert "4. Pola 1m Reclaim:" in alert_html
    assert "5. Kualitas Dompet &amp; LP:" in alert_html
    assert "6. Sosial &amp; Eksekusi:" in alert_html

    # --- NEGATIF FAKTOR 1A: Jito split-bundle (3 dompet kembar 1.8% = 5.4%) ---
    rc_twin_jito = {
        **clean_rc,
        "topHolders": [
            {"owner": "TwinJitoWallet111111111111111111111111111111", "pct": 1.81},
            {"owner": "TwinJitoWallet222222222222222222222222222222", "pct": 1.80},
            {"owner": "TwinJitoWallet333333333333333333333333333333", "pct": 1.80},
            *clean_rc["topHolders"][3:],
        ],
    }
    sec_f1a = evaluate_security(clean_pair, rc_twin_jito, now_ms=now_ms, require_fresh_grad=True, jup_token=clean_jup, holder_sol_balances=healthy_sol_balances)
    assert not sec_f1a.passed and any(c.id == "fresh_grad_bundle_guard" and not c.passed for c in sec_f1a.checks)

    # --- NEGATIF FAKTOR 1B: RugCheck insiderNetworks 18% (> 15%) ---
    rc_insider_net = {**clean_rc, "insiderNetworks": [{"totalPct": 18.0}]}
    sec_f1b = evaluate_security(clean_pair, rc_insider_net, now_ms=now_ms, require_fresh_grad=True, jup_token=clean_jup, holder_sol_balances=healthy_sol_balances)
    assert not sec_f1b.passed and any(c.id == "fresh_grad_bundle_guard" and not c.passed for c in sec_f1b.checks)

    # --- NEGATIF FAKTOR 2A: Dev Serial Farmer (12 mints, 1 migrasi) ---
    jup_farmer = {**clean_jup, "audit": {**clean_jup["audit"], "devMints": 12, "devMigrations": 1}}
    sec_f2a = evaluate_security(clean_pair, clean_rc, now_ms=now_ms, require_fresh_grad=True, jup_token=jup_farmer, holder_sol_balances=healthy_sol_balances)
    assert not sec_f2a.passed and any(c.id == "fresh_grad_dev_reputation" and not c.passed for c in sec_f2a.checks)

    # --- NEGATIF FAKTOR 2B: Jupiter isSus=True ---
    jup_sus = {**clean_jup, "audit": {**clean_jup["audit"], "isSus": True}}
    sec_f2b = evaluate_security(clean_pair, clean_rc, now_ms=now_ms, require_fresh_grad=True, jup_token=jup_sus, holder_sol_balances=healthy_sol_balances)
    assert not sec_f2b.passed and any(c.id == "fresh_grad_dev_reputation" and not c.passed for c in sec_f2b.checks)

    # --- NEGATIF FAKTOR 3A: OrganicScore rendah (25 < 40) ---
    jup_low_org = {**clean_jup, "organicScore": 25.0}
    sec_f3a = evaluate_security(clean_pair, clean_rc, now_ms=now_ms, require_fresh_grad=True, jup_token=jup_low_org, holder_sol_balances=healthy_sol_balances)
    assert not sec_f3a.passed and any(c.id == "fresh_grad_organic_buyers" and not c.passed for c in sec_f3a.checks)

    # --- NEGATIF FAKTOR 3B: Net Buyers negatif (-4) ---
    jup_neg_net = {**clean_jup, "stats5m": {**clean_jup["stats5m"], "numNetBuyers": -4}}
    sec_f3b = evaluate_security(clean_pair, clean_rc, now_ms=now_ms, require_fresh_grad=True, jup_token=jup_neg_net, holder_sol_balances=healthy_sol_balances)
    assert not sec_f3b.passed and any(c.id == "fresh_grad_organic_buyers" and not c.passed for c in sec_f3b.checks)

    # --- NEGATIF FAKTOR 3C: Wash-bot (hanya 5 pembeli organik dari 80 traders) ---
    jup_wash = {**clean_jup, "stats5m": {**clean_jup["stats5m"], "numTraders": 80, "numOrganicBuyers": 5}}
    sec_f3c = evaluate_security(clean_pair, clean_rc, now_ms=now_ms, require_fresh_grad=True, jup_token=jup_wash, holder_sol_balances=healthy_sol_balances)
    assert not sec_f3c.passed and any(c.id == "fresh_grad_organic_buyers" and not c.passed for c in sec_f3c.checks)

    # --- NEGATIF FAKTOR 4A: 1m Upper Rejection Wick (58% > 42%) ---
    candles_1m_wick = [
        [1000, 0.000025, 0.000029, 0.000024, 0.000028, 7_000.0],
        [1060, 0.000028, 0.000040, 0.000028, 0.000033, 14_000.0],  # upper wick = (40-33)/(40-28) = 58.3%
    ]
    st_f4a = evaluate_candle_structure(clean_pair, at_ok, [], [], cfg, candles_1m=candles_1m_wick)
    assert not st_f4a.passed and any(c.id == "fresh_grad_1m_reclaim" and not c.passed for c in st_f4a.checks)

    # --- NEGATIF FAKTOR 4B: 1m Dump Merah Jebol Lantai (-8% body) ---
    candles_1m_dump = [
        [1000, 0.000032, 0.000034, 0.000031, 0.000033, 6_000.0],
        [1060, 0.000033, 0.0000335, 0.0000295, 0.0000303, 12_000.0],  # -8.2% body & close dekat low
    ]
    st_f4b = evaluate_candle_structure(clean_pair, at_ok, [], [], cfg, candles_1m=candles_1m_dump)
    assert not st_f4b.passed and any(c.id == "fresh_grad_1m_reclaim" and not c.passed for c in st_f4b.checks)

    # --- NEGATIF FAKTOR 5A: Fresh-Wallet Burner Cluster (6/8 < 0.15 SOL = 75% >= 60%) ---
    burner_balances = [0.04, 0.06, 0.08, 0.03, 0.11, 0.09, 1.2, 0.8]
    sec_f5a = evaluate_security(clean_pair, clean_rc, now_ms=now_ms, require_fresh_grad=True, jup_token=clean_jup, holder_sol_balances=burner_balances)
    assert not sec_f5a.passed and any(c.id == "fresh_grad_wallet_quality" and not c.passed for c in sec_f5a.checks)

    # --- NEGATIF FAKTOR 5B: Cookie-Cutter Funding SOL Identik (4 dompet @ 0.08 SOL, 50% dust) ---
    cookie_balances = [0.08, 0.081, 0.079, 0.082, 1.5, 2.2, 0.9, 1.1]
    sec_f5b = evaluate_security(clean_pair, clean_rc, now_ms=now_ms, require_fresh_grad=True, jup_token=clean_jup, holder_sol_balances=cookie_balances)
    assert not sec_f5b.passed and any(c.id == "fresh_grad_wallet_quality" and not c.passed for c in sec_f5b.checks)

    # --- NEGATIF FAKTOR 6: Koin Kosongan (0 Sosial, 0 Website, 0 Metadata Jupiter) ---
    blank_pair = replace(clean_pair, has_socials=False, social_count=0, has_website=False)
    jup_blank = {**clean_jup, "twitter": "", "telegram": "", "website": "", "discord": ""}
    sec_f6 = evaluate_security(blank_pair, clean_rc, now_ms=now_ms, require_fresh_grad=True, jup_token=jup_blank, holder_sol_balances=healthy_sol_balances)
    assert not sec_f6.passed and any(c.id == "fresh_grad_social_dna" and not c.passed for c in sec_f6.checks)


def test_v63_dynamic_api_urls_ssrf_guard_and_failover() -> None:
    """
    Test v6.3 Dynamic API URL Overrides + SSRF Guard + Automatic Multi-Host Failover + Health Probe:
      1) sanitize_api_base_url & parse_api_base_urls menerima HTTPS publik & menolak HTTP/localhost/IP privat/metadata.
      2) BotConfig mendukung override multi-URL (koma) dan otomatis menambahkan fallback default.
      3) Multi-host failover di _fetch_jup_quote, fetch_top_holder_sol_balances, & check_api_endpoints_health
         berpindah otomatis ke host cadangan saat host utama error 503/DNS, dan melaporkan env_override jika semua gagal.
    """
    import asyncio
    from bot.config import parse_api_base_urls, sanitize_api_base_url
    from bot.execution import _fetch_jup_quote
    from bot.feeds import check_api_endpoints_health
    from bot.security import fetch_top_holder_sol_balances

    # 1. Validasi SSRF Guard
    assert sanitize_api_base_url("https://new-api.jup.ag/") == "https://new-api.jup.ag"
    assert sanitize_api_base_url("http://api.jup.ag") is None
    assert sanitize_api_base_url("https://localhost:8080") is None
    assert sanitize_api_base_url("https://127.0.0.1") is None
    assert sanitize_api_base_url("https://169.254.169.254/latest") is None
    assert sanitize_api_base_url("https://10.0.0.1") is None
    assert sanitize_api_base_url("https://user:pass@api.jup.ag") is None

    # 2. Multi-URL override + built-in fallback
    urls = parse_api_base_urls(
        "https://custom-jup.example.com/, http://insecure.bad, https://127.0.0.1",
        ("https://lite-api.jup.ag", "https://api.jup.ag"),
    )
    assert urls == (
        "https://custom-jup.example.com",
        "https://lite-api.jup.ag",
        "https://api.jup.ag",
    )

    cfg = BotConfig(
        jupiter_api_base_url="https://dead-jup.example.com,https://backup-jup.example.com",
        solana_rpc_url="https://dead-rpc.example.com,https://backup-rpc.example.com",
        rugcheck_api_base_url="https://dead-rc.example.com",
    )
    assert cfg.jupiter_base_urls()[0] == "https://dead-jup.example.com"
    assert "https://backup-jup.example.com" in cfg.jupiter_base_urls()
    assert "https://lite-api.jup.ag" in cfg.jupiter_base_urls()
    assert "https://solana-rpc.publicnode.com" in cfg.solana_rpc_urls()

    # 3. Simulasi Failover Multi-Host & Health Probe (tanpa jaringan eksternal)
    class _FakeResp:
        def __init__(self, status_code: int, body: object):
            self.status_code = status_code
            self._body = body

        def json(self) -> object:
            return self._body

    class _FailoverClient:
        def __init__(self) -> None:
            self.called_urls: list[str] = []

        async def get(self, url: str, params: object = None, headers: object = None, timeout: float = 4.0) -> _FakeResp:
            self.called_urls.append(url)
            if "dead-jup.example.com" in url:
                return _FakeResp(503, {})
            if "backup-jup.example.com" in url:
                return _FakeResp(200, {"outAmount": "123456789"})
            if "dead-rc.example.com" in url or "api.rugcheck.xyz" in url:
                return _FakeResp(404, {})
            return _FakeResp(200, {"ok": True})

        async def post(self, url: str, json: object = None, timeout: float = 4.0) -> _FakeResp:
            self.called_urls.append(url)
            if "dead-rpc.example.com" in url:
                raise RuntimeError("DNS changed")
            if "backup-rpc.example.com" in url:
                return _FakeResp(
                    200,
                    {
                        "result": {
                            "value": [
                                {"lamports": 1_500_000_000},
                                {"lamports": 2_000_000_000},
                                {"lamports": 800_000_000},
                                {"lamports": 500_000_000},
                            ]
                        }
                    },
                )
            return _FakeResp(200, {"result": "ok"})

    fake_client = _FailoverClient()

    async def _run_async_checks() -> None:
        quote = await _fetch_jup_quote(
            fake_client,  # type: ignore[arg-type]
            SOL_MINT,
            "Fresh6FactorCleanMint1111111111111111111pump",
            100_000_000,
            base_urls=cfg.jupiter_base_urls(),
        )
        assert quote is not None and quote["outAmount"] == "123456789"

        owners = [
            "Wa22etA2222222222222222222222222222222222222",
            "Wa22etB2222222222222222222222222222222222222",
            "Wa22etC2222222222222222222222222222222222222",
            "Wa22etD2222222222222222222222222222222222222",
        ]
        bals = await fetch_top_holder_sol_balances(
            fake_client,  # type: ignore[arg-type]
            owners,
            rpc_urls=cfg.solana_rpc_urls(),
        )
        assert bals == [1.5, 2.0, 0.8, 0.5]

        health = await check_api_endpoints_health(fake_client, cfg)  # type: ignore[arg-type]
        assert health["jupiter"]["ok"] is True
        assert health["jupiter"]["active_url"] == "https://backup-jup.example.com"
        assert health["solana_rpc"]["ok"] is True
        assert health["solana_rpc"]["active_url"] == "https://backup-rpc.example.com"
        assert health["rugcheck"]["ok"] is False
        assert health["rugcheck"]["status"] == "HTTP_404"
        assert health["rugcheck"]["env_override"] == "RUGCHECK_API_BASE_URL"

    asyncio.run(_run_async_checks())


def test_v64_weth_quote_etch_discovery_and_early_long_breath_climber() -> None:
    """
    v6.4 — WETH Hard-Quote, Non-SOL Etchy/WBTC Discovery, Refined Faktor 1 & Early Long-Breath ("Nafas Panjang Awal"):
      1) $EPEP (Raydium CPMM WETH) di fase awal $48K (sebelum puncak $163K) dengan LP tebal 29.6% MC, 0 boost,
         sosmed terverifikasi, Vol5m $3.5K & accel 1.6x -> LOLOS hard_quote_mint=WETH, L2A Early Long-Breath, ENTRY_READY!
      2) $BCAT (PumpSwap WBTC ...ETCH) di fase bangun awal $32K (sebelum puncak $487K) dengan Vol5m $2.9K,
         Vol1h $17K, accel 2.05x, LP $15K (46.9% MC) -> LOLOS Micro-Scalp Early Long-Breath & ENTRY_READY!
      3) Faktor 1 Refined: jaringan transfer organik kecil < 6% (3 jaringan = 3.8% seperti $BCAT) tidak kena false-veto,
         namun jaringan insider berat >= 6% (2 jaringan = 9.0%) tetap WAJIB HARD VETO!
      4) Pengaman negatif tetap utuh: $BCAT telat di puncak ($250K, 24h +2567%), koin sekarat (accel 0.7x),
         Paid Boost, dan fake quote mint tetap WAJIB DITOLAK!
    """
    from dataclasses import replace
    from bot.config import ORGANIC_FEED_SOURCES, VERIFIED_HARD_QUOTE_MINTS
    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize

    WETH_MINT = "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs"
    WBTC_MINT = "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh"
    assert VERIFIED_HARD_QUOTE_MINTS.get(WETH_MINT) == "WETH"
    assert "dex_etch" in ORGANIC_FEED_SOURCES

    cfg = BotConfig()
    now_ms = 1_798_500_000_000
    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(GateCheck("jup_rt", "EXECUTION", "RT", True, "PASS", "-2.4%", "<=4.5%", "OK"),),
        round_trip_loss_01_sol_pct=2.4,
        depth_loss_1_sol_pct=7.2,
        buy_impact_01_sol_pct=0.9,
        sell_impact_01_sol_pct=1.5,
    )

    # 1. $EPEP (WETH quote, fase awal $48K sebelum reli ke $163K)
    epep_early = _make_pair(
        mint="6dULNa8LGuqRSbK4A3Vjn97ei47hTrM67nKb5UrMhkHS",
        pair_address="9udk56GdsXf97Yfvmc5S1mEyoF98ckD6CP31FitGqj5k",
        dex_id="raydium",
        symbol="EPEP",
        name="EPEP",
        quote_mint=WETH_MINT,
        quote_symbol="WETH",
        market_cap=48_000.0,
        liquidity_usd=14_200.0,   # 29.6% MC >= 22%
        vol_m5=3_500.0,           # accel = 3500 / (26000/12) = 1.62x >= 1.25x
        vol_h1=26_000.0,          # Turn1h = 0.54x >= 0.35x
        vol_h6=42_000.0,
        vol_h24=42_000.0,
        buys_m5=46,
        sells_m5=32,              # 78 tx -> $44.9/tx, 59.0% buy
        buys_h1=360,
        sells_h1=260,             # 620 tx -> $41.9/tx, 58.1% buy
        buys_h6=520,
        sells_h6=410,
        buys_h24=520,
        sells_h24=410,
        price_change_m5=6.5,
        price_change_h1=28.0,
        price_change_h6=55.0,
        price_change_h24=95.0,
        pool_count=1,
        is_boosted=False,
        has_socials=True,
        social_count=2,
        has_website=True,
        pair_created_at_ms=now_ms - 95 * 60_000,
        feed_sources=("dex_raydium", "jup_organic_1h"),
    )
    epep_rc = _clean_rugcheck()
    epep_rc["score_normalised"] = 1
    epep_rc["risks"] = []
    epep_rc["totalHolders"] = 380
    epep_rc["markets"] = [
        {
            "marketType": "raydium_cpmm",
            "pubkey": "9udk56GdsXf97Yfvmc5S1mEyoF98ckD6CP31FitGqj5k",
            "lp": {
                "baseMint": "6dULNa8LGuqRSbK4A3Vjn97ei47hTrM67nKb5UrMhkHS",
                "quoteMint": WETH_MINT,
                "baseUSD": 7_100.0,
                "quoteUSD": 7_100.0,
                "lpLockedPct": 100.0,
                "lpLockedUSD": 14_200.0,
            },
        }
    ]
    at_epep = evaluate_anti_top(epep_early, cfg, now_ms=now_ms)
    sec_epep = evaluate_security(epep_early, epep_rc, now_ms=now_ms)
    audit_epep = score_and_finalize(epep_early, sec_epep, at_epep, exec_ok, cfg)
    assert at_epep.passed, f"EPEP early L2A failed: {[c.detail for c in at_epep.checks if not c.passed]}"
    assert sec_epep.passed, f"EPEP early L1 failed: {[c.detail for c in sec_epep.checks if not c.passed]}"
    assert sec_epep.hard_quote_symbol == "WETH"
    assert audit_epep.verdict == "ENTRY_READY"

    # 2. $BCAT (WBTC quote ...ETCH, bangun awal di $32K sebelum reli ke $487K)
    bcat_early = _make_pair(
        mint="BfYb7sdw9kLajKh4iRdtD4LT2bGgjN5k2MV7mPJ1ETCH",
        pair_address="D7CrHftnEq3JtXpjYy3LecWYaDp514vEEH7NUUnpxay9",
        dex_id="pumpswap",
        symbol="BCAT",
        name="Bitcoin Cat",
        quote_mint=WBTC_MINT,
        quote_symbol="WBTC",
        market_cap=32_000.0,
        liquidity_usd=15_000.0,   # 46.9% MC >= 22%
        vol_m5=2_900.0,           # accel = 2900 / (17000/12) = 2.05x >= 1.25x
        vol_h1=17_000.0,          # Turn1h = 0.53x >= 0.40x
        vol_h6=24_000.0,
        vol_h24=28_000.0,
        buys_m5=36,
        sells_m5=24,              # 60 tx -> $48.3/tx, 60.0% buy
        buys_h1=210,
        sells_h1=150,             # 360 tx -> $47.2/tx, 58.3% buy
        buys_h6=320,
        sells_h6=260,
        buys_h24=380,
        sells_h24=310,
        price_change_m5=5.2,
        price_change_h1=32.0,
        price_change_h6=85.0,
        price_change_h24=180.0,
        pool_count=1,
        is_boosted=False,
        has_socials=True,
        social_count=2,
        has_website=True,
        pair_created_at_ms=now_ms - 48 * 60 * 60_000,
        feed_sources=("dex_etch", "jup_organic_1h"),
    )
    bcat_rc = _clean_rugcheck()
    bcat_rc["score_normalised"] = 1
    bcat_rc["risks"] = []
    bcat_rc["totalHolders"] = 290
    bcat_rc["graphInsidersDetected"] = 20
    bcat_rc["insiderNetworks"] = [
        {"id": "net1", "totalPct": 1.6},
        {"id": "net2", "totalPct": 1.2},
        {"id": "net3", "totalPct": 1.0},  # total 3.8% < 6.0% (benign transfer graph)
    ]
    bcat_rc["markets"] = [
        {
            "marketType": "pump_fun_amm",
            "pubkey": "D7CrHftnEq3JtXpjYy3LecWYaDp514vEEH7NUUnpxay9",
            "lp": {
                "baseMint": "BfYb7sdw9kLajKh4iRdtD4LT2bGgjN5k2MV7mPJ1ETCH",
                "quoteMint": WBTC_MINT,
                "baseUSD": 7_500.0,
                "quoteUSD": 7_500.0,
                "lpLockedPct": 100.0,
                "lpLockedUSD": 15_000.0,
            },
        }
    ]
    at_bcat = evaluate_anti_top(bcat_early, cfg, now_ms=now_ms)
    sec_bcat = evaluate_security(bcat_early, bcat_rc, now_ms=now_ms, require_micro_scalp=at_bcat.is_micro_scalp)
    audit_bcat = score_and_finalize(bcat_early, sec_bcat, at_bcat, exec_ok, cfg)
    assert at_bcat.passed, f"BCAT early L2A failed: {[c.detail for c in at_bcat.checks if not c.passed]}"
    assert at_bcat.is_micro_scalp is True
    assert sec_bcat.passed, f"BCAT early L1 failed: {[c.detail for c in sec_bcat.checks if not c.passed]}"
    assert audit_bcat.verdict == "ENTRY_READY"

    # 3. Faktor 1 Refined: 3 jaringan kecil (3.8%) TIDAK false-veto, tapi 2 jaringan berat (9.0%) WAJIB VETO!
    sec_fg_benign = evaluate_security(bcat_early, bcat_rc, now_ms=now_ms, require_fresh_grad=True)
    assert any(c.id == "fresh_grad_bundle_guard" and c.passed for c in sec_fg_benign.checks)

    heavy_insider_rc = {
        **bcat_rc,
        "insiderNetworks": [
            {"id": "net1", "totalPct": 5.0},
            {"id": "net2", "totalPct": 4.0},  # total 9.0% >= 6.0% -> VETO!
        ],
    }
    sec_fg_heavy = evaluate_security(bcat_early, heavy_insider_rc, now_ms=now_ms, require_fresh_grad=True)
    assert not sec_fg_heavy.passed
    assert any(c.id == "fresh_grad_bundle_guard" and not c.passed for c in sec_fg_heavy.checks)

    # 4. Pengaman Negatif: late parabolic top, dying low-accel, Paid Boost, dan fake quote WAJIB DITOLAK!
    bcat_late_top = replace(
        bcat_early,
        market_cap=250_000.0,
        liquidity_usd=45_000.0,
        price_change_h6=650.0,
        price_change_h24=2567.0,
    )
    at_late = evaluate_anti_top(bcat_late_top, cfg, now_ms=now_ms)
    assert not at_late.passed
    assert any(c.id == "pre_ath_extension" and not c.passed for c in at_late.checks)

    dying_low_accel = replace(bcat_early, vol_m5=2_600.0, vol_h1=45_000.0)  # accel = 0.69x < 1.15x
    at_dying = evaluate_anti_top(dying_low_accel, cfg, now_ms=now_ms)
    assert not at_dying.passed
    assert any(c.id == "orderflow_quality" and not c.passed for c in at_dying.checks)

    boosted_early = replace(bcat_early, is_boosted=True)
    at_boosted = evaluate_anti_top(boosted_early, cfg, now_ms=now_ms)
    assert not at_boosted.passed
    assert any(c.id == "paid_boost_guard" and not c.passed for c in at_boosted.checks)

    fake_quote = replace(epep_early, quote_mint="FakeQuoteMint1111111111111111111111111111111", quote_symbol="WETH")
    sec_fake = evaluate_security(fake_quote, epep_rc, now_ms=now_ms)
    assert not sec_fake.passed
    assert any(c.id == "hard_quote_mint" and not c.passed for c in sec_fake.checks)


def test_v70_real_money_guard_incubator_and_hamx_solcat_dauntless_replays() -> None:
    """
    Replay v7.0:
      1) $HAMX (Qs37PWx...pump): High-Velocity Base Consolidation di $115K (usia 15m, Vol5m $176K,
         5m -3.1%, 1h +386%, launch wick absorption di atas VWAP, Net Dollar Inflow +$42K, Org 75) -> ENTRY_READY!
      2) $SOLCAT (5dAtf9...8kZ): Post-Dip Reclaim di $43.2K (usia 75m, 5m +28%, 1h +164%, Net Inflow +$1.8K) -> ENTRY_READY!
      3) $DAUNTLESS (EjHFef...UKYa): Post-Dip Reclaim tidur 3j di $55K (usia 245m, 5m +38%, 1h +285%) -> ENTRY_READY!
      4) Anti-Bad-Coin Real Money Guard: Fake-Click Whale Dump, Wash-Bot, NetBuy<=0, & Holder Kabur -> HARD VETO!
      5) Graduation Incubator SQLite CRUD (add / list / remove).
    """
    from dataclasses import replace
    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure
    from bot.telegram_notifier import format_entry_alert

    cfg = BotConfig()
    now_ms = 1_776_200_000_000
    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(
            GateCheck("jup_01", "EXECUTION", "0.1 SOL", True, "PASS", "1.4%", "<= 4.5%", "ok"),
            GateCheck("jup_1", "EXECUTION", "1.0 SOL", True, "PASS", "3.8%", "<= 13.5%", "ok"),
        ),
        round_trip_loss_01_sol_pct=1.4,
        depth_loss_1_sol_pct=3.8,
        buy_impact_01_sol_pct=0.5,
        sell_impact_01_sol_pct=0.9,
    )

    # 1. Replay $HAMX di base konsolidasi $115K sebelum meledak ke $1.23M
    hamx_pair = _make_pair(
        mint="Qs37PWxDELar6hguZk5yo7Tp1rmaPUrxbZ9b2U6pump",
        pair_address="HamxPool11111111111111111111111111111111111",
        dex_id="pumpswap",
        symbol="HAMX",
        name="HAMX",
        quote_mint=SOL_MINT,
        quote_symbol="SOL",
        price_usd=0.000115,
        market_cap=115_000.0,
        liquidity_usd=29_000.0,     # 25.2% MC >= 14%
        vol_m5=176_000.0,           # Vol5m raksasa >= $60K
        vol_h1=620_000.0,           # Turn1h = 5.39x >= 1.80x
        vol_h6=620_000.0,
        vol_h24=620_000.0,
        buys_m5=1_420,
        sells_m5=1_080,             # 2500 tx -> $70.4/tx >= $35, 56.8% buy
        buys_h1=4_900,
        sells_h1=3_600,             # 8500 tx -> 57.6% buy
        buys_h6=4_900,
        sells_h6=3_600,
        buys_h24=4_900,
        sells_h24=3_600,
        price_change_m5=-3.1,       # konsolidasi rapi di base (-4.5%..+22%)
        price_change_h1=386.0,
        price_change_h6=386.0,
        price_change_h24=386.0,
        pool_count=1,
        is_boosted=False,
        has_socials=True,
        social_count=2,
        has_website=True,
        pair_created_at_ms=now_ms - 15 * 60_000,
        feed_sources=("jup_recent_grad", "jup_organic_5m", "incubator_rescan"),
    )
    hamx_rc = _clean_rugcheck()
    hamx_rc["totalHolders"] = 580
    hamx_jup = {
        "organicScore": 75.0,
        "stats5m": {
            "buyVolume": 109_000.0,
            "sellVolume": 67_000.0,         # Net +$42K, BuyVol 61.9%
            "buyOrganicVolume": 82_000.0,   # 75.2% organik
            "numTraders": 410,
            "numOrganicBuyers": 240,
            "numNetBuyers": 68,
            "holderChange": 4.2,
        },
        "stats1h": {
            "buyVolume": 370_000.0,
            "sellVolume": 250_000.0,        # BuyVol1h 59.7%
            "holderChange": 12.0,
        },
    }
    at_hamx = evaluate_anti_top(hamx_pair, cfg, now_ms=now_ms)
    assert at_hamx.passed, f"HAMX L2A failed: {[c.detail for c in at_hamx.checks if not c.passed]}"
    assert at_hamx.is_high_vel_base is True
    sec_hamx = evaluate_security(hamx_pair, hamx_rc, now_ms=now_ms, jup_token=hamx_jup)
    assert sec_hamx.passed, f"HAMX L1 failed: {[c.detail for c in sec_hamx.checks if not c.passed]}"
    assert sec_hamx.net_dollar_inflow_5m_usd == 42_000.0
    assert sec_hamx.buy_vol_share_5m_pct is not None and sec_hamx.buy_vol_share_5m_pct > 60.0
    assert sec_hamx.holder_change_1h_pct == 12.0

    # OHLCV 5m $HAMX: candle awal punya launch shakeout wick ke 0.000187, lalu base padat di 0.000112–0.000118 di atas VWAP
    hamx_candles = [
        [1_776_199_100, 0.000040, 0.000095, 0.000038, 0.000088, 120_000.0],
        [1_776_199_400, 0.000088, 0.000187, 0.000085, 0.000112, 240_000.0],  # launch wick shakeout
        [1_776_199_700, 0.000112, 0.000124, 0.000105, 0.000118, 195_000.0],  # higher low di atas VWAP
        [1_776_200_000, 0.000118, 0.000121, 0.000110, 0.000115, 176_000.0],  # konsolidasi rapi
    ]
    st_hamx = evaluate_candle_structure(hamx_pair, at_hamx, hamx_candles, [], cfg)
    assert st_hamx.passed, f"HAMX L2B failed: {st_hamx.summary}"
    audit_hamx = score_and_finalize(hamx_pair, sec_hamx, at_hamx, exec_ok, cfg, structure=st_hamx)
    assert audit_hamx.verdict == "ENTRY_READY"
    hamx_alert = format_entry_alert(audit_hamx)
    assert "[JALUR 1 · HIGH-VEL BASE]" in hamx_alert
    assert "Net Inflow 5m" in hamx_alert

    # 2. Replay $SOLCAT di Post-Dip Reclaim $43.2K (lulus $22K -> dip $11K -> reclaim $43.2K -> peak $94.8K)
    solcat_pair = _make_pair(
        mint="5dAtf9m4ibT8AExdz3RD1g6wukQz5rPtj9ovFZSzr8kZ",
        pair_address="SolcatPool111111111111111111111111111111111",
        dex_id="pumpswap",
        symbol="SOLCAT",
        name="SolCat",
        quote_mint=SOL_MINT,
        quote_symbol="SOL",
        price_usd=0.0000432,
        market_cap=43_200.0,
        liquidity_usd=13_500.0,     # 31.3% MC >= 20%
        vol_m5=5_000.0,             # accel = 5000 / (28000/12) = 2.14x >= 1.35x
        vol_h1=28_000.0,            # Turn1h = 0.65x >= 0.35x
        vol_h6=42_000.0,
        vol_h24=42_000.0,
        buys_m5=52,
        sells_m5=30,                # 82 tx -> $61/tx, 63.4% buy
        buys_h1=280,
        sells_h1=195,               # 475 tx -> $58.9/tx, 58.9% buy
        buys_h6=410,
        sells_h6=320,
        buys_h24=410,
        sells_h24=320,
        price_change_m5=28.0,
        price_change_h1=164.0,
        price_change_h6=120.0,
        price_change_h24=120.0,
        pool_count=1,
        is_boosted=False,
        has_socials=True,
        social_count=2,
        has_website=True,
        pair_created_at_ms=now_ms - 75 * 60_000,
        feed_sources=("incubator_rescan", "jup_organic_5m"),
    )
    solcat_rc = _clean_rugcheck()
    solcat_rc["totalHolders"] = 310
    solcat_jup = {
        "organicScore": 59.8,
        "stats5m": {
            "buyVolume": 3_400.0,
            "sellVolume": 1_600.0,          # Net +$1.8K, BuyVol 68.0%
            "buyOrganicVolume": 2_200.0,    # 64.7% organik
            "numTraders": 54,
            "numOrganicBuyers": 32,
            "numNetBuyers": 14,
            "holderChange": 2.4,
        },
        "stats1h": {
            "buyVolume": 16_500.0,
            "sellVolume": 11_500.0,         # BuyVol1h 58.9%
            "holderChange": 8.5,
        },
    }
    at_solcat = evaluate_anti_top(solcat_pair, cfg, now_ms=now_ms)
    assert at_solcat.passed, f"SOLCAT L2A failed: {[c.detail for c in at_solcat.checks if not c.passed]}"
    assert at_solcat.is_post_dip_reclaim is True
    sec_solcat = evaluate_security(solcat_pair, solcat_rc, now_ms=now_ms, jup_token=solcat_jup)
    assert sec_solcat.passed, f"SOLCAT L1 failed: {[c.detail for c in sec_solcat.checks if not c.passed]}"
    audit_solcat = score_and_finalize(solcat_pair, sec_solcat, at_solcat, exec_ok, cfg)
    assert audit_solcat.verdict == "ENTRY_READY"
    solcat_alert = format_entry_alert(audit_solcat)
    assert "[JALUR 1 · POST-DIP RECLAIM]" in solcat_alert

    # 3. Replay $DAUNTLESS di Post-Dip Reclaim $55K (tidur 3 jam pasca-dip $8.7K -> reclaim $55K -> peak $168.7K)
    dauntless_pair = _make_pair(
        mint="EjHFefFvbHHt8Fzq4DnTtMLQeXCWCkybkVS5m6DWUKYa",
        pair_address="DauntPool1111111111111111111111111111111111",
        dex_id="raydium",
        symbol="DAUNTLESS",
        name="Dauntless",
        quote_mint=SOL_MINT,
        quote_symbol="SOL",
        price_usd=0.000055,
        market_cap=55_000.0,
        liquidity_usd=18_500.0,     # 33.6% MC >= 20%
        vol_m5=6_500.0,             # accel = 6500 / (24000/12) = 3.25x >= 1.35x
        vol_h1=24_000.0,            # Turn1h = 0.44x >= 0.35x
        vol_h6=48_000.0,
        vol_h24=48_000.0,
        buys_m5=60,
        sells_m5=32,                # 92 tx -> $70.7/tx, 65.2% buy
        buys_h1=240,
        sells_h1=160,               # 400 tx -> $60/tx, 60.0% buy
        buys_h6=460,
        sells_h6=380,
        buys_h24=460,
        sells_h24=380,
        price_change_m5=38.0,
        price_change_h1=285.0,
        price_change_h6=110.0,
        price_change_h24=110.0,
        pool_count=1,
        is_boosted=False,
        has_socials=True,
        social_count=2,
        has_website=True,
        pair_created_at_ms=now_ms - 245 * 60_000,
        feed_sources=("incubator_rescan", "dex_raydium"),
    )
    dauntless_jup = {
        "organicScore": 62.0,
        "stats5m": {
            "buyVolume": 4_450.0,
            "sellVolume": 2_050.0,          # Net +$2.4K, BuyVol 68.5%
            "buyOrganicVolume": 3_100.0,    # 69.7% organik
            "numTraders": 64,
            "numOrganicBuyers": 40,
            "numNetBuyers": 18,
            "holderChange": 3.1,
        },
        "stats1h": {
            "buyVolume": 14_800.0,
            "sellVolume": 9_200.0,          # BuyVol1h 61.7%
            "holderChange": 11.4,
        },
    }
    at_daunt = evaluate_anti_top(dauntless_pair, cfg, now_ms=now_ms)
    assert at_daunt.passed, f"DAUNTLESS L2A failed: {[c.detail for c in at_daunt.checks if not c.passed]}"
    assert at_daunt.is_post_dip_reclaim is True
    sec_daunt = evaluate_security(dauntless_pair, solcat_rc, now_ms=now_ms, jup_token=dauntless_jup)
    assert sec_daunt.passed, f"DAUNTLESS L1 failed: {[c.detail for c in sec_daunt.checks if not c.passed]}"
    audit_daunt = score_and_finalize(dauntless_pair, sec_daunt, at_daunt, exec_ok, cfg)
    assert audit_daunt.verdict == "ENTRY_READY"

    # 4. Anti-Bad-Coin Real Money Guard (SEMUA JALUR): 4 Jebakan WAJIB HARD VETO!
    # 4a) Fake-Click Whale Dump: DexScreener 80% buy clicks tapi BuyVol USD hanya 20% ($1.2K vs $4.8K sell)
    fake_click_pair = replace(solcat_pair, buys_m5=80, sells_m5=20)
    fake_click_jup = {
        "organicScore": 65.0,
        "stats5m": {
            "buyVolume": 1_200.0,
            "sellVolume": 4_800.0,          # BuyVol 20.0% < 51% -> VETO!
            "buyOrganicVolume": 900.0,
            "numNetBuyers": 10,
            "holderChange": 1.0,
        },
        "stats1h": {"buyVolume": 15_000.0, "sellVolume": 12_000.0, "holderChange": 2.0},
    }
    sec_fake_click = evaluate_security(fake_click_pair, solcat_rc, now_ms=now_ms, jup_token=fake_click_jup)
    assert not sec_fake_click.passed
    assert any(c.id == "real_money_orderflow" and not c.passed for c in sec_fake_click.checks)

    # 4b) Wash-Bot: OrganicScore rendah (18) & Volume Organik hanya 4% ($200 dari $5000)
    wash_low_score_jup = {
        "organicScore": 18.0,
        "stats5m": {
            "buyVolume": 5_000.0,
            "sellVolume": 2_000.0,
            "buyOrganicVolume": 3_500.0,
            "numNetBuyers": 12,
            "holderChange": 1.0,
        },
        "stats1h": {"buyVolume": 16_000.0, "sellVolume": 11_000.0, "holderChange": 2.0},
    }
    sec_wash_score = evaluate_security(solcat_pair, solcat_rc, now_ms=now_ms, jup_token=wash_low_score_jup)
    assert not sec_wash_score.passed
    assert any(c.id == "real_money_orderflow" and not c.passed for c in sec_wash_score.checks)

    wash_low_vol_jup = {
        "organicScore": 62.0,
        "stats5m": {
            "buyVolume": 5_000.0,
            "sellVolume": 2_000.0,
            "buyOrganicVolume": 200.0,      # 4% < 25% -> VETO!
            "numNetBuyers": 12,
            "holderChange": 1.0,
        },
        "stats1h": {"buyVolume": 16_000.0, "sellVolume": 11_000.0, "holderChange": 2.0},
    }
    sec_wash_vol = evaluate_security(solcat_pair, solcat_rc, now_ms=now_ms, jup_token=wash_low_vol_jup)
    assert not sec_wash_vol.passed
    assert any(c.id == "real_money_orderflow" and not c.passed for c in sec_wash_vol.checks)

    # 4c) Negative Net Buyers (numNetBuyers = -4) -> VETO!
    neg_net_jup = {
        "organicScore": 65.0,
        "stats5m": {
            "buyVolume": 4_000.0,
            "sellVolume": 2_000.0,
            "buyOrganicVolume": 2_500.0,
            "numNetBuyers": -4,
            "holderChange": 0.5,
        },
        "stats1h": {"buyVolume": 15_000.0, "sellVolume": 10_000.0, "holderChange": 2.0},
    }
    sec_neg_net = evaluate_security(solcat_pair, solcat_rc, now_ms=now_ms, jup_token=neg_net_jup)
    assert not sec_neg_net.passed
    assert any(c.id == "real_money_orderflow" and not c.passed for c in sec_neg_net.checks)

    # 4d) Fleeing Holders (5m -3.0%, 1h -8.0%) -> VETO!
    flee_jup = {
        "organicScore": 65.0,
        "stats5m": {
            "buyVolume": 4_000.0,
            "sellVolume": 2_000.0,
            "buyOrganicVolume": 2_500.0,
            "numNetBuyers": 8,
            "holderChange": -3.0,
        },
        "stats1h": {
            "buyVolume": 15_000.0,
            "sellVolume": 10_000.0,
            "holderChange": -8.0,
        },
    }
    sec_flee = evaluate_security(solcat_pair, solcat_rc, now_ms=now_ms, jup_token=flee_jup)
    assert not sec_flee.passed
    assert any(c.id == "real_money_orderflow" and not c.passed for c in sec_flee.checks)

    # 5. Graduation Incubator SQLite CRUD (8h TTL)
    async def _check_incubator() -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "incubator_test.db")
            store = ExitGuardStore(db_path=db_path)
            await store.add_incubator_mint(dauntless_pair.mint, ttl_minutes=480)
            await store.add_incubator_mint(solcat_pair.mint, ttl_minutes=480)
            listed = await store.list_incubator_mints(limit=25)
            assert dauntless_pair.mint in listed
            assert solcat_pair.mint in listed
            await store.remove_incubator_mint(dauntless_pair.mint)
            listed_after = await store.list_incubator_mints(limit=25)
            assert dauntless_pair.mint not in listed_after
            assert solcat_pair.mint in listed_after

    asyncio.run(_check_incubator())


def test_v71_hamx_second_wave_grind_and_nova_multiday_replays() -> None:
    """
    Replay v7.1 (kalibrasi on-chain riil $HAMX pukul 11:25–12:00 WIB & $NOVA Hari 1–4):
      1) $HAMX Second-Wave Slow Grind di $124K & $139.7K (6h -47%, 24h +496%, Vol5m $5.2K–$6.7K,
         OrgScore 75 dengan real Axiom/Photon OrgVol 6.2%) -> is_second_wave_grind=True & ENTRY_READY!
      2) $NOVA Day 1 Breakout ($85K), Day 4 Daily Sleeper Wakeup ($71K, 1h +185%, 6h +188%),
         & Day 4 Daily Breakout ($145K) dengan OrgScore 70.4 & real OrgVol 5.7% -> ENTRY_READY!
      3) Pengaman Negatif: pure wash-bot (OrgVol 0.5% meski OrgScore 70), mid-org wash-bot (OrgScore 60 & OrgVol 6%),
         dan pucuk parabolik (6h +300%, 24h +496% bukan revival) WAJIB HARD VETO!
    """
    from dataclasses import replace
    from bot.models import ExecutionResult, GateCheck
    from bot.scoring import score_and_finalize
    from bot.telegram_notifier import format_entry_alert

    cfg = BotConfig()
    now_ms = 1_797_300_000_000
    exec_ok = ExecutionResult(
        passed=True,
        status="VERIFIED",
        checks=(
            GateCheck("jup_01", "EXECUTION", "0.1 SOL", True, "PASS", "1.6%", "<= 4.5%", "ok"),
            GateCheck("jup_1", "EXECUTION", "1.0 SOL", True, "PASS", "4.4%", "<= 13.5%", "ok"),
        ),
        round_trip_loss_01_sol_pct=1.6,
        depth_loss_1_sol_pct=4.4,
        buy_impact_01_sol_pct=0.6,
        sell_impact_01_sol_pct=1.0,
    )

    # 1. $HAMX 12:00 WIB ($139.7K, usia 7.1j, 6h -47.4%, 24h +496%, Vol5m $5.2K, Vol1h $68.8K, OrgScore 75, OrgVol 6.2%)
    hamx_1200 = _make_pair(
        mint="Qs37PWxDELar6hguZk5yo7Tp1rmaPUrxbZ9b2U6pump",
        pair_address="H9kmtgWJ8h9dJ4SXwfvhYbHMWc9SZmUNRvuRgLuKAPhS",
        dex_id="pumpswap",
        symbol="HAMX",
        name="HAMX",
        quote_mint=SOL_MINT,
        quote_symbol="SOL",
        price_usd=0.00014,
        market_cap=139_700.0,
        liquidity_usd=28_600.0,     # 20.5% MC >= 16%
        vol_m5=5_207.0,             # accel = 5207 / (68804/12) = 0.91x >= 0.85x
        vol_h1=68_804.0,            # Turn1h = 0.49x >= 0.25x
        vol_h6=240_000.0,
        vol_h24=2_450_000.0,
        buys_m5=84,
        sells_m5=60,                # 144 tx -> $36.2/tx >= $30, 58.3% buy
        buys_h1=1_100,
        sells_h1=810,               # 1910 tx -> $36.0/tx, 57.6% buy
        buys_h6=3_400,
        sells_h6=2_700,
        buys_h24=32_000,
        sells_h24=25_000,
        price_change_m5=14.2,
        price_change_h1=120.4,
        price_change_h6=-47.4,      # JAUH DI BAWAH 6h lalu -> Revival gelombang ke-2!
        price_change_h24=496.0,
        pool_count=1,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        has_website=True,
        pair_created_at_ms=now_ms - 420 * 60_000,
        feed_sources=("incubator_rescan", "jup_organic_6h"),
    )
    hamx_rc = _clean_rugcheck()
    hamx_rc["score_normalised"] = 1
    hamx_rc["totalHolders"] = 2_298
    hamx_jup_real = {
        "organicScore": 75.0,
        "stats5m": {
            "buyVolume": 3_150.0,
            "sellVolume": 2_057.0,          # BuyVol 60.5%, Net +$1,093
            "buyOrganicVolume": 195.0,      # 6.2% (real Axiom/Photon terminal flow)
            "numTraders": 90,
            "numOrganicBuyers": 7,
            "numNetBuyers": 24,
            "holderChange": 0.6,
        },
        "stats1h": {
            "buyVolume": 38_000.0,
            "sellVolume": 30_800.0,         # BuyVol1h 55.2%
            "holderChange": 1.6,
        },
    }
    at_h12 = evaluate_anti_top(hamx_1200, cfg, now_ms=now_ms)
    assert at_h12.passed, f"HAMX 12:00 L2A failed: {[c.detail for c in at_h12.checks if not c.passed]}"
    assert at_h12.is_second_wave_grind is True
    sec_h12 = evaluate_security(hamx_1200, hamx_rc, now_ms=now_ms, jup_token=hamx_jup_real)
    assert sec_h12.passed, f"HAMX 12:00 L1 failed: {[c.detail for c in sec_h12.checks if not c.passed]}"
    audit_h12 = score_and_finalize(hamx_1200, sec_h12, at_h12, exec_ok, cfg)
    assert audit_h12.verdict == "ENTRY_READY"
    assert "[JALUR 1 · SECOND-WAVE GRIND]" in format_entry_alert(audit_h12)

    # 2. $NOVA Day 4 Daily Sleeper Wakeup ($71K, usia 72j, 1h +185%, 6h +188%, 24h +150%, OrgScore 70.4, OrgVol 5.7%)
    nova_day4_wake = _make_pair(
        mint="AnAL9QQBFE3QiAnVDUXFUSutaNXei4msP6sV1npQpump",
        pair_address="4DNqigiczGitsusk9pkBZfQnWfV2STZbWLVYHzxpMGPv",
        dex_id="pumpswap",
        symbol="NOVA",
        name="nova popstar",
        quote_mint=SOL_MINT,
        quote_symbol="SOL",
        price_usd=0.000075,
        market_cap=71_000.0,
        liquidity_usd=19_200.0,     # 27.0% MC >= 18%
        vol_m5=4_200.0,
        vol_h1=30_500.0,
        vol_h6=38_000.0,
        vol_h24=68_000.0,
        buys_m5=39,
        sells_m5=26,                # 65 tx -> $64.6/tx, 60.0% buy
        buys_h1=261,
        sells_h1=189,               # 450 tx -> $67.8/tx, 58.0% buy
        buys_h6=380,
        sells_h6=295,
        buys_h24=650,
        sells_h24=520,
        price_change_m5=12.0,
        price_change_h1=185.0,
        price_change_h6=188.0,
        price_change_h24=150.0,
        pool_count=2,
        is_boosted=False,
        has_socials=True,
        social_count=1,
        has_website=True,
        pair_created_at_ms=now_ms - 72 * 60 * 60_000,
        feed_sources=("jup_organic_6h", "gecko_trending_1h"),
    )
    nova_rc = _clean_rugcheck()
    nova_rc["score_normalised"] = 1
    nova_rc["totalHolders"] = 932
    nova_jup_real = {
        "organicScore": 70.4,
        "stats5m": {
            "buyVolume": 3_100.0,
            "sellVolume": 1_100.0,          # BuyVol 73.8%, Net +$2,000
            "buyOrganicVolume": 177.0,      # 5.7% real Axiom/Photon flow
            "numTraders": 42,
            "numOrganicBuyers": 5,
            "numNetBuyers": 14,
            "holderChange": 1.5,
        },
        "stats1h": {
            "buyVolume": 18_500.0,
            "sellVolume": 12_000.0,         # BuyVol1h 60.7%
            "holderChange": 8.0,
        },
    }
    at_nova_wake = evaluate_anti_top(nova_day4_wake, cfg, now_ms=now_ms)
    assert at_nova_wake.passed, f"NOVA Day4 wakeup L2A failed: {[c.detail for c in at_nova_wake.checks if not c.passed]}"
    sec_nova_wake = evaluate_security(nova_day4_wake, nova_rc, now_ms=now_ms, jup_token=nova_jup_real)
    assert sec_nova_wake.passed, f"NOVA Day4 wakeup L1 failed: {[c.detail for c in sec_nova_wake.checks if not c.passed]}"
    audit_nova_wake = score_and_finalize(nova_day4_wake, sec_nova_wake, at_nova_wake, exec_ok, cfg)
    assert audit_nova_wake.verdict == "ENTRY_READY"

    # 3. $NOVA Day 4 Daily Consolidation Breakout ($145K -> $548K) dengan OrgVol 5.7% & OrgScore 70.4 -> ENTRY_READY!
    nova_day4_bo = replace(
        nova_day4_wake,
        market_cap=145_000.0,
        liquidity_usd=27_500.0,
        vol_m5=24_000.0,
        vol_h1=95_000.0,
        vol_h6=120_000.0,
        vol_h24=210_000.0,
        buys_m5=186,
        sells_m5=124,
        buys_h1=640,
        sells_h1=460,
        price_change_m5=18.0,
        price_change_h1=85.0,
        price_change_h6=115.0,
        price_change_h24=92.0,
        pool_count=3,
        pair_created_at_ms=now_ms - 92 * 60 * 60_000,
    )
    nova_jup_bo = {
        "organicScore": 70.4,
        "stats5m": {
            "buyVolume": 15_000.0,
            "sellVolume": 9_000.0,
            "buyOrganicVolume": 855.0,      # 5.7%
            "numTraders": 150,
            "numOrganicBuyers": 10,
            "numNetBuyers": 42,
            "holderChange": 3.0,
        },
        "stats1h": {
            "buyVolume": 58_000.0,
            "sellVolume": 37_000.0,
            "holderChange": 12.0,
        },
    }
    at_nova_bo = evaluate_anti_top(nova_day4_bo, cfg, now_ms=now_ms)
    assert at_nova_bo.passed, f"NOVA Day4 BO L2A failed: {[c.detail for c in at_nova_bo.checks if not c.passed]}"
    sec_nova_bo = evaluate_security(nova_day4_bo, nova_rc, now_ms=now_ms, jup_token=nova_jup_bo)
    assert sec_nova_bo.passed, f"NOVA Day4 BO L1 failed: {[c.detail for c in sec_nova_bo.checks if not c.passed]}"
    audit_nova_bo = score_and_finalize(nova_day4_bo, sec_nova_bo, at_nova_bo, exec_ok, cfg)
    assert audit_nova_bo.verdict == "ENTRY_READY"

    # 4. Pengaman Negatif: pure wash-bot (< 1.5% meski OrgScore 70), mid-org wash-bot (< 10% saat OrgScore 60),
    #    dan pucuk parabolik (6h +300%, 24h +496% -> BUKAN second-wave revival!) WAJIB HARD VETO!
    pure_bot_jup = {
        "organicScore": 70.0,
        "stats5m": {
            "buyVolume": 10_000.0,
            "sellVolume": 4_000.0,
            "buyOrganicVolume": 50.0,       # 0.5% < 1.5% -> HARD VETO!
            "numNetBuyers": 15,
            "holderChange": 1.0,
        },
        "stats1h": {"buyVolume": 30_000.0, "sellVolume": 20_000.0, "holderChange": 2.0},
    }
    sec_pure_bot = evaluate_security(hamx_1200, hamx_rc, now_ms=now_ms, jup_token=pure_bot_jup)
    assert not sec_pure_bot.passed
    assert any(c.id == "real_money_orderflow" and not c.passed for c in sec_pure_bot.checks)

    mid_org_wash_jup = {
        "organicScore": 60.0,
        "stats5m": {
            "buyVolume": 10_000.0,
            "sellVolume": 4_000.0,
            "buyOrganicVolume": 600.0,      # 6.0% < 10.0% saat OrgScore < 65 -> HARD VETO!
            "numNetBuyers": 15,
            "holderChange": 1.0,
        },
        "stats1h": {"buyVolume": 30_000.0, "sellVolume": 20_000.0, "holderChange": 2.0},
    }
    sec_mid_wash = evaluate_security(hamx_1200, hamx_rc, now_ms=now_ms, jup_token=mid_org_wash_jup)
    assert not sec_mid_wash.passed
    assert any(c.id == "real_money_orderflow" and not c.passed for c in sec_mid_wash.checks)

    parabolic_fake_second_wave = replace(hamx_1200, price_change_h6=300.0)
    at_para = evaluate_anti_top(parabolic_fake_second_wave, cfg, now_ms=now_ms)
    assert at_para.is_second_wave_grind is False
    assert not at_para.passed
    assert any(c.id == "pre_ath_extension" and not c.passed for c in at_para.checks)


def test_v80_anti_dump_under_100k_and_diamond_hands_retention() -> None:
    """v8.0 Replay & Regression Suite:
    1. Clean <$100K ($62K, 22m) & >=$45K ($180K, 4h) diamond-hands tokens PASS end-to-end.
    2. Universal <$250K Anti-Syndicate Shield vetoes Jito twin-bundle, Dev Serial Farmer,
       and RPC burner wallets even on >=10m Jalur 1 & Jalur 3.
    3. Fail-Closed Jupiter v2 vetoes <$250K when jup_token=None & require_jup_v2_strict=True.
    4. Diamond-Hands Holder Retention vetoes >=$45K tokens with 5m exodus, 1h exodus,
       whale clip-dumping (Sell/BuyClip >= 1.40x), quick-flipper churn (<8% net buyers),
       near-equal seller/buyer ratio (>=92%), or 6h dollar bleed (<49%).
    5. Structure v8.0 vetoes Local 15m VWAP chase (>+12% on <$100K), live 1m dump start
       (2 red 1m / -4.5% 1m / 45% 1m wick), overhead bagholder wall (-35% DD), and
       disables blind OHLCV fallback on <$100K.
    6. Jalur 3 ($20K-$42K >=10m) & Jalur 4 ($20K-$42K 3-9m) remain active for clean setups
       while rejecting thin low-LP / low-tx / >+45% spike traps.
    """
    from dataclasses import replace
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure

    cfg = BotConfig()
    now_ms = 1_776_500_000_000

    clean_rc = {
        "score": 1,
        "rugged": False,
        "token": {"mintAuthority": None, "freezeAuthority": None},
        "risks": [],
        "markets": [{"lp": {"lpLockedPct": 99.5, "quoteUSD": 16_000.0}}],
        "knownAccounts": {
            "PoolVaultV80": {"type": "AMM", "name": "PumpSwap Vault"},
        },
        "topHolders": [
            {"address": "PoolVaultV80", "owner": "PoolVaultV80", "pct": 14.0},
            {"address": "H1", "owner": "H1", "pct": 3.2},
            {"address": "H2", "owner": "H2", "pct": 2.8},
            {"address": "H3", "owner": "H3", "pct": 2.5},
            {"address": "H4", "owner": "H4", "pct": 2.1},
            {"address": "H5", "owner": "H5", "pct": 1.9},
            {"address": "H6", "owner": "H6", "pct": 1.7},
            {"address": "H7", "owner": "H7", "pct": 1.5},
            {"address": "H8", "owner": "H8", "pct": 1.3},
            {"address": "H9", "owner": "H9", "pct": 1.1},
            {"address": "H10", "owner": "H10", "pct": 0.9},
        ],
    }
    clean_rpc_balances = [1.8, 3.4, 0.9, 5.2, 2.1, 0.65, 4.0, 1.2]

    exec_ok = evaluate_execution_quotes(
        {"outAmount": "1000000000", "priceImpactPct": "0.35"},
        {"outAmount": "98800000", "priceImpactPct": "0.35"},
        {"outAmount": "9800000000", "priceImpactPct": "1.9"},
        {"outAmount": "952000000", "priceImpactPct": "2.0"},
        cfg,
    )

    # 5m OHLCV: clean stair-step near Local 15m VWAP (+4.5% <= +12%)
    candles_5m_clean = [
        [100.0, 0.000050, 0.000054, 0.000049, 0.000053, 3_200.0],
        [400.0, 0.000053, 0.000057, 0.000052, 0.000056, 3_800.0],
        [700.0, 0.000056, 0.000060, 0.000055, 0.000059, 4_600.0],
        [1000.0, 0.000059, 0.000063, 0.000058, 0.000062, 5_800.0],
    ]
    # 1m OHLCV: live healthy green follow-through (no dump start)
    candles_1m_clean = [
        [1000.0, 0.000059, 0.0000605, 0.0000588, 0.0000602, 1_200.0],
        [1060.0, 0.0000602, 0.0000615, 0.0000600, 0.0000612, 1_450.0],
        [1120.0, 0.0000612, 0.0000624, 0.0000610, 0.0000620, 1_700.0],
    ]

    # 1A. Clean <$100K ($62K, age 22m) Diamond-Hands -> ENTRY_READY
    pair_62k = _make_pair(
        mint="V80Clean62K111111111111111111111111111111111",
        symbol="DIAMOND62K",
        price_usd=0.000062,
        market_cap=62_000.0,
        liquidity_usd=21_000.0,
        vol_m5=15_500.0,
        vol_h1=72_000.0,
        vol_h6=72_000.0,
        vol_h24=72_000.0,
        buys_m5=95,
        sells_m5=52,
        buys_h1=320,
        sells_h1=190,
        price_change_m5=9.5,
        price_change_h1=42.0,
        price_change_h6=42.0,
        price_change_h24=42.0,
        has_socials=True,
        pair_created_at_ms=now_ms - 22 * 60_000,
    )
    jup_diamond = {
        "organicScore": 74.0,
        "audit": {
            "topHoldersPercentage": 19.0,
            "devBalancePercentage": 1.2,
            "isSus": False,
            "devMints": 2,
            "devMigrations": 1,
        },
        "stats5m": {
            "buyVolume": 9_920.0,       # 64%
            "sellVolume": 5_580.0,      # Net +$4,340 >= $1,000
            "buyOrganicVolume": 4_200.0,
            "numBuys": 95,
            "numSells": 52,             # SellClip = 107.3 vs BuyClip = 104.4 -> 1.03x
            "numBuyers": 62,
            "numSellers": 34,           # 54.8% < 92%
            "numTraders": 82,
            "numNetBuyers": 18,         # 22.0% >= 8%
            "holderChange": 1.2,        # > -0.3%
        },
        "stats1h": {
            "buyVolume": 44_000.0,
            "sellVolume": 28_000.0,     # 61.1%
            "holderChange": 4.5,        # > -1.5%
        },
    }
    at_62k = evaluate_anti_top(pair_62k, cfg, now_ms=now_ms)
    assert at_62k.passed, f"Clean 62K L2A failed: {[c.detail for c in at_62k.checks if not c.passed]}"
    sec_62k = evaluate_security(
        pair_62k,
        clean_rc,
        now_ms=now_ms,
        jup_token=jup_diamond,
        holder_sol_balances=clean_rpc_balances,
        require_jup_v2_strict=True,
    )
    assert sec_62k.passed, f"Clean 62K L1 failed: {[c.detail for c in sec_62k.checks if not c.passed]}"
    assert sec_62k.syndicate_shield_verified is True
    assert sec_62k.holder_change_5m_pct == 1.2
    assert sec_62k.sell_to_buy_ticket_ratio_5m < 1.2
    st_62k = evaluate_candle_structure(
        pair_62k, at_62k, candles_5m_clean, [], cfg, candles_1m=candles_1m_clean
    )
    assert st_62k.passed, f"Clean 62K L2B failed: {[c.detail for c in st_62k.checks if not c.passed]}"
    audit_62k = score_and_finalize(pair_62k, sec_62k, at_62k, exec_ok, cfg, structure=st_62k)
    assert audit_62k.verdict == "ENTRY_READY"

    # 2A. Universal Anti-Syndicate Shield (<$250K): Jito Twin-Bundle (3x 2.0%) VETO on 62K age 22m
    jito_bundle_rc = {
        **clean_rc,
        "topHolders": [
            {"address": "PoolVaultV80", "owner": "PoolVaultV80", "pct": 14.0},
            {"address": "J1", "owner": "J1", "pct": 2.00},
            {"address": "J2", "owner": "J2", "pct": 2.00},
            {"address": "J3", "owner": "J3", "pct": 2.01},
            {"address": "H4", "owner": "H4", "pct": 1.6},
            {"address": "H5", "owner": "H5", "pct": 1.4},
            {"address": "H6", "owner": "H6", "pct": 1.2},
            {"address": "H7", "owner": "H7", "pct": 1.1},
        ],
    }
    sec_jito = evaluate_security(
        pair_62k, jito_bundle_rc, now_ms=now_ms, jup_token=jup_diamond,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_jito.passed
    assert any(c.id == "fresh_grad_bundle_guard" and not c.passed for c in sec_jito.checks)

    # 2B. Dev Serial Farmer (14 mints, 1 migration) VETO on 62K
    jup_serial_dev = {
        **jup_diamond,
        "audit": {**jup_diamond["audit"], "devMints": 14, "devMigrations": 1},
    }
    sec_dev_farm = evaluate_security(
        pair_62k, clean_rc, now_ms=now_ms, jup_token=jup_serial_dev,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_dev_farm.passed
    assert any(c.id == "fresh_grad_dev_reputation" and not c.passed for c in sec_dev_farm.checks)

    # 2C. RPC Burner Wallets (6/8 < 0.15 SOL) VETO on 62K
    burner_balances = [0.02, 0.04, 0.01, 0.08, 0.03, 0.05, 1.5, 2.0]
    sec_burners = evaluate_security(
        pair_62k, clean_rc, now_ms=now_ms, jup_token=jup_diamond,
        holder_sol_balances=burner_balances, require_jup_v2_strict=True,
    )
    assert not sec_burners.passed
    assert any(c.id == "fresh_grad_wallet_quality" and not c.passed for c in sec_burners.checks)

    # 2D. Fail-Closed Jupiter v2 (jup_token=None with require_jup_v2_strict=True) VETO on <$250K
    sec_no_jup = evaluate_security(
        pair_62k, clean_rc, now_ms=now_ms, jup_token=None,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_no_jup.passed
    assert any(c.id == "real_money_orderflow" and not c.passed for c in sec_no_jup.checks)

    # 3. Diamond-Hands Holder Retention on >=$45K ($180K, age 4h)
    pair_180k = _make_pair(
        mint="V80Diamond180K111111111111111111111111111111",
        symbol="HOLD180K",
        price_usd=0.00018,
        market_cap=180_000.0,
        liquidity_usd=48_000.0,
        vol_m5=24_000.0,
        vol_h1=135_000.0,
        vol_h6=420_000.0,
        vol_h24=620_000.0,
        buys_m5=120,
        sells_m5=70,
        buys_h1=450,
        sells_h1=280,
        price_change_m5=8.0,
        price_change_h1=35.0,
        price_change_h6=65.0,
        price_change_h24=85.0,
        has_socials=True,
        pair_created_at_ms=now_ms - 4 * 60 * 60_000,
    )
    jup_180k_ok = {
        "organicScore": 76.0,
        "audit": {"topHoldersPercentage": 18.0, "devBalancePercentage": 0.5, "isSus": False},
        "stats5m": {
            "buyVolume": 14_800.0,
            "sellVolume": 9_200.0,
            "buyOrganicVolume": 7_500.0,
            "numBuys": 120,
            "numSells": 70,
            "numBuyers": 75,
            "numSellers": 42,
            "numTraders": 98,
            "numNetBuyers": 20,
            "holderChange": 0.6,
        },
        "stats1h": {"buyVolume": 80_000.0, "sellVolume": 55_000.0, "holderChange": 3.8},
        "stats6h": {"buyVolume": 231_000.0, "sellVolume": 189_000.0},  # 55% >= 49%
    }
    sec_180k_ok = evaluate_security(
        pair_180k, clean_rc, now_ms=now_ms, jup_token=jup_180k_ok,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert sec_180k_ok.passed, f"Clean 180K L1 failed: {[c.detail for c in sec_180k_ok.checks if not c.passed]}"

    # 3A. 5m holder exodus (-0.8%) even when 1h is +4.0% -> VETO
    jup_exodus_5m = {
        **jup_180k_ok,
        "stats5m": {**jup_180k_ok["stats5m"], "holderChange": -0.8},
    }
    sec_exodus_5m = evaluate_security(
        pair_180k, clean_rc, now_ms=now_ms, jup_token=jup_exodus_5m,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_exodus_5m.passed
    assert any(c.id == "holder_retention_diamond_hands" and not c.passed for c in sec_exodus_5m.checks)

    # 3B. 1h holder exodus (-2.2% < -1.5%) -> VETO
    jup_exodus_1h = {
        **jup_180k_ok,
        "stats1h": {**jup_180k_ok["stats1h"], "holderChange": -2.2},
    }
    sec_exodus_1h = evaluate_security(
        pair_180k, clean_rc, now_ms=now_ms, jup_token=jup_exodus_1h,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_exodus_1h.passed
    assert any(c.id == "holder_retention_diamond_hands" and not c.passed for c in sec_exodus_1h.checks)

    # 3C. Whale / Early-holder clip dumping: SellClip 1.65x > BuyClip while BuyVol5m 56% (<60%) -> VETO
    jup_whale_dump = {
        **jup_180k_ok,
        "stats5m": {
            **jup_180k_ok["stats5m"],
            "buyVolume": 13_440.0,      # 56.0%
            "sellVolume": 10_560.0,     # 44.0%
            "numBuys": 120,             # avg buy = $112
            "numSells": 57,             # avg sell = $185.3 -> ratio 1.65x >= 1.40x!
        },
    }
    sec_whale_dump = evaluate_security(
        pair_180k, clean_rc, now_ms=now_ms, jup_token=jup_whale_dump,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_whale_dump.passed
    assert any(c.id == "holder_retention_diamond_hands" and not c.passed for c in sec_whale_dump.checks)

    # 3D. Quick-flipper churn: numNetBuyers=2 / numTraders=60 (3.3% < 8%) -> VETO
    jup_churn = {
        **jup_180k_ok,
        "stats5m": {**jup_180k_ok["stats5m"], "numTraders": 60, "numNetBuyers": 2},
    }
    sec_churn = evaluate_security(
        pair_180k, clean_rc, now_ms=now_ms, jup_token=jup_churn,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_churn.passed
    assert any(c.id == "holder_retention_diamond_hands" and not c.passed for c in sec_churn.checks)

    # 3E. Unique sellers matching buyers (29/30 = 96.7% >= 92%) -> VETO
    jup_equal_sellers = {
        **jup_180k_ok,
        "stats5m": {**jup_180k_ok["stats5m"], "numBuyers": 30, "numSellers": 29},
    }
    sec_eq_sell = evaluate_security(
        pair_180k, clean_rc, now_ms=now_ms, jup_token=jup_equal_sellers,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_eq_sell.passed
    assert any(c.id == "holder_retention_diamond_hands" and not c.passed for c in sec_eq_sell.checks)

    # 3F. 6h dollar bleed (BuyVol6h 46% < 49% on >=$45K age >=3h) -> VETO
    jup_bleed_6h = {
        **jup_180k_ok,
        "stats6h": {"buyVolume": 193_200.0, "sellVolume": 226_800.0},  # 46%
    }
    sec_bleed_6h = evaluate_security(
        pair_180k, clean_rc, now_ms=now_ms, jup_token=jup_bleed_6h,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_bleed_6h.passed
    assert any(c.id == "holder_retention_diamond_hands" and not c.passed for c in sec_bleed_6h.checks)

    # 4A. Structure v8.0: Local 15m VWAP chase (+18% > +12%) on <$100K age 35m -> VETO
    pair_vwap_chase = replace(
        pair_62k,
        price_usd=0.000070,
        price_change_m5=15.0,
        pair_created_at_ms=now_ms - 35 * 60_000,
    )
    at_vwap = evaluate_anti_top(pair_vwap_chase, cfg, now_ms=now_ms)
    candles_5m_chase = [
        [100.0, 0.000053, 0.000055, 0.000052, 0.000054, 7_500.0],
        [400.0, 0.000054, 0.000056, 0.000053, 0.000055, 9_000.0],
        [700.0, 0.000055, 0.000058, 0.000054, 0.000057, 9_000.0],
        [1000.0, 0.000057, 0.000072, 0.000057, 0.000070, 3_500.0],
    ]
    st_vwap = evaluate_candle_structure(
        pair_vwap_chase, at_vwap, candles_5m_chase, [], cfg, candles_1m=candles_1m_clean
    )
    assert not st_vwap.passed
    assert any(c.id == "anti_chase_vwap_ceiling" and not c.passed for c in st_vwap.checks)

    # 4B. Structure v8.0: Live 1m dump start (2 red 1m candles + -4.5% drop) while 5m looks green -> VETO
    candles_1m_dump = [
        [1000.0, 0.000060, 0.000064, 0.000060, 0.0000635, 2_000.0],
        [1060.0, 0.0000635, 0.0000638, 0.0000615, 0.0000618, 2_400.0],
        [1120.0, 0.0000618, 0.0000620, 0.0000588, 0.0000590, 2_800.0],
    ]
    st_1m_dump = evaluate_candle_structure(
        pair_62k, at_62k, candles_5m_clean, [], cfg, candles_1m=candles_1m_dump
    )
    assert not st_1m_dump.passed
    assert any(c.id == "micro_1m_live_momentum" and not c.passed for c in st_1m_dump.checks)

    # 4C. Structure v8.0: Overhead bagholder wall (-35% DD on <$100K without strong reclaim) -> VETO
    candles_5m_bag = [
        [100.0, 0.000080, 0.000092, 0.000078, 0.000090, 9_500.0],
        [400.0, 0.000090, 0.000100, 0.000080, 0.000082, 12_000.0],
        [700.0, 0.000082, 0.000083, 0.000062, 0.000064, 9_000.0],
        [1000.0, 0.000064, 0.000067, 0.000061, 0.000065, 5_500.0],
    ]
    st_bag = evaluate_candle_structure(
        pair_62k, at_62k, candles_5m_bag, [], cfg, candles_1m=candles_1m_clean
    )
    assert not st_bag.passed
    assert any(c.id == "anti_bagholder_wall" and not c.passed for c in st_bag.checks)

    # 4D. Structure v8.0: Blind OHLCV fallback disabled on <$100K -> VETO
    st_empty = evaluate_candle_structure(pair_62k, at_62k, [], [], cfg)
    assert not st_empty.passed
    assert any(c.id == "ohlcv_intraday_fallback" and not c.passed for c in st_empty.checks)

    # 5. Jalur 3 ($20K-$42K >=10m) & Jalur 4 ($20K-$42K 3-9m) remain ACTIVE for clean setups
    #    and REJECT thin traps / vertical spikes.
    jalur3_clean = _make_pair(
        mint="V80Jalur3Clean111111111111111111111111111111",
        symbol="J3CLEAN",
        market_cap=30_000.0,
        liquidity_usd=10_200.0,         # >= max($9K, 25% MC)
        vol_m5=7_200.0,                 # >= $6K
        vol_h1=28_000.0,
        vol_h24=28_000.0,
        buys_m5=54,
        sells_m5=28,                    # 82 tx >= 35
        buys_h1=180,
        sells_h1=100,
        price_change_m5=11.0,           # <= +16%
        price_change_h1=45.0,           # <= +110%
        price_change_h24=45.0,
        has_socials=True,
        pair_created_at_ms=now_ms - 18 * 60_000,
    )
    at_j3_ok = evaluate_anti_top(jalur3_clean, cfg, now_ms=now_ms)
    assert at_j3_ok.is_micro_scalp is True
    assert at_j3_ok.passed, f"Clean Jalur 3 failed: {[c.detail for c in at_j3_ok.checks if not c.passed]}"

    jalur3_thin_trap = replace(jalur3_clean, liquidity_usd=7_200.0, vol_m5=3_000.0, buys_m5=12, sells_m5=8)
    at_j3_trap = evaluate_anti_top(jalur3_thin_trap, cfg, now_ms=now_ms)
    assert not at_j3_trap.passed

    jalur4_clean = _make_pair(
        mint="V80Jalur4Clean111111111111111111111111111111",
        symbol="J4CLEAN",
        market_cap=28_000.0,
        liquidity_usd=9_800.0,          # >= $8.5K
        vol_m5=22_000.0,                # >= $18K
        vol_h1=22_000.0,
        vol_h24=22_000.0,
        buys_m5=140,
        sells_m5=80,                    # 220 tx >= 75, avg $100 >= $32, buy 63.6% >= 58%
        buys_h1=140,
        sells_h1=80,
        price_change_m5=28.0,           # <= +45%
        price_change_h1=55.0,           # <= +120%
        price_change_h24=55.0,
        has_socials=True,
        pair_created_at_ms=now_ms - 5 * 60_000,  # 3-9m window
    )
    at_j4_ok = evaluate_anti_top(jalur4_clean, cfg, now_ms=now_ms)
    assert at_j4_ok.is_fresh_grad_ignition is True
    assert at_j4_ok.passed, f"Clean Jalur 4 failed: {[c.detail for c in at_j4_ok.checks if not c.passed]}"

    jalur4_spike_trap = replace(jalur4_clean, price_change_m5=72.0)  # > +45% FOMO spike
    at_j4_spike = evaluate_anti_top(jalur4_spike_trap, cfg, now_ms=now_ms)
    assert not at_j4_spike.passed


def test_v81_post_grad_reclaim_achi_and_dmr():
    """
    v8.1 Regression Test #48 — Forensic Replay of $Achi (04:30Z, $48K -> $628K)
    & $DMR (19:25Z, $58.9K -> $1.14M) + Strict Negative Guards:
      1. $Achi @ 04:30Z: Public Launchpad Deployer (845 mints, 41 migrations, 0% dev bag),
         diffuse 380-wallet transfer hub + clean RugCheck score=1, base breakout (+17.3%,
         +49% raw vol expansion, Turn1h=5.6x) -> MUST PASS L2A, L1, L2B -> ENTRY_READY.
      2. $DMR @ 19:25Z: 3 giant retail transfer hubs (212-246W each) + clean RugCheck score=1,
         post-shakeout (-58% flush) ATH reclaim (+20.8%, +43% raw vol expansion, no socials yet)
         -> MUST PASS L2A, L1, L2B -> ENTRY_READY.
      3. Negative #1: Real type="trade" Jito bundle (15% > 12%) -> STILL HARD VETOED!
      4. Negative #2: Serial scammer (14 mints, 1 migration) & Launchpad deployer holding
         dev bag (80 mints, 20 migrations, dev=2.5% > 0.5%) -> STILL HARD VETOED!
      5. Negative #3: Low-volume vertical VWAP chase (+18% above Local15m VWAP with collapsing
         raw candle volume 3.5K vs 9K) -> STILL VETOED!
    """
    from bot.models import ExecutionResult
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure

    cfg = BotConfig()
    now_ms = 1_776_300_000_000
    clean_rpc_balances = [1.8, 3.2, 2.5, 4.1, 1.4, 2.9, 5.0, 2.1]
    clean_exec = ExecutionResult(
        passed=True,
        status="LIVE",
        buy_impact_01_sol_pct=0.7,
        sell_impact_01_sol_pct=0.7,
        round_trip_loss_01_sol_pct=1.4,
        depth_loss_1_sol_pct=5.2,
        checks=[],
    )

    # --- 1. POSITIVE: $Achi @ 04:30Z ($48,056 MC, age 61m, 5m before +138% leg to $145K -> $628K) ---
    achi_pair = _make_pair(
        mint="7vyEg5W8vQhk9fnu6TzXvTfmSncfdiWKjVWFxB4Fpump",
        symbol="Achi",
        market_cap=48_056.0,
        liquidity_usd=21_800.0,
        vol_m5=8_648.0,
        vol_h1=268_000.0,          # Turn1h = 5.58x; raw vol_m5_accel = 8.65K / 22.33K = 0.39x
        vol_h24=268_000.0,
        buys_m5=48,
        sells_m5=30,               # 78 tx, 61.5% buy
        buys_h1=1_220,
        sells_h1=980,
        price_change_m5=17.3,
        price_change_h1=62.0,
        price_change_h24=62.0,
        has_socials=True,
        pair_created_at_ms=now_ms - 61 * 60_000,
    )
    achi_rug = {
        "score": 1,
        "risks": [],
        "totalMarketLiquidity": 21_800.0,
        "totalHolders": 310,
        "mintAuthority": None,
        "freezeAuthority": None,
        "tokenMeta": {"mutable": False},
        "markets": [{"lp": {"lpLockedPct": 100.0}}],
        "topHolders": [
            {"address": f"AchiH{i}", "pct": p, "insider": False}
            for i, p in enumerate([2.7, 2.3, 2.0, 1.8, 1.6, 1.4, 1.3, 1.1, 1.0, 0.8])
        ],  # top10 = 16.0%, organic varied distribution, insider_holders = 0%
        "insiderNetworks": [
            # Giant 380-wallet diffuse CEX/bot-router transfer hub (0.005%/W) -> excluded
            {"id": "hub380", "type": "transfer", "size": 380, "tokenAmount": 19_000_000, "currentHolding": 19_000_000},
            # Micro-dust transfer network (0.12%/W < 0.25%/W) -> excluded
            {"id": "dust80", "type": "transfer", "size": 80, "tokenAmount": 96_000_000, "currentHolding": 96_000_000},
            # Concentrated AMM/router transfer cluster (18% <= 25% when clean) -> allowed
            {"id": "amm12", "type": "transfer", "size": 12, "tokenAmount": 180_000_000, "currentHolding": 180_000_000},
        ],
        "token": {"supply": 1_000_000_000, "decimals": 0},
    }
    achi_jup = {
        "id": achi_pair.mint,
        "holderCount": 310,
        "organicScore": 78.0,
        "audit": {
            "mintAuthorityDisabled": True,
            "freezeAuthorityDisabled": True,
            "topHoldersPercentage": 16.0,
            "devBalancePercentage": 0.0,
            "devMints": 845,         # Public X/launchpad bot (j7m.io)
            "devMigrations": 41,     # 41 migrations + 0% dev bag -> exempted!
            "isSus": False,
        },
        "stats5m": {
            "buyVolume": 5_620.0,
            "sellVolume": 3_028.0,
            "buyOrganicVolume": 3_200.0,
            "numBuys": 48,
            "numSells": 30,
            "numBuyers": 40,
            "numSellers": 22,
            "numOrganicBuyers": 32,
            "numTraders": 62,
            "numNetBuyers": 18,
            "holderChange": 2.4,
        },
        "stats1h": {
            "buyVolume": 152_000.0,
            "sellVolume": 116_000.0,
            "numOrganicBuyers": 240,
            "numTraders": 490,
            "numNetBuyers": 92,
            "holderChange": 18.0,
        },
    }
    achi_candles_5m = [
        [100.0, 0.000040, 0.000056, 0.000036, 0.000049, 46_000.0],  # launch sniper bar
        [400.0, 0.000049, 0.000055, 0.000038, 0.000041, 22_000.0],  # early shakeout
        [700.0, 0.000041, 0.000042, 0.000037, 0.0000385, 6_200.0],  # base 1 (low)
        [1000.0, 0.0000385, 0.000041, 0.000038, 0.000040, 5_600.0], # base 2 (green)
        [1300.0, 0.000040, 0.000042, 0.000039, 0.000041, 5_800.0],  # base 3 (higher low green)
        [1600.0, 0.000041, 0.000049, 0.0000405, 0.00004806, 8_648.0],  # +17.3% expanding breakout (+49% raw vol!)
    ]
    achi_candles_1m = [
        [1500.0, 0.000043, 0.000045, 0.0000425, 0.0000448, 2_200.0],
        [1560.0, 0.0000448, 0.000047, 0.0000445, 0.0000468, 2_900.0],
        [1620.0, 0.0000468, 0.000049, 0.0000465, 0.00004806, 3_548.0],
    ]

    at_achi = evaluate_anti_top(achi_pair, cfg, now_ms=now_ms)
    assert at_achi.passed, f"$Achi L2A failed: {[c.detail for c in at_achi.checks if not c.passed]}"
    sec_achi = evaluate_security(
        achi_pair, achi_rug, now_ms=now_ms, jup_token=achi_jup,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert sec_achi.passed, f"$Achi L1 failed: {[c.detail for c in sec_achi.checks if not c.passed]}"
    st_achi = evaluate_candle_structure(
        achi_pair, at_achi, achi_candles_5m, [], cfg, candles_1m=achi_candles_1m
    )
    assert st_achi.passed, f"$Achi L2B failed: {[c.detail for c in st_achi.checks if not c.passed]}"
    res_achi = score_and_finalize(achi_pair, sec_achi, at_achi, clean_exec, cfg, structure=st_achi)
    assert res_achi.verdict == "ENTRY_READY", f"$Achi verdict={res_achi.verdict}, score={res_achi.total_score}"

    # --- 2. POSITIVE: $DMR @ 19:25Z ($58,904 MC, age 23m, post-shakeout ATH reclaim -> $1.14M) ---
    dmr_pair = _make_pair(
        mint="63hc4n3M1wjJCie9Ri1t78971Ky51uH3MBkr1dYBpump",
        symbol="DMR",
        market_cap=58_904.0,
        liquidity_usd=22_400.0,
        vol_m5=13_720.0,
        vol_h1=128_000.0,
        vol_h24=128_000.0,
        buys_m5=74,
        sells_m5=42,               # 116 tx, 63.8% buy
        buys_h1=640,
        sells_h1=410,
        price_change_m5=20.8,
        price_change_h1=135.0,
        price_change_h24=135.0,
        has_socials=False,         # No DexScreener socials propagated yet at launch!
        pair_created_at_ms=now_ms - 23 * 60_000,
    )
    dmr_rug = {
        "score": 1,
        "risks": [],
        "totalMarketLiquidity": 22_400.0,
        "totalHolders": 380,
        "mintAuthority": None,
        "freezeAuthority": None,
        "tokenMeta": {"mutable": False},
        "markets": [{"lp": {"lpLockedPct": 100.0}}],
        "topHolders": [
            {"address": f"DmrH{i}", "pct": p, "insider": False}
            for i, p in enumerate([3.1, 2.6, 2.2, 2.0, 1.8, 1.6, 1.4, 1.2, 1.1, 1.0])
        ],  # top10 = 18.0%, organic varied distribution, insider_holders = 0%
        "insiderNetworks": [
            # 3 giant retail router transfer hubs (246W, 212W, 245W -> 0.015%-0.028%/W) -> excluded
            {"id": "dmrHub1", "type": "transfer", "size": 246, "tokenAmount": 68_000_000, "currentHolding": 68_000_000},
            {"id": "dmrHub2", "type": "transfer", "size": 212, "tokenAmount": 53_000_000, "currentHolding": 53_000_000},
            {"id": "dmrHub3", "type": "transfer", "size": 245, "tokenAmount": 37_000_000, "currentHolding": 37_000_000},
            # Tiny 2.45% cluster -> well below 25%
            {"id": "dmrSmall", "type": "transfer", "size": 4, "tokenAmount": 24_500_000, "currentHolding": 24_500_000},
        ],
        "token": {"supply": 1_000_000_000, "decimals": 0},
    }
    dmr_jup = {
        "id": dmr_pair.mint,
        "holderCount": 380,
        "organicScore": 81.0,
        "audit": {
            "mintAuthorityDisabled": True,
            "freezeAuthorityDisabled": True,
            "topHoldersPercentage": 18.0,
            "devBalancePercentage": 0.0,
            "devMints": 2,
            "devMigrations": 2,
            "isSus": False,
        },
        "stats5m": {
            "buyVolume": 9_100.0,
            "sellVolume": 4_620.0,
            "buyOrganicVolume": 5_200.0,
            "numBuys": 74,
            "numSells": 42,
            "numBuyers": 62,
            "numSellers": 34,
            "numOrganicBuyers": 44,
            "numTraders": 88,
            "numNetBuyers": 24,
            "holderChange": 4.2,
        },
        "stats1h": {
            "buyVolume": 78_000.0,
            "sellVolume": 50_000.0,
            "numOrganicBuyers": 185,
            "numTraders": 360,
            "numNetBuyers": 88,
            "holderChange": 28.0,
        },
    }
    dmr_candles_5m = [
        [100.0, 0.000025, 0.000060, 0.000023, 0.000052, 47_800.0],  # launch sniper bar #1
        [400.0, 0.000052, 0.000055, 0.000028, 0.000030, 31_000.0],  # sniper bar #2 / -53% flush
        [700.0, 0.000030, 0.000035, 0.000025, 0.000033, 10_200.0],  # -58% shakeout bottom
        [1000.0, 0.000033, 0.000049, 0.000032, 0.0000487, 9_580.0], # reclaim leg 1 (higher low)
        [1300.0, 0.0000487, 0.0000602, 0.000048, 0.0000589, 13_720.0],  # +20.8% ATH reclaim (+43% raw vol!)
    ]
    dmr_candles_1m = [
        [1500.0, 0.000051, 0.000054, 0.0000505, 0.0000535, 3_600.0],
        [1560.0, 0.0000535, 0.000057, 0.000053, 0.0000565, 4_500.0],
        [1620.0, 0.0000565, 0.0000602, 0.000056, 0.0000589, 5_620.0],
    ]

    at_dmr = evaluate_anti_top(dmr_pair, cfg, now_ms=now_ms)
    assert at_dmr.passed, f"$DMR L2A failed: {[c.detail for c in at_dmr.checks if not c.passed]}"
    sec_dmr = evaluate_security(
        dmr_pair, dmr_rug, now_ms=now_ms, jup_token=dmr_jup,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert sec_dmr.passed, f"$DMR L1 failed: {[c.detail for c in sec_dmr.checks if not c.passed]}"
    st_dmr = evaluate_candle_structure(
        dmr_pair, at_dmr, dmr_candles_5m, [], cfg, candles_1m=dmr_candles_1m
    )
    assert st_dmr.passed, f"$DMR L2B failed: {[c.detail for c in st_dmr.checks if not c.passed]}"
    res_dmr = score_and_finalize(dmr_pair, sec_dmr, at_dmr, clean_exec, cfg, structure=st_dmr)
    assert res_dmr.verdict == "ENTRY_READY", f"$DMR verdict={res_dmr.verdict}, score={res_dmr.total_score}"

    # --- 3. NEGATIVE #1: Real type="trade" Jito bundle (15% > 12%) -> STILL HARD VETOED! ---
    jito_trade_rug = dict(dmr_rug)
    jito_trade_rug["insiderNetworks"] = [
        {"id": "jitoBundle", "type": "trade", "size": 10, "tokenAmount": 150_000_000, "currentHolding": 150_000_000},
    ]
    sec_jito = evaluate_security(
        dmr_pair, jito_trade_rug, now_ms=now_ms, jup_token=dmr_jup,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_jito.passed
    assert any(c.id == "fresh_grad_bundle_guard" and not c.passed for c in sec_jito.checks)

    # --- 4. NEGATIVE #2: Serial scammer (14 mints, 1 migration) & Launchpad deployer holding bag (2.5%) -> VETO ---
    scammer_jup = dict(achi_jup)
    scammer_jup["audit"] = dict(achi_jup["audit"], devMints=14, devMigrations=1, devBalancePercentage=0.0)
    sec_scam = evaluate_security(
        achi_pair, achi_rug, now_ms=now_ms, jup_token=scammer_jup,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_scam.passed
    assert any(c.id == "fresh_grad_dev_reputation" and not c.passed for c in sec_scam.checks)

    bag_launchpad_jup = dict(achi_jup)
    bag_launchpad_jup["audit"] = dict(achi_jup["audit"], devMints=80, devMigrations=20, devBalancePercentage=2.5)
    sec_bag_lp = evaluate_security(
        achi_pair, achi_rug, now_ms=now_ms, jup_token=bag_launchpad_jup,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_bag_lp.passed
    assert any(c.id == "fresh_grad_dev_reputation" and not c.passed for c in sec_bag_lp.checks)

    # --- 5. NEGATIVE #3: Low-volume vertical VWAP chase (+18% above Local15m VWAP, shrinking raw vol) -> VETO ---
    candles_lowvol_chase = [
        [100.0, 0.000040, 0.000042, 0.000039, 0.000041, 10_000.0],
        [400.0, 0.000041, 0.000042, 0.000040, 0.000041, 9_500.0],
        [700.0, 0.000041, 0.000042, 0.000040, 0.0000415, 9_000.0],
        [1000.0, 0.0000415, 0.000051, 0.0000415, 0.000050, 3_500.0],  # collapsing raw vol 3.5K vs 9K!
    ]
    st_chase = evaluate_candle_structure(
        achi_pair, at_achi, candles_lowvol_chase, [], cfg, candles_1m=achi_candles_1m
    )
    assert not st_chase.passed
    assert any(c.id == "anti_chase_vwap_ceiling" and not c.passed for c in st_chase.checks)


def test_v82_low_mc_revival_momentum_and_anti_trap():
    """
    v8.2 Regression Test #49 — Low-MC Revival Momentum ($24K-$85K waking from dead $4K-$15K low)
    with strict Anti-Dump & Anti-Trap Guards:
      1. POSITIVE: Clean Low-MC Revival ($Declaude @ 22:00Z $47.6K -> $110.8K -> $145.6K,
         age 13.3h, LP $14.4K = 30% MC, Vol5m $14.3K accel 6.8x, 5m +27.7%, 6h +213% from dead $4.5K base,
         Public Launchpad 0% bag, RugCheck score=1, Top1 3.67%, Top10 25.5%, 0% insider/trade bundle)
         -> MUST PASS L2A (is_low_mc_revival=True), L1, L2B -> ENTRY_READY!
      2. NEGATIVE #1 ($FASTERMP trap): Serial Farmer dev (28 mints / 1 migration) + 44.9% 6-cluster
         transfer syndicate + 211 holders -> MUST STILL BE HARD VETOED!
      3. NEGATIVE #2 ($ANTG trap): Non-SOL/USDC meme-quote pool (paired vs ANT) -> MUST STILL BE HARD VETOED!
      4. NEGATIVE #3: Vertical +190% 5m spike (16:40Z chase) -> MUST STILL BE REJECTED (no instant-dump chase)!
      5. NEGATIVE #4: High-MC ($160K) +700% 6h overextended token -> MUST STILL BE VETOED (revival bypass ONLY <= $85K)!
    """
    from dataclasses import replace
    from bot.models import ExecutionResult
    from bot.scoring import score_and_finalize
    from bot.structure import evaluate_candle_structure

    cfg = BotConfig()
    now_ms = 1_776_700_000_000
    clean_rpc_balances = [1.5, 2.8, 3.1, 1.9, 4.2, 2.3, 1.7, 3.6]
    clean_exec = ExecutionResult(
        passed=True,
        status="LIVE",
        buy_impact_01_sol_pct=0.8,
        sell_impact_01_sol_pct=0.8,
        round_trip_loss_01_sol_pct=1.6,
        depth_loss_1_sol_pct=5.4,
        checks=[],
    )

    # --- 1. POSITIVE: $Declaude @ 22:00Z ($47,646 MC, age 13.3h, right before +132% leg to $110.8K -> $145.6K) ---
    declaude_pair = _make_pair(
        mint="9Zqa322LDSYgcN77P9rESBxujXH12LivGUGoyp7Rkvf5",
        symbol="Declaude",
        market_cap=47_646.0,
        liquidity_usd=14_404.0,
        vol_m5=14_348.0,
        vol_h1=25_100.0,
        vol_h6=180_000.0,
        vol_h24=245_000.0,
        buys_m5=236,
        sells_m5=146,              # 382 tx, 61.8% buy, $37.6/tx
        buys_h1=360,
        sells_h1=308,              # 53.9% buy
        buys_h6=2_600,
        sells_h6=2_200,            # 54.2% buy
        buys_h24=3_500,
        sells_h24=2_900,
        price_change_m5=27.7,
        price_change_h1=47.3,
        price_change_h6=213.0,     # Inflated because it woke from dead $4.5K base!
        price_change_h24=280.0,
        has_socials=False,
        pair_created_at_ms=now_ms - int(13.3 * 3600 * 1000),
    )
    declaude_rug = {
        "score": 1,
        "risks": [],
        "totalMarketLiquidity": 14_404.0,
        "totalHolders": 980,
        "mintAuthority": None,
        "freezeAuthority": None,
        "tokenMeta": {"mutable": False},
        "markets": [{"lp": {"lpLockedPct": 100.0}}],
        "topHolders": [
            {"address": f"DecH{i}", "pct": p, "insider": False}
            for i, p in enumerate([3.67, 2.85, 2.84, 2.75, 2.59, 2.56, 2.28, 2.10, 1.98, 1.91])
        ],  # Top1=3.67% <= 5%, Top10=25.53% <= 26.5%, insider=0%
        "insiderNetworks": [
            {"id": "dec1", "type": "transfer", "size": 4, "tokenAmount": 166_000_000, "currentHolding": 166_000_000},
            {"id": "dec2", "type": "transfer", "size": 4, "tokenAmount": 15_000_000, "currentHolding": 15_000_000},
            {"id": "dec3", "type": "transfer", "size": 4, "tokenAmount": 10_000_000, "currentHolding": 10_000_000},
        ],  # 19.1% <= 25% when RugCheck clean surface (score=1, 0 risks, Top1<=5%, Top10<=26.5%, 0% trade bundle)
        "token": {"supply": 1_000_000_000, "decimals": 0},
    }
    declaude_jup = {
        "id": declaude_pair.mint,
        "holderCount": 522,
        "organicScore": 64.0,
        "audit": {
            "mintAuthorityDisabled": True,
            "freezeAuthorityDisabled": True,
            "topHoldersPercentage": 25.53,
            "devBalancePercentage": 0.0,
            "devMints": 23_017,      # Public launchpad bot
            "devMigrations": 425,
            "isSus": False,
        },
        "stats5m": {
            "buyVolume": 9_100.0,
            "sellVolume": 5_248.0,
            "buyOrganicVolume": 4_200.0,
            "numBuys": 236,
            "numSells": 146,
            "numBuyers": 98,
            "numSellers": 54,
            "numOrganicBuyers": 35,
            "numTraders": 135,
            "numNetBuyers": 32,
            "holderChange": 3.4,
        },
        "stats1h": {
            "buyVolume": 14_500.0,
            "sellVolume": 10_600.0,
            "numOrganicBuyers": 68,
            "numTraders": 210,
            "numNetBuyers": 58,
            "holderChange": 9.2,
        },
    }
    declaude_candles_5m = [
        [100.0, 0.000031, 0.000034, 0.000030, 0.000033, 2_100.0],
        [400.0, 0.000033, 0.000035, 0.000032, 0.0000345, 2_400.0],
        [700.0, 0.0000345, 0.000038, 0.000034, 0.0000373, 4_609.0],
        [1000.0, 0.0000373, 0.000049, 0.000037, 0.00004765, 14_348.0],  # +27.7% clean expanding breakout
    ]
    declaude_candles_1m = [
        [1200.0, 0.000041, 0.0000435, 0.0000405, 0.000043, 3_900.0],
        [1260.0, 0.000043, 0.000046, 0.0000428, 0.0000455, 4_800.0],
        [1320.0, 0.0000455, 0.000049, 0.000045, 0.00004765, 5_648.0],
    ]

    at_dec = evaluate_anti_top(declaude_pair, cfg, now_ms=now_ms)
    assert at_dec.is_low_mc_revival is True
    assert at_dec.passed, f"$Declaude L2A failed: {[c.detail for c in at_dec.checks if not c.passed]}"
    sec_dec = evaluate_security(
        declaude_pair, declaude_rug, now_ms=now_ms, jup_token=declaude_jup,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert sec_dec.passed, f"$Declaude L1 failed: {[c.detail for c in sec_dec.checks if not c.passed]}"
    st_dec = evaluate_candle_structure(
        declaude_pair, at_dec, declaude_candles_5m, [], cfg, candles_1m=declaude_candles_1m
    )
    assert st_dec.passed, f"$Declaude L2B failed: {[c.detail for c in st_dec.checks if not c.passed]}"
    res_dec = score_and_finalize(declaude_pair, sec_dec, at_dec, clean_exec, cfg, structure=st_dec)
    assert res_dec.verdict == "ENTRY_READY", f"$Declaude verdict={res_dec.verdict}, score={res_dec.total_score}"

    # --- 2. NEGATIVE #1 ($FASTERMP trap): 44.9% 6-cluster syndicate + Serial Farmer + 211H -> HARD VETOED! ---
    fastermp_rug = {
        **declaude_rug,
        "totalHolders": 211,
        "insiderNetworks": [
            {"id": "f1", "type": "transfer", "size": 16, "tokenAmount": 123_000_000, "currentHolding": 123_000_000},
            {"id": "f2", "type": "transfer", "size": 8, "tokenAmount": 106_000_000, "currentHolding": 106_000_000},
            {"id": "f3", "type": "transfer", "size": 12, "tokenAmount": 69_000_000, "currentHolding": 69_000_000},
            {"id": "f4", "type": "transfer", "size": 4, "tokenAmount": 62_000_000, "currentHolding": 62_000_000},
            {"id": "f5", "type": "transfer", "size": 4, "tokenAmount": 47_000_000, "currentHolding": 47_000_000},
            {"id": "f6", "type": "transfer", "size": 6, "tokenAmount": 42_000_000, "currentHolding": 42_000_000},
        ],  # 44.9% concentrated syndicate!
    }
    fastermp_jup = {
        **declaude_jup,
        "holderCount": 211,
        "organicScore": 51.0,
        "audit": {**declaude_jup["audit"], "devMints": 28, "devMigrations": 1},
    }
    sec_fast = evaluate_security(
        declaude_pair, fastermp_rug, now_ms=now_ms, jup_token=fastermp_jup,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_fast.passed
    assert any(c.id == "fresh_grad_bundle_guard" and not c.passed for c in sec_fast.checks)
    assert any(c.id == "fresh_grad_dev_reputation" and not c.passed for c in sec_fast.checks)

    # --- 3. NEGATIVE #2 ($ANTG trap): Non-SOL/USDC meme-quote pool (paired vs ANT) -> HARD VETOED! ---
    antg_pair = replace(
        declaude_pair,
        mint="HP6bVVT8xfnKVNHzFtLoMn3ne6ncgtFzb6mDskcGpump",
        symbol="ANTG",
        quote_mint="ANTBTZQ1EUuTxUs3tfeampxdqTWPHmwyJmcWj4xoAyNe",
        quote_symbol="ANT",
    )
    sec_antg = evaluate_security(
        antg_pair, declaude_rug, now_ms=now_ms, jup_token=declaude_jup,
        holder_sol_balances=clean_rpc_balances, require_jup_v2_strict=True,
    )
    assert not sec_antg.passed
    assert any(c.id == "hard_quote_mint" and not c.passed for c in sec_antg.checks)

    # --- 4. NEGATIVE #3: Vertical +190% 5m spike -> STILL REJECTED (no instant-dump chase)! ---
    spike_pair = replace(declaude_pair, price_change_m5=190.8)
    at_spike = evaluate_anti_top(spike_pair, cfg, now_ms=now_ms)
    assert not at_spike.is_low_mc_revival
    assert not at_spike.passed

    # --- 5. NEGATIVE #4: High-MC ($160K) +700% 6h overextended token -> STILL VETOED! ---
    high_mc_over = replace(declaude_pair, market_cap=160_000.0, liquidity_usd=35_000.0, price_change_h6=700.0, price_change_h24=900.0)
    at_high = evaluate_anti_top(high_mc_over, cfg, now_ms=now_ms)
    assert not at_high.is_low_mc_revival
    assert not at_high.passed



