"""Orkestrator Pipeline 4-Layer + Layer 2B OHLCV Structure (Batch Scan & Single-Mint Audit)."""

from __future__ import annotations

import asyncio
import time
from typing import Optional
import httpx

from .anti_top import evaluate_anti_top
from .config import BotConfig
from .execution import verify_jupiter_execution
from .feeds import discover_solana_candidates, fetch_pair_for_mint
from .models import (
    AuditResult,
    ExecutionResult,
    GateCheck,
    PairSnapshot,
    SecurityResult,
    StructureResult,
)
from .scoring import score_and_finalize
from .security import (
    evaluate_security,
    extract_top_pure_holder_owners,
    fetch_jupiter_token_v2,
    fetch_rugcheck_report,
    fetch_top_holder_sol_balances,
)
from .structure import fetch_and_evaluate_structure


def _skipped_execution_result(
    reason: str, status: str = "SKIPPED_SECURITY_VETO"
) -> ExecutionResult:
    return ExecutionResult(
        passed=False,
        status=status,
        checks=(
            GateCheck(
                id="jup_skipped",
                layer="EXECUTION",
                label="Simulasi Jupiter Dilewati",
                passed=False,
                severity="VETO",
                actual="SKIPPED",
                threshold="Wajib lolos Layer 1, 2 & 2B OHLCV terlebih dahulu",
                detail=reason,
            ),
        ),
        round_trip_loss_01_sol_pct=None,
        depth_loss_1_sol_pct=None,
        buy_impact_01_sol_pct=None,
        sell_impact_01_sol_pct=None,
    )


def _skipped_security_result(pair: PairSnapshot, reason: str) -> SecurityResult:
    return SecurityResult(
        passed=False,
        checks=(
            GateCheck(
                id="sec_skipped_l2",
                layer="SECURITY",
                label="Audit RugCheck Dilewati (Veto Layer 2)",
                passed=False,
                severity="VETO",
                actual="SKIPPED",
                threshold="Wajib lolos saringan awal Layer 2",
                detail=reason,
            ),
        ),
        hard_quote_symbol=pair.quote_symbol,
        rugcheck_score=None,
        dev_pct=None,
        top1_pct=None,
        top10_pct=None,
        lp_locked_pct=None,
        lp_locked_usd=None,
        is_meteora_nft_lp=False,
        pareto_status="SKIPPED",
    )


