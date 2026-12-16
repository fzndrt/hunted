"""6-Feed Async Solana Discovery (GeckoTerminal + DexScreener PumpSwap/Raydium/Profiles/Boosts)."""

from __future__ import annotations

import asyncio
from typing import Any, Optional
import httpx

from .config import (
    BotConfig,
    ORGANIC_FEED_SOURCES,
    SOL_MINT,
    VERIFIED_HARD_QUOTE_MINTS,
    is_valid_solana_mint,
)
from .models import PairSnapshot


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
        return num if num == num else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def parse_dexscreener_pair(
    raw: dict[str, Any], feed_sources: tuple[str, ...] = ()
) -> Optional[PairSnapshot]:
    if str(raw.get("chainId") or "").lower() != "solana":
        return None
    base = raw.get("baseToken") or {}
    quote = raw.get("quoteToken") or {}
    mint = str(base.get("address") or "").strip()
    quote_mint = str(quote.get("address") or "").strip()
    if not is_valid_solana_mint(mint) or mint == SOL_MINT:
        return None

    liq = raw.get("liquidity") or {}
    vol = raw.get("volume") or {}
    txns = raw.get("txns") or {}
    pc = raw.get("priceChange") or {}

    m5_tx = txns.get("m5") or {}
    h1_tx = txns.get("h1") or {}
    h6_tx = txns.get("h6") or {}
    h24_tx = txns.get("h24") or {}

    mc = _safe_float(raw.get("marketCap")) or _safe_float(raw.get("fdv"))
    boosts = raw.get("boosts") or {}
    active_boosts = _safe_int(boosts.get("active")) if isinstance(boosts, dict) else 0
    info = raw.get("info") if isinstance(raw.get("info"), dict) else {}
    socials = info.get("socials") if isinstance(info.get("socials"), list) else []
    websites = info.get("websites") if isinstance(info.get("websites"), list) else []
    social_count = len(socials)
    has_socials = social_count > 0
    has_website = len(websites) > 0
    has_image = bool(info.get("imageUrl"))
    return PairSnapshot(
        mint=mint,
        pair_address=str(raw.get("pairAddress") or ""),
        dex_id=str(raw.get("dexId") or "solana"),
        symbol=str(base.get("symbol") or "TOKEN")[:20],
        name=str(base.get("name") or base.get("symbol") or "Solana Token")[:48],
        quote_mint=quote_mint,
        quote_symbol=str(quote.get("symbol") or "UNKNOWN")[:12],
        price_usd=_safe_float(raw.get("priceUsd")),
        market_cap=mc,
        liquidity_usd=_safe_float(liq.get("usd")),
        vol_m5=_safe_float(vol.get("m5")),
        vol_h1=_safe_float(vol.get("h1")),
        vol_h24=_safe_float(vol.get("h24")),
        buys_m5=_safe_int(m5_tx.get("buys")),
        sells_m5=_safe_int(m5_tx.get("sells")),
        buys_h1=_safe_int(h1_tx.get("buys")),
        sells_h1=_safe_int(h1_tx.get("sells")),
        buys_h24=_safe_int(h24_tx.get("buys")),
        sells_h24=_safe_int(h24_tx.get("sells")),
        price_change_m5=_safe_float(pc.get("m5")),
        price_change_h1=_safe_float(pc.get("h1")),
        price_change_h24=_safe_float(pc.get("h24")),
        pair_created_at_ms=_safe_int(raw.get("pairCreatedAt")),
        feed_sources=feed_sources,
        url=str(raw.get("url") or f"https://dexscreener.com/solana/{mint}"),
        vol_h6=_safe_float(vol.get("h6")),
        price_change_h6=_safe_float(pc.get("h6")),
        buys_h6=_safe_int(h6_tx.get("buys")),
        sells_h6=_safe_int(h6_tx.get("sells")),
        pool_count=1,
        is_boosted=active_boosts > 0,
        has_socials=has_socials,
        social_count=social_count,
        has_website=has_website,
        has_image=has_image,
    )


BONDING_CURVE_DEX_IDS: frozenset[str] = frozenset(
    {"meteoradbc", "pumpfun", "moonshot", "boop"}
)