async def audit_pair(
    client: httpx.AsyncClient,
    pair: PairSnapshot,
    cfg: BotConfig,
    always_run_jupiter: bool = False,
) -> AuditResult:
    anti_top = evaluate_anti_top(pair, cfg)

    # Pada scan batch (bukan /inspect), hemat waktu & kuota API untuk token yang sudah terkena Hard Veto Layer 2
    if not always_run_jupiter and not anti_top.passed and not anti_top.wait_dip_only:
        first_veto = next((c.detail for c in anti_top.checks if not c.passed), "Veto Layer 2.")
        security = _skipped_security_result(pair, first_veto)
        execution = _skipped_execution_result("Dilewati karena ditolak pada Layer 2 Anti-Top.")
        return score_and_finalize(pair, security, anti_top, execution, cfg, structure=None)

    holder_sol_balances = None
    # v7.0 Universal Real Money Guard: tarik RugCheck + Jupiter Token v2 secara paralel untuk SEMUA jalur!
    rugcheck, jup_token = await asyncio.gather(
        fetch_rugcheck_report(client, pair.mint, pair=pair, solana_rpc_url=cfg.solana_rpc_url, cfg=cfg),
        fetch_jupiter_token_v2(client, pair.mint, cfg=cfg),
    )
    # v8.0 Universal Anti-Syndicate & Fail-Closed Real Money Guard:
    # Jalankan RPC Burner-Wallet Check & Fail-Closed Jupiter v2 untuk SEMUA koin intraday < $250K (bukan hanya Jalur 4!).
    is_intraday_under_250k = anti_top.spot_mc < 250_000.0 and anti_top.age_minutes < 1_200.0
    if (anti_top.is_fresh_grad_ignition or is_intraday_under_250k) and rugcheck:
        top_owners = extract_top_pure_holder_owners(rugcheck, pair=pair, limit=10)
        if len(top_owners) >= 4:
            holder_sol_balances = await fetch_top_holder_sol_balances(
                client, top_owners, rpc_url=cfg.solana_rpc_url, rpc_urls=cfg.solana_rpc_urls()
            )

    security = evaluate_security(
        pair,
        rugcheck,
        require_hyper_viral_holders=anti_top.is_hyper_viral_fasttrack,
        require_steady_climber_holders=anti_top.is_steady_organic_climber,
        require_veteran_swing=anti_top.is_veteran_swing,
        require_micro_scalp=anti_top.is_micro_scalp,
        require_fresh_grad=anti_top.is_fresh_grad_ignition,
        require_mega_hype=anti_top.is_mega_hype_conviction,
        jup_token=jup_token,
        holder_sol_balances=holder_sol_balances,
        require_jup_v2_strict=is_intraday_under_250k,
    )

    # Layer 2B: Verifikasi Struktur Candle OHLCV asli (Anti-Pucuk Blow-Off & Klasifikasi Konsolidasi Harian)
    structure: Optional[StructureResult] = None
    if (security.passed and anti_top.passed) or always_run_jupiter:
        structure = await fetch_and_evaluate_structure(client, pair, anti_top, cfg)

    if (
        security.passed
        and anti_top.passed
        and (structure is None or structure.passed)
    ) or always_run_jupiter:
        execution = await verify_jupiter_execution(client, pair.mint, cfg)
    elif not security.passed:
        execution = _skipped_execution_result(
            "Dilewati untuk hemat kuota API Jupiter karena token ditolak di Layer 1 Security.",
            status="SKIPPED_SECURITY_VETO",
        )
    elif structure is not None and not structure.passed:
        execution = _skipped_execution_result(
            f"Dilewati karena struktur OHLCV ditolak/menunggu ({structure.regime}): {structure.summary}",
            status="SKIPPED_WAIT_DIP" if structure.wait_dip_only else "SKIPPED_STRUCTURE_VETO",
        )
    else:
        execution = _skipped_execution_result(
            "Dilewati pada scan batch karena token berstatus WAIT_DIP (aman on-chain, tunggu pullback).",
            status="SKIPPED_WAIT_DIP",
        )

    return score_and_finalize(pair, security, anti_top, execution, cfg, structure=structure)


async def inspect_mint(
    client: httpx.AsyncClient, mint: str, cfg: BotConfig
) -> Optional[AuditResult]:
    pair = await fetch_pair_for_mint(client, mint, feed_sources=("manual_inspect",), cfg=cfg)
    if not pair:
        return None
    return await audit_pair(client, pair, cfg, always_run_jupiter=True)


async def run_scan_cycle(
    client: httpx.AsyncClient,
    cfg: BotConfig,
    max_stage2: int = 16,
    watchlist_mints: Optional[list[str]] = None,
    incubator_mints: Optional[list[str]] = None,
    new_incubator_out: Optional[list[str]] = None,
) -> tuple[list[AuditResult], list[str]]:
    from .config import ORGANIC_FEED_SOURCES, VERIFIED_HARD_QUOTE_MINTS
    from .feeds import BONDING_CURVE_DEX_IDS

    candidates, feed_notes = await discover_solana_candidates(
        client,
        max_candidates=85,
        watchlist_mints=watchlist_mints,
        incubator_mints=incubator_mints,
        cfg=cfg,
    )
    now_ms = int(time.time() * 1000)

    def _age_min(p: PairSnapshot) -> float:
        if p.pair_created_at_ms <= 0:
            return 999.0
        return max(0.1, (now_ms - p.pair_created_at_ms) / 60_000.0)

    # v8.1 Graduation Incubator Harvest: rekam koin lulusan DEX bersih (0–12 jam) agar dipantau ulang hingga 24 jam
    # (menangkap pola post-dip reclaim $SOLCAT/$DAUNTLESS, post-shakeout ATH reclaim $DMR/$Achi & second-wave $HAMX!).
    # Koin sangat muda (<= 60m) dengan Vol5m >= $8K & LP >= $8.5K tetap direkam meski sosmed DexScreener belum terindeks (mis. $DMR)!
    if new_incubator_out is not None:
        existing_inc = set(incubator_mints or ())
        inc_candidates = [
            p
            for p in candidates
            if (
                p.mint not in existing_inc
                and p.quote_mint in VERIFIED_HARD_QUOTE_MINTS
                and p.dex_id.strip().lower() not in BONDING_CURVE_DEX_IDS
                and (not p.is_boosted)
                and (
                    (p.has_socials or p.has_website)
                    or (_age_min(p) <= 60.0 and p.vol_m5 >= 8_000.0 and p.liquidity_usd >= 8_500.0 and 15_000.0 <= p.market_cap <= 120_000.0)
                    or (p.vol_m5 >= 4_000.0 and p.liquidity_usd >= 10_500.0 and 24_000.0 <= p.market_cap <= 85_000.0)
                )
                and 8_500.0 <= p.market_cap <= 180_000.0
                and p.liquidity_usd >= 6_500.0
                and _age_min(p) <= 720.0
            )
        ]
        inc_candidates.sort(key=lambda p: (p.vol_m5, p.vol_h1), reverse=True)
        for p in inc_candidates[:14]:
            new_incubator_out.append(p.mint)

    def _candidate_rank(p: PairSnapshot) -> tuple[int, int, int, int, int, float, float]:
        is_wl = (
            1
            if ("watchlist_rescan" in p.feed_sources or "incubator_rescan" in p.feed_sources)
            else 0
        )
        non_boosted = 0 if p.is_boosted else 1
        organic_hits = sum(1 for src in p.feed_sources if src in ORGANIC_FEED_SOURCES)
        in_core_corridor = 22_000.0 <= p.market_cap <= 395_000.0 and p.liquidity_usd >= 10_000.0
        in_viral_base_d = (
            395_000.0 < p.market_cap <= 880_000.0
            and p.vol_h1 >= 220_000.0
            and p.liquidity_usd >= 38_000.0
        )
        in_corridor = 1 if (in_core_corridor or in_viral_base_d) else 0
        age_m = _age_min(p)
        is_hv_base_cand = (
            4.0 <= age_m <= 25.0
            and 75_000.0 <= p.market_cap <= 155_000.0
            and p.vol_m5 >= 60_000.0
            and p.vol_h1 >= 220_000.0
            and (not p.is_boosted)
        )
        survived_sniper = 1 if (
            age_m >= cfg.min_pair_age_minutes
            or is_hv_base_cand
            or (6.0 <= age_m < cfg.min_pair_age_minutes and p.vol_m5 >= 25_000.0 and p.vol_h1 >= 90_000.0)
        ) else 0
        has_live_vol = 1 if (
            p.vol_m5 >= 4_500.0
            or (age_m >= 720.0 and p.vol_m5 >= 1_800.0)
            or (
                20_000.0 <= p.market_cap <= 92_000.0
                and p.vol_m5 >= 2_500.0
                and p.liquidity_usd >= 9_000.0
                and (p.has_socials or p.has_website)
                and (not p.is_boosted)
                and p.price_change_h24 <= 500.0
            )
        ) else 0
        early_wave_bonus = (
            42_000.0
            if is_hv_base_cand
            else (
                28_000.0
                if (25_000.0 <= p.market_cap <= 180_000.0 and 6.0 <= age_m <= 240.0 and p.price_change_h24 < 500.0)
                else 0.0
            )
        )
        community_bonus = 18_000.0 if (p.has_socials or p.has_website) else 0.0
        multi_pool_bonus = 20_000.0 if p.pool_count >= 2 else 0.0
        green_bonus = 15_000.0 if p.price_change_m5 >= 0.5 else 0.0
        return (
            in_corridor,
            non_boosted,
            is_wl,
            survived_sniper,
            has_live_vol,
            organic_hits * 25_000.0 + early_wave_bonus + community_bonus + multi_pool_bonus + green_bonus + p.vol_m5,
            p.vol_h1,
        )

    # Jalur 4 (Fresh-Grad Ignition 3–9m) & Jalur 3 (Micro-Scalp >=10m, $20K–$42K → TP $70K):
    # v8.0 Anti-Dump: hapus celah volume tipis $2.5K; wajib LP >= $8.5K, Vol5m >= $6.5K, sosmed aktif, & tidak mengejar spike > +45%!
    micro_scalp_pool = [
        p
        for p in candidates
        if (
            19_500.0 <= p.market_cap <= 43_000.0
            and p.liquidity_usd >= 8_500.0
            and (p.liquidity_usd / max(1.0, p.market_cap)) >= 0.22
            and p.dex_id.strip().lower() not in BONDING_CURVE_DEX_IDS
            and (not p.is_boosted)
            and (p.has_socials or p.has_website)
            and p.vol_m5 >= 6_500.0
            and 1.0 <= p.price_change_m5 <= 45.0
        )
    ]
    micro_scalp_pool.sort(
        key=lambda p: (
            1 if (1.0 <= _age_min(p) < cfg.min_pair_age_minutes and p.vol_m5 >= 15_000.0) else 0,
            1 if ("watchlist_rescan" in p.feed_sources or "incubator_rescan" in p.feed_sources) else 0,
            1 if (p.has_socials or p.has_website) else 0,
            round(p.vol_m5 / max(1.0, p.market_cap), 3),
            round(p.vol_h1 / max(1.0, p.market_cap), 3),
        ),
        reverse=True,
    )
    micro_mints = {p.mint for p in micro_scalp_pool}

    eligible = [
        p
        for p in candidates
        if p.mint not in micro_mints
        and (
            (42_000.0 <= p.market_cap <= 450_000.0 and p.liquidity_usd >= 10_000.0)
            or (450_000.0 < p.market_cap <= 900_000.0 and p.vol_h1 >= 220_000.0 and p.liquidity_usd >= 38_000.0)
        )
        and not (_age_min(p) < 20.0 * 60.0 and (p.price_change_h24 >= 2_000.0 or p.price_change_h6 >= 1_200.0))
    ]

    # Jalur 5 (Mega-Hype Conviction): $850K–$150M, usia >= 2 jam, LP >= $120K, Vol1h >= $200K, Vol24h >= $1M, multi-pool/komunitas!
    mega_hype_pool = [
        p
        for p in candidates
        if (
            p.mint not in micro_mints
            and 850_000.0 <= p.market_cap <= 150_000_000.0
            and _age_min(p) >= 120.0
            and p.liquidity_usd >= 120_000.0
            and p.vol_m5 >= 20_000.0
            and p.vol_h1 >= 200_000.0
            and p.vol_h24 >= 1_000_000.0
            and (p.has_socials or p.has_website)
            and p.dex_id.strip().lower() not in BONDING_CURVE_DEX_IDS
            and p.price_change_m5 >= 0.5
            and p.price_change_h6 <= 180.0
            and p.price_change_h24 <= 600.0
            and (
                _age_min(p) < 10_080.0
                or p.market_cap > 10_000_000.0
                or p.price_change_h6 > 35.0
                or p.price_change_h24 > 65.0
            )
        )
    ]
    mega_hype_pool.sort(
        key=lambda p: (
            1 if "watchlist_rescan" in p.feed_sources else 0,
            sum(1 for s in p.feed_sources if s in ORGANIC_FEED_SOURCES),
            p.vol_h1,
            p.vol_h24,
        ),
        reverse=True,
    )
    mega_mints = {p.mint for p in mega_hype_pool}

    # Jalur 2 (Veteran Swing): koin mapan usia >= 7 hari (10.080m), MC $850K–$10M, LP >= $80K, belum overextended!
    veteran_swing_pool = [
        p
        for p in candidates
        if (
            p.mint not in mega_mints
            and 850_000.0 <= p.market_cap <= 10_000_000.0
            and _age_min(p) >= 10_080.0
            and p.liquidity_usd >= 80_000.0
            and p.vol_h1 >= 18_000.0
            and p.vol_m5 >= 2_000.0
            and p.price_change_m5 >= 0.5
            and p.price_change_h6 <= 35.0
            and p.price_change_h24 <= 65.0
        )
    ]
    veteran_swing_pool.sort(
        key=lambda p: (
            1 if "watchlist_rescan" in p.feed_sources else 0,
            1 if (p.has_socials or p.has_website) else 0,
            p.vol_h1,
            p.liquidity_usd,
        ),
        reverse=True,
    )

    # Bagi slot Stage-2 tanpa overlap: J4/J3 Micro (3) + J5 Mega-Hype (2) + J1 Intraday & Daily + J2 Veteran Swing (2)
    daily_pool = [p for p in eligible if _age_min(p) >= 20.0 * 60.0]
    intraday_pool = [p for p in eligible if _age_min(p) < 20.0 * 60.0]

    daily_pool.sort(key=_candidate_rank, reverse=True)
    intraday_pool.sort(key=_candidate_rank, reverse=True)

    # v8.1 Slot Priority: cegah kelaparan slot Koridor Intraday J1 ($42K–$450K tempat $Achi & $DMR breakout!).
    # Vercel effective_limit = 14 -> J4/J3 Micro (2) + J5 Mega (1) + J2 Veteran (1) + Daily (2) = min 8 FULL SLOTS untuk J1 Intraday!
    effective_limit = min(max_stage2, 14) if cfg.is_vercel else max_stage2
    micro_slots = min(len(micro_scalp_pool), 2)
    mega_slots = min(len(mega_hype_pool), 1)
    veteran_slots = min(len(veteran_swing_pool), 1)
    daily_slots = min(len(daily_pool), 2)
    intraday_slots = max(0, effective_limit - micro_slots - mega_slots - daily_slots - veteran_slots)

    to_audit: list[PairSnapshot] = (
        micro_scalp_pool[:micro_slots]
        + mega_hype_pool[:mega_slots]
        + intraday_pool[:intraday_slots]
        + daily_pool[:daily_slots]
        + veteran_swing_pool[:veteran_slots]
    )
    if len(to_audit) < effective_limit:
        seen = {p.mint for p in to_audit}
        for p in (
            intraday_pool[intraday_slots:]
            + mega_hype_pool[mega_slots:]
            + micro_scalp_pool[micro_slots:]
            + daily_pool[daily_slots:]
            + veteran_swing_pool[veteran_slots:]
        ):
            if p.mint not in seen and len(to_audit) < effective_limit:
                to_audit.append(p)
                seen.add(p.mint)

    # Gunakan concurrency 3 agar GeckoTerminal OHLCV pada finalis tidak terkena 429 burst
    sem = asyncio.Semaphore(3)

    async def bounded_audit(pair: PairSnapshot) -> AuditResult:
        async with sem:
            return await audit_pair(client, pair, cfg, always_run_jupiter=False)

    results = list(await asyncio.gather(*(bounded_audit(p) for p in to_audit)))
    rank = {"ENTRY_READY": 0, "WATCH_PULLBACK": 1, "REJECTED": 2}
    results.sort(key=lambda r: (rank[r.verdict], -r.total_score))
    return results, feed_notes