def _needs_latest_dex_fallback(pair: Optional[PairSnapshot]) -> bool:
    """
    Deteksi pair bermasalah atau terpotong (truncated) dari endpoint /tokens/v1/solana/:
      1) Pair kosong / LP < $5K / masih bonding-curve (mis. lulusan Meteora DBC -> DAMM-v2 seperti $FAUCET).
      2) v5.8 Multi-Pool Truncation: endpoint v1 hanya mengembalikan 1 pair pada koin aktif
         (Vol1h >= $150K, atau MC >= $120K & Vol1h >= $45K) padahal punya pool tambahan Meteora/Raydium (seperti $INFINITE).
    """
    if pair is None:
        return True
    if pair.liquidity_usd < 5_000.0 or pair.dex_id.strip().lower() in BONDING_CURVE_DEX_IDS:
        return True
    return pair.pool_count <= 1 and (
        pair.vol_h1 >= 150_000.0
        or (pair.market_cap >= 120_000.0 and pair.vol_h1 >= 45_000.0)
    )


def _merge_raw_pairs(
    primary: list[dict[str, Any]], extra: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Gabungkan daftar raw pair DexScreener tanpa duplikasi pairAddress."""
    merged: list[dict[str, Any]] = []
    seen_addrs: set[str] = set()
    for raw in list(primary) + list(extra):
        if not isinstance(raw, dict):
            continue
        paddr = str(raw.get("pairAddress") or "").strip()
        if paddr:
            if paddr in seen_addrs:
                continue
            seen_addrs.add(paddr)
        merged.append(raw)
    return merged


def pick_best_solana_pair(
    pairs: list[dict[str, Any]], mint: str, feed_sources: tuple[str, ...] = ()
) -> Optional[PairSnapshot]:
    from dataclasses import replace

    candidates: list[PairSnapshot] = []
    seen_addrs: set[str] = set()
    for raw in pairs:
        snap = parse_dexscreener_pair(raw, feed_sources=feed_sources)
        if not snap or snap.mint != mint:
            continue
        if snap.pair_address:
            if snap.pair_address in seen_addrs:
                continue
            seen_addrs.add(snap.pair_address)
        candidates.append(snap)
    if not candidates:
        return None
    # Hitung jumlah pool DEX aktif >= $2K likuiditas (sinyal Smart LP / multi-pool seperti mihao, STONK, $Zero, $FAUCET)
    active_pool_count = max(
        1,
        sum(
            1
            for c in candidates
            if c.liquidity_usd >= 2_000.0 and c.quote_mint in VERIFIED_HARD_QUOTE_MINTS
        ),
    )
    any_boosted = any(c.is_boosted for c in candidates)
    any_socials = any(c.has_socials for c in candidates)
    max_social_count = max(c.social_count for c in candidates)
    any_website = any(c.has_website for c in candidates)
    any_image = any(c.has_image for c in candidates)
    # Prioritaskan pair dengan hard-quote terverifikasi, bukan bonding-curve mati, lalu likuiditas terbesar
    candidates.sort(
        key=lambda p: (
            1 if p.quote_mint in VERIFIED_HARD_QUOTE_MINTS else 0,
            0 if p.dex_id.strip().lower() in BONDING_CURVE_DEX_IDS else 1,
            p.liquidity_usd,
            p.vol_h1,
        ),
        reverse=True,
    )
    return replace(
        candidates[0],
        pool_count=active_pool_count,
        is_boosted=any_boosted,
        has_socials=any_socials,
        social_count=max_social_count,
        has_website=any_website,
        has_image=any_image,
    )


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    headers: Optional[dict[str, str]] = None,
    timeout: float = 4.5,
) -> Any:
    try:
        resp = await client.get(url, headers=headers or {}, timeout=timeout)
        if resp.status_code != 200:
            return None
        return resp.json()
    except Exception:
        return None


async def _get_json_multi(
    client: httpx.AsyncClient,
    base_urls: tuple[str, ...],
    path: str,
    api_key: str = "",
    timeout: float = 4.5,
) -> Any:
    """Coba beberapa base URL secara berurutan agar otomatis failover jika domain utama error/berubah."""
    for base in base_urls:
        headers = {"x-api-key": api_key} if (api_key and "lite-api.jup.ag" not in base) else {}
        data = await _get_json(
            client, f"{base.rstrip('/')}{path}", headers=headers, timeout=timeout
        )
        if data is not None:
            return data
    return None


async def fetch_live_sol_price_usd(
    client: httpx.AsyncClient,
    fallback_usd: float = 160.0,
    cfg: Optional[BotConfig] = None,
) -> float:
    """Ambil harga SOL/USD dinamis (mengganti harga hardcoded di versi lama)."""
    dex_bases = cfg.dexscreener_base_urls() if cfg is not None else ("https://api.dexscreener.com",)
    data = await _get_json_multi(client, dex_bases, f"/tokens/v1/solana/{SOL_MINT}")
    if isinstance(data, list):
        for pair in data:
            q = (pair.get("quoteToken") or {}).get("symbol", "")
            if q in {"USDC", "USDT"}:
                px = _safe_float(pair.get("priceUsd"))
                if 10.0 <= px <= 5000.0:
                    return px
    return fallback_usd


async def fetch_pair_for_mint(
    client: httpx.AsyncClient,
    mint: str,
    feed_sources: tuple[str, ...] = ("manual",),
    cfg: Optional[BotConfig] = None,
) -> Optional[PairSnapshot]:
    if not is_valid_solana_mint(mint):
        return None
    dex_bases = cfg.dexscreener_base_urls() if cfg is not None else ("https://api.dexscreener.com",)
    v1_data = await _get_json_multi(client, dex_bases, f"/tokens/v1/solana/{mint}")
    v1_pairs = v1_data if isinstance(v1_data, list) else []
    best = pick_best_solana_pair(v1_pairs, mint, feed_sources=feed_sources)

    # v5.7/v5.8 Fix: Endpoint /tokens/v1/solana/ sering gagal mengindeks pool lulusan Meteora DAMM-v2
    # atau memotong daftar pool tambahan (hanya mengembalikan 1 pair). Fallback otomatis ke /latest/dex/tokens/!
    if _needs_latest_dex_fallback(best):
        latest_data = await _get_json_multi(client, dex_bases, f"/latest/dex/tokens/{mint}")
        latest_pairs = (
            (latest_data.get("pairs") or [])
            if isinstance(latest_data, dict)
            else []
        )
        if latest_pairs:
            combined = _merge_raw_pairs(v1_pairs, latest_pairs)
            best_enriched = pick_best_solana_pair(
                combined, mint, feed_sources=feed_sources
            )
            if best_enriched is not None:
                return best_enriched
    return best


async def fetch_pairs_batch(
    client: httpx.AsyncClient,
    mints: list[str],
    sources_map: dict[str, set[str]],
    cfg: Optional[BotConfig] = None,
) -> dict[str, PairSnapshot]:
    results: dict[str, PairSnapshot] = {}
    clean_mints = list(
        dict.fromkeys(m for m in mints if is_valid_solana_mint(m) and m != SOL_MINT)
    )
    if not clean_mints:
        return results

    dex_bases = cfg.dexscreener_base_urls() if cfg is not None else ("https://api.dexscreener.com",)
    # v5.8 Fast Parallel Batch: tarik semua chunk /tokens/v1/solana/ secara paralel (maks 4 chunk x 25 mint)
    v1_chunks = [clean_mints[i : i + 25] for i in range(0, len(clean_mints), 25)]
    v1_responses = await asyncio.gather(
        *(
            _get_json_multi(client, dex_bases, f"/tokens/v1/solana/{','.join(chunk)}")
            for chunk in v1_chunks
        )
    )

    grouped: dict[str, list[dict[str, Any]]] = {}
    for data in v1_responses:
        if isinstance(data, list):
            for raw in data:
                addr = str((raw.get("baseToken") or {}).get("address") or "").strip()
                if addr:
                    grouped.setdefault(addr, []).append(raw)

    needs_latest_meta: list[tuple[int, float, str]] = []
    for m in clean_mints:
        best = pick_best_solana_pair(
            grouped.get(m, []),
            m,
            feed_sources=tuple(sorted(sources_map.get(m, set()))),
        )
        if best:
            results[m] = best
        if _needs_latest_dex_fallback(best):
            # Prioritaskan missing/low-LP/bonding-curve (tier 2) lalu multi-pool truncation aktif (tier 1)
            is_missing_or_curve = (
                best is None
                or best.liquidity_usd < 5_000.0
                or best.dex_id.strip().lower() in BONDING_CURVE_DEX_IDS
            )
            priority_tier = 2 if is_missing_or_curve else 1
            vol_h1 = best.vol_h1 if best is not None else 0.0
            needs_latest_meta.append((priority_tier, vol_h1, m))

    # v5.8 Fast Parallel Enrichment: 1–2 panggilan paralel /latest/dex/tokens/ (maks 50 mint prioritas)
    # untuk memperbaiki pool lulusan Meteora DAMM-v2 & multi-pool yang terpotong oleh endpoint v1!
    if needs_latest_meta:
        needs_latest_meta.sort(key=lambda item: (item[0], item[1]), reverse=True)
        needs_latest = [item[2] for item in needs_latest_meta[:50]]
        latest_chunks = [
            needs_latest[i : i + 25] for i in range(0, len(needs_latest), 25)
        ]
        latest_responses = await asyncio.gather(
            *(
                _get_json_multi(client, dex_bases, f"/latest/dex/tokens/{','.join(chunk)}")
                for chunk in latest_chunks
            )
        )
        target_set = set(needs_latest)
        extra_grouped: dict[str, list[dict[str, Any]]] = {}
        for latest_payload in latest_responses:
            latest_pairs = (
                (latest_payload.get("pairs") or [])
                if isinstance(latest_payload, dict)
                else []
            )
            for raw in latest_pairs:
                addr = str((raw.get("baseToken") or {}).get("address") or "").strip()
                if addr in target_set:
                    extra_grouped.setdefault(addr, []).append(raw)

        for m in needs_latest:
            if m not in extra_grouped:
                continue
            merged = _merge_raw_pairs(grouped.get(m, []), extra_grouped[m])
            enriched = pick_best_solana_pair(
                merged,
                m,
                feed_sources=tuple(sorted(sources_map.get(m, set()))),
            )
            if enriched:
                results[m] = enriched
    return results


async def _fetch_gecko_staggered(
    client: httpx.AsyncClient,
    gt_bases: tuple[str, ...] = ("https://api.geckoterminal.com",),
) -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    """Tarik GeckoTerminal new_pools, 5m (p1 & p2), 1h (p1 & p2), 6h & 24h berurutan (jeda 0.35s) dengan multi-host failover."""
    gt_new = await _get_json_multi(
        client,
        gt_bases,
        "/api/v2/networks/solana/new_pools?page=1",
    )
    await asyncio.sleep(0.35)
    gt_5m = await _get_json_multi(
        client,
        gt_bases,
        "/api/v2/networks/solana/trending_pools?duration=5m&page=1",
    )
    await asyncio.sleep(0.35)
    gt_5m_p2 = await _get_json_multi(
        client,
        gt_bases,
        "/api/v2/networks/solana/trending_pools?duration=5m&page=2",
    )
    await asyncio.sleep(0.35)
    gt_1h = await _get_json_multi(
        client,
        gt_bases,
        "/api/v2/networks/solana/trending_pools?duration=1h&page=1",
    )
    await asyncio.sleep(0.35)
    gt_1h_p2 = await _get_json_multi(
        client,
        gt_bases,
        "/api/v2/networks/solana/trending_pools?duration=1h&page=2",
    )
    await asyncio.sleep(0.35)
    gt_6h = await _get_json_multi(
        client,
        gt_bases,
        "/api/v2/networks/solana/trending_pools?duration=6h&page=1",
    )
    await asyncio.sleep(0.35)
    gt_24h = await _get_json_multi(
        client,
        gt_bases,
        "/api/v2/networks/solana/trending_pools?duration=24h&page=1",
    )
    return gt_new, gt_5m, gt_5m_p2, gt_1h, gt_1h_p2, gt_6h, gt_24h


async def discover_solana_candidates(
    client: httpx.AsyncClient,
    max_candidates: int = 100,
    watchlist_mints: Optional[list[str]] = None,
    cfg: Optional[BotConfig] = None,
    incubator_mints: Optional[list[str]] = None,
) -> tuple[list[PairSnapshot], list[str]]:
    """
    Kumpulkan kandidat 100% ORGANIK (v7.0 Graduation Incubator + 17 Feed):
      - Watchlist Auto-Rescan (WAIT_DIP lolos L1, 2 jam) & Graduation Incubator (lulusan DEX 0–8 jam)
      - GeckoTerminal 5m (p1 & p2), 1h (p1 & p2), 6h, 24h
      - DexScreener PumpSwap, Meteora, Raydium, Etchy/WBTC, CTO, Token Profiles
      - Jupiter Recent Graduations, Organic 5m/1h & Trending 5m/24h (multi-host failover otomatis)
    """
    dex_bases = cfg.dexscreener_base_urls() if cfg is not None else ("https://api.dexscreener.com",)
    gt_bases = cfg.geckoterminal_base_urls() if cfg is not None else ("https://api.geckoterminal.com",)
    jup_bases = cfg.jupiter_base_urls() if cfg is not None else ("https://lite-api.jup.ag", "https://api.jup.ag")
    jup_key = cfg.jupiter_api_key if cfg is not None else ""

    feed_specs: list[tuple[str, tuple[str, ...], str, str]] = [
        ("dex_pumpswap", dex_bases, "/latest/dex/search?q=pumpswap", ""),
        ("dex_meteora", dex_bases, "/latest/dex/search?q=meteora", ""),
        ("dex_raydium", dex_bases, "/latest/dex/search?q=raydium", ""),
        ("dex_etch", dex_bases, "/latest/dex/search?q=ETCH", ""),
        ("dex_community_takeovers", dex_bases, "/community-takeovers/latest/v1", ""),
        ("dex_token_profiles", dex_bases, "/token-profiles/latest/v1", ""),
        ("jup_recent_grad", jup_bases, "/tokens/v2/recent", jup_key),
        ("jup_organic_5m", jup_bases, "/tokens/v2/toporganicscore/5m?limit=50", jup_key),
        ("jup_trending_5m", jup_bases, "/tokens/v2/toptrending/5m?limit=50", jup_key),
        ("jup_toptraded_5m", jup_bases, "/tokens/v2/toptraded/5m?limit=50", jup_key),
        ("jup_organic_1h", jup_bases, "/tokens/v2/toporganicscore/1h?limit=50", jup_key),
        ("jup_organic_6h", jup_bases, "/tokens/v2/toporganicscore/6h?limit=50", jup_key),
        ("jup_trending_24h", jup_bases, "/tokens/v2/toptrending/24h?limit=50", jup_key),
    ]

    dex_keys = [spec[0] for spec in feed_specs]
    gecko_task = _fetch_gecko_staggered(client, gt_bases=gt_bases)
    dex_tasks = [
        _get_json_multi(client, bases, path, api_key=api_key)
        for _, bases, path, api_key in feed_specs
    ]
    gathered = await asyncio.gather(gecko_task, *dex_tasks)
    gt_new, gt_5m, gt_5m_p2, gt_1h, gt_1h_p2, gt_6h, gt_24h = gathered[0]
    dex_responses = gathered[1:]

    sources_map: dict[str, set[str]] = {}
    notes: list[str] = []

    def add_mint(mint: str, source: str) -> None:
        m = mint.strip()
        if is_valid_solana_mint(m) and m not in VERIFIED_HARD_QUOTE_MINTS:
            sources_map.setdefault(m, set()).add(source)

    if watchlist_mints:
        wl_added = 0
        for wm in watchlist_mints[:15]:
            before = len(sources_map)
            add_mint(wm, "watchlist_rescan")
            if len(sources_map) > before or (wm.strip() in sources_map and "watchlist_rescan" in sources_map[wm.strip()]):
                wl_added += 1
        notes.append(f"watchlist_rescan:{wl_added}")

    if incubator_mints:
        inc_added = 0
        for im in incubator_mints[:35]:
            before = len(sources_map)
            add_mint(im, "incubator_rescan")
            if len(sources_map) > before or (im.strip() in sources_map and "incubator_rescan" in sources_map[im.strip()]):
                inc_added += 1
        notes.append(f"incubator_rescan:{inc_added}")

    for key, payload in (
        ("gecko_new_pools", gt_new),
        ("gecko_trending_5m", gt_5m),
        ("gecko_trending_5m_p2", gt_5m_p2),
        ("gecko_trending_1h", gt_1h),
        ("gecko_trending_1h_p2", gt_1h_p2),
        ("gecko_trending_6h", gt_6h),
        ("gecko_trending_24h", gt_24h),
    ):
        before = sum(1 for s in sources_map.values() if key in s)
        if isinstance(payload, dict):
            for item in payload.get("data") or []:
                rel = (item.get("relationships") or {}).get("base_token") or {}
                tid = str((rel.get("data") or {}).get("id") or "")
                if tid.startswith("solana_"):
                    add_mint(tid.replace("solana_", "", 1), key)
        after = sum(1 for s in sources_map.values() if key in s)
        notes.append(f"{key}:{after - before}")

    for key, payload in zip(dex_keys, dex_responses):
        before = sum(1 for s in sources_map.values() if key in s)
        if key in {"dex_pumpswap", "dex_meteora", "dex_raydium"} and isinstance(payload, dict):
            for p in payload.get("pairs") or []:
                if str(p.get("chainId") or "").lower() == "solana":
                    add_mint(str((p.get("baseToken") or {}).get("address") or ""), key)
        elif key == "dex_etch" and isinstance(payload, dict):
            for p in payload.get("pairs") or []:
                if str(p.get("chainId") or "").lower() != "solana":
                    continue
                dex_id_str = str(p.get("dexId") or "").strip().lower()
                q_addr = str((p.get("quoteToken") or {}).get("address") or "").strip()
                liq_val = _safe_float((p.get("liquidity") or {}).get("usd"))
                if (
                    dex_id_str not in BONDING_CURVE_DEX_IDS
                    and q_addr in VERIFIED_HARD_QUOTE_MINTS
                    and liq_val >= 7_000.0
                ):
                    add_mint(str((p.get("baseToken") or {}).get("address") or ""), key)
        elif key in {"dex_community_takeovers", "dex_token_profiles"} and isinstance(payload, list):
            sol_seen = 0
            for item in payload:
                if str(item.get("chainId") or "").lower() == "solana":
                    add_mint(str(item.get("tokenAddress") or ""), key)
                    sol_seen += 1
                    if sol_seen >= 20:
                        break
        elif key == "jup_recent_grad" and isinstance(payload, list):
            jup_recent_added = 0
            for item in payload:
                if not isinstance(item, dict):
                    continue
                mc_val = _safe_float(item.get("mcap"))
                liq_val = _safe_float(item.get("liquidity"))
                is_grad = bool(item.get("graduatedPool")) or liq_val >= 6_500.0
                if is_grad and 8_500.0 <= mc_val <= 1_500_000.0:
                    add_mint(str(item.get("id") or ""), key)
                    jup_recent_added += 1
                    if jup_recent_added >= 20:
                        break
        elif key in {"jup_organic_5m", "jup_trending_5m", "jup_toptraded_5m", "jup_organic_1h", "jup_organic_6h", "jup_trending_24h"} and isinstance(payload, list):
            jup_added = 0
            for item in payload:
                if not isinstance(item, dict):
                    continue
                mc_val = _safe_float(item.get("mcap"))
                liq_val = _safe_float(item.get("liquidity"))
                is_grad = bool(item.get("graduatedPool")) or liq_val >= 7_000.0
                if is_grad and 18_000.0 <= mc_val <= 150_000_000.0:
                    add_mint(str(item.get("id") or ""), key)
                    jup_added += 1
                    if jup_added >= 25:
                        break
        after = sum(1 for s in sources_map.values() if key in s)
        notes.append(f"{key}:{after - before}")

    # Prioritaskan Watchlist & Graduation Incubator + multi-feed ORGANIK + Jupiter 5m/1h/6h organik/recent/traded
    def _mint_priority(m: str) -> tuple[int, int, int]:
        srcs = sources_map[m]
        wl_bonus = 1 if ("watchlist_rescan" in srcs or "incubator_rescan" in srcs) else 0
        organic_cnt = sum(1 for s in srcs if s in ORGANIC_FEED_SOURCES)
        primary_early_bonus = (
            1
            if (
                "jup_recent_grad" in srcs
                or "jup_organic_5m" in srcs
                or "jup_trending_5m" in srcs
                or "jup_toptraded_5m" in srcs
                or "jup_organic_1h" in srcs
                or "jup_organic_6h" in srcs
                or "jup_trending_24h" in srcs
                or "gecko_new_pools" in srcs
                or "gecko_trending_5m" in srcs
                or "gecko_trending_1h" in srcs
                or "dex_token_profiles" in srcs
                or "dex_community_takeovers" in srcs
            )
            else 0
        )
        return (wl_bonus, organic_cnt + primary_early_bonus, len(srcs))

    ranked_mints = sorted(sources_map.keys(), key=_mint_priority, reverse=True)[
        :max_candidates
    ]

    batch = await fetch_pairs_batch(client, ranked_mints, sources_map, cfg=cfg)
    pairs = list(batch.values())
    pairs.sort(
        key=lambda p: (
            1 if ("watchlist_rescan" in p.feed_sources or "incubator_rescan" in p.feed_sources) else 0,
            0 if p.is_boosted else 1,
            1 if (p.has_socials or p.has_website) else 0,
            sum(1 for s in p.feed_sources if s in ORGANIC_FEED_SOURCES),
            p.vol_m5,
            p.vol_h1,
        ),
        reverse=True,
    )
    return pairs, notes


async def check_api_endpoints_health(
    client: httpx.AsyncClient, cfg: BotConfig
) -> dict[str, dict[str, Any]]:
    """
    Diagnostik kesehatan endpoint API eksternal secara paralel (~2–3 detik):
    mendeteksi secara instan jika ada API yang down, timeout, atau berubah alamat domain,
    sekaligus menampilkan nama Environment Variable Vercel untuk override tanpa edit kode.
    """
    async def _probe_get(
        base_urls: tuple[str, ...],
        path: str,
        env_var: str,
        api_key: str = "",
    ) -> dict[str, Any]:
        last_status = "UNREACHABLE"
        for base in base_urls:
            headers = {"x-api-key": api_key} if (api_key and "lite-api.jup.ag" not in base) else {}
            try:
                resp = await client.get(f"{base.rstrip('/')}{path}", headers=headers, timeout=3.0)
                if resp.status_code == 200:
                    return {
                        "ok": True,
                        "status": "OK",
                        "active_url": base,
                        "env_override": env_var,
                    }
                last_status = f"HTTP_{resp.status_code}"
            except Exception:
                last_status = "TIMEOUT_OR_DNS"
        return {
            "ok": False,
            "status": last_status,
            "active_url": base_urls[0] if base_urls else "",
            "env_override": env_var,
        }

    async def _probe_rpc(rpc_urls: tuple[str, ...]) -> dict[str, Any]:
        last_status = "UNREACHABLE"
        payload = {"jsonrpc": "2.0", "id": 1, "method": "getHealth"}
        for url in rpc_urls:
            try:
                resp = await client.post(url, json=payload, timeout=3.0)
                if resp.status_code == 200:
                    return {
                        "ok": True,
                        "status": "OK",
                        "active_url": url,
                        "env_override": "SOLANA_RPC_URL",
                    }
                last_status = f"HTTP_{resp.status_code}"
            except Exception:
                last_status = "TIMEOUT_OR_DNS"
        return {
            "ok": False,
            "status": last_status,
            "active_url": rpc_urls[0] if rpc_urls else "",
            "env_override": "SOLANA_RPC_URL",
        }

    dex_r, gt_r, rc_r, jup_r, rpc_r = await asyncio.gather(
        _probe_get(cfg.dexscreener_base_urls(), f"/tokens/v1/solana/{SOL_MINT}", "DEXSCREENER_API_BASE_URL"),
        _probe_get(
            cfg.geckoterminal_base_urls(),
            "/api/v2/networks/solana/trending_pools?duration=5m&page=1",
            "GECKOTERMINAL_API_BASE_URL",
        ),
        _probe_get(cfg.rugcheck_base_urls(), f"/v1/tokens/{SOL_MINT}/report/summary", "RUGCHECK_API_BASE_URL"),
        _probe_get(
            cfg.jupiter_base_urls(),
            f"/tokens/v2/search?query={SOL_MINT}",
            "JUPITER_API_BASE_URL",
            api_key=cfg.jupiter_api_key,
        ),
        _probe_rpc(cfg.solana_rpc_urls()),
    )
    return {
        "dexscreener": dex_r,
        "geckoterminal": gt_r,
        "rugcheck": rc_r,
        "jupiter": jup_r,
        "solana_rpc": rpc_r,
    }
