"""Pengirim Alert & Command Handler Telegram (HTML-safe, non-blocking)."""

from __future__ import annotations

import html
import logging
from typing import Optional
import httpx

from .config import BotConfig, SOL_MINT
from .models import AuditResult, TrackedPosition

logger = logging.getLogger(__name__)


def _esc(val: object) -> str:
    return html.escape(str(val or ""))


def format_early_microcap_alert(audit: AuditResult) -> str:
    """Format Alert JALUR 1 — Early Micro-Cap ($25K–$850K · Target Ratusan Persen)."""
    p = audit.pair
    at = audit.anti_top
    ex = audit.execution
    sec = audit.security
    st = audit.structure
    plan = audit.trade_plan

    age_days = at.age_minutes / 1440.0
    age_label = f"{age_days:.1f} hari" if age_days >= 1.0 else (f"{at.age_minutes / 60.0:.1f} jam" if at.age_minutes >= 60.0 else f"{at.age_minutes:.0f} menit")
    total_pools = max(int(p.pool_count or 1), int(sec.active_markets_count or 1))
    if st is not None and st.regime == "BULLISH_CONSOLIDATION_BREAKOUT":
        title_line = f"🟢 <b>[JALUR 1 · DAILY BREAKOUT] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"
    elif at.is_high_vel_base:
        title_line = f"🟢 <b>[JALUR 1 · HIGH-VEL BASE] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"
    elif at.is_post_dip_reclaim:
        title_line = f"🟢 <b>[JALUR 1 · POST-DIP RECLAIM] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"
    elif at.is_second_wave_grind:
        title_line = f"🟢 <b>[JALUR 1 · SECOND-WAVE GRIND] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"
    elif at.is_corridor_d_viral_base:
        title_line = f"🟢 <b>[JALUR 1 · VIRAL BASE D] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"
    elif at.is_hyper_viral_fasttrack:
        title_line = f"🟢 <b>[JALUR 1 · EARLY FAST-TRACK 6–9m] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"
    elif st is not None and st.regime == "PULLBACK_RECLAIM" and at.is_viral_velocity:
        title_line = f"🟢 <b>[JALUR 1 · VIRAL PULLBACK RECLAIM] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"
    elif at.is_sleeper_revival:
        title_line = f"🟢 <b>[JALUR 1 · SLEEPER REVIVAL] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"
    elif at.is_steady_organic_climber:
        title_line = f"🟢 <b>[JALUR 1 · STEADY CLIMBER] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"
    else:
        title_line = f"🟢 <b>[JALUR 1 · EARLY MICRO-CAP] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)"

    if st is not None and st.regime == "BULLISH_CONSOLIDATION_BREAKOUT":
        chart_line = (
            f"• Chart 1h (Akumulasi): Box <b>{st.base_range_pct:.0f}%</b> · Posisi <b>{st.range_position_pct:.0f}%</b> · "
            f"GreenVol <b>{st.green_vol_share_pct:.0f}%</b> · Wick <code>{st.upper_wick_pct:.0f}%</code> · Ekspansi <b>{st.vol_expansion_ratio:.1f}x</b>"
        )
    elif st is not None and st.ohlcv_verified:
        chart_line = (
            f"• Chart 5m ({_esc(st.regime)}): VWAP <b>{st.vwap_deviation_pct:+.1f}%</b> · "
            f"DD Peak <code>-{st.drawdown_from_peak_pct:.1f}%</code> · Wick <code>{st.upper_wick_pct:.0f}%</code> · GreenVol4 <b>{st.green_vol_last4_pct:.0f}%</b>"
        )
    else:
        chart_line = f"• Orderflow: 5m Accel <b>{at.vol_m5_accel_ratio:.2f}x</b> · 6h Buy <b>{at.buy_ratio_6h_pct:.0f}%</b>"

    boost_label = "Tanpa Paid Boost (Organik)" if not p.is_boosted else "Ada Paid Boost"
    pool_label = f"{total_pools} pool aktif (Smart LP)" if total_pools >= 2 else "1 pool utama"
    comm_parts = []
    if p.has_socials:
        comm_parts.append(f"Socials({p.social_count})")
    if p.has_website:
        comm_parts.append("Web")
    comm_label = " + ".join(comm_parts) if comm_parts else "Anonim"

    lines = [
        title_line,
        "🏷️ <i>Jalur 1: Koin Micro-Cap Awal ($25K–$850K) · Potensi Multi-X + Disciplined TP</i>",
        f"Nama: {_esc(p.name)} | DEX: <code>{_esc(p.dex_id)}</code> | Quote: <b>{_esc(sec.hard_quote_symbol)}</b> | Usia: <b>{age_label}</b>",
        f"Mint: <code>{_esc(p.mint)}</code>",
        "",
        "<b>🔥 5 Bukti Bahan Bakar Kenaikan (v5 Winner-DNA):</b>",
        f"1. Densitas Holder: <b>{sec.total_holders:,} dompet</b> (<b>${sec.mc_per_holder_usd:,.0f}/holder</b> · {sec.holders_per_min:.1f}/m)",
        f"2. Arus Modal: Vol5m <b>${p.vol_m5:,.0f}</b> (${at.avg_ticket_5m_usd:.0f}/tx) · Vol1h <b>${p.vol_h1:,.0f}</b> (<b>{at.turnover_h1_ratio:.2f}x</b> MC)"
        + (" · 🐋 <b>Whale Absorption</b>" if at.whale_absorption else ""),
        f"3. Anti-Freefall Chart: {chart_line[2:]}",
        f"4. Likuiditas & Smart LP: <b>${at.liq_usd:,.0f}</b> ({at.liq_mc_ratio_pct:.0f}% MC) · <b>{pool_label}</b>",
        f"5. Komunitas & Supply: <b>{comm_label}</b> · <b>{boost_label}</b> · Dev <code>{sec.dev_pct}%</code> · Top1 <code>{sec.top1_pct}%</code> · Top10 <code>{sec.top10_pct}%</code>",
        "",
        f"• Spot MC: <b>${at.spot_mc:,.0f}</b> → Proyeksi (+delay): <b>${at.projected_entry_mc:,.0f}</b>",
        f"• Koridor: {_esc(at.corridor_label)} (Headroom <b>+{at.net_headroom_pct:.1f}%</b>)",
        f"• 5m / 1h / 6h / 24h: <code>{at.p_m5:+.1f}%</code> / <code>{at.p_h1:+.1f}%</code> / <code>{at.p_h6:+.1f}%</code> / <code>{at.p_h24:+.1f}%</code>",
        f"• Buy 5m/1h/6h: <code>{at.buy_ratio_5m_pct:.0f}%/{at.buy_ratio_1h_pct:.0f}%/{at.buy_ratio_6h_pct:.0f}%</code> | Jupiter: 0.1S <code>-{ex.round_trip_loss_01_sol_pct}%</code> · 1.0S <code>-{ex.depth_loss_1_sol_pct}%</code>",
    ]
    rm_parts: list[str] = []
    if sec.net_dollar_inflow_5m_usd is not None and sec.buy_vol_share_5m_pct is not None:
        rm_parts.append(f"Net Inflow 5m <b>${sec.net_dollar_inflow_5m_usd:+,.0f}</b> (BuyVol <b>{sec.buy_vol_share_5m_pct:.0f}%</b>)")
    if sec.organic_score is not None:
        rm_parts.append(f"OrgScore <b>{sec.organic_score:.0f}</b>")
    if sec.holder_change_5m_pct is not None:
        rm_parts.append(f"HΔ5m <code>{sec.holder_change_5m_pct:+.1f}%</code>")
    if sec.holder_change_1h_pct is not None:
        rm_parts.append(f"HΔ1h <code>{sec.holder_change_1h_pct:+.1f}%</code>")
    if sec.sell_to_buy_ticket_ratio_5m is not None:
        rm_parts.append(f"Sell/BuyClip <code>{sec.sell_to_buy_ticket_ratio_5m:.2f}x</code>")
    if sec.syndicate_shield_verified:
        rm_parts.append("🛡️ <b>Anti-Sindikat OK</b>")
    if rm_parts:
        lines.append(f"• Real Money &amp; Retensi (v8.0): {' · '.join(rm_parts)}")
    if plan:
        lines.extend(
            [
                "",
                "<b>Rencana Disiplin Modal (Jalur 1 — Micro-Cap):</b>",
                f"• Batas Atas Entry: <b>&lt;= ${plan.max_safe_entry_mc:,.0f}</b> (jangan kejar di atas ini)",
                f"• Hard Stop-Loss: <b>${plan.hard_stop_mc:,.0f} (-{plan.hard_stop_pct:.0f}%)</b>",
                f"• TP1 (Jual 50% + BE): <b>${plan.tp1_mc:,.0f} (+{plan.tp1_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp1}x]",
                f"• TP2 (Jual 30% + Trail): <b>${plan.tp2_mc:,.0f} (+{plan.tp2_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp2}x]",
            ]
        )
    lines.append(
        f'\n<a href="https://jup.ag/swap/{SOL_MINT}-{p.mint}">Jupiter</a> · '
        f'<a href="https://dexscreener.com/solana/{p.mint}">DexScreener</a> · '
        f'<a href="https://rugcheck.xyz/tokens/{p.mint}">RugCheck</a>'
    )
    return "\n".join(lines)


def format_veteran_swing_alert(audit: AuditResult) -> str:
    """Format Alert JALUR 2 — Veteran Swing ($850K–$10M, Usia >= 7 Hari · Keluar-Masuk Cepat +18%..+35%)."""
    p = audit.pair
    at = audit.anti_top
    ex = audit.execution
    sec = audit.security
    st = audit.structure
    plan = audit.trade_plan

    age_days = at.age_minutes / 1440.0
    setup_label = (
        "PULLBACK RECLAIM"
        if (st is not None and st.regime == "PULLBACK_RECLAIM")
        else "BASE BREAKOUT"
    )
    chart_detail = (
        f"Box <b>{st.base_range_pct:.0f}%</b> · DD Peak <code>-{st.drawdown_from_peak_pct:.1f}%</code> · "
        f"GreenVol <b>{st.green_vol_share_pct:.0f}%</b> · Vol <b>{st.vol_expansion_ratio:.1f}x</b>"
        if st is not None and st.ohlcv_verified
        else f"1h <code>{at.p_h1:+.1f}%</code> · 6h <code>{at.p_h6:+.1f}%</code> · 24h <code>{at.p_h24:+.1f}%</code>"
    )
    lp_lock_txt = f"{sec.lp_locked_pct:.0f}% Lock" if sec.lp_locked_pct is not None else "LP Tebal"

    lines = [
        f"🔵 <b>[JALUR 2 · VETERAN SWING +18%..+35%] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)",
        "⚡ <b>MODE KELUAR-MASUK CEPAT</b> — <i>Koin mapan (&gt;=7 hari), ambil cuan puluhan persen lalu keluar! BUKAN hold 10x.</i>",
        f"Setup: <b>{setup_label}</b> | Nama: {_esc(p.name)} | Usia: <b>{age_days:.0f} hari</b> | DEX: <code>{_esc(p.dex_id)}</code>",
        f"Mint: <code>{_esc(p.mint)}</code>",
        "",
        "<b>🧭 4 Pilar Veteran Swing (Mid-Cap Likuid):</b>",
        f"1. Struktur 1h: {chart_detail}",
        f"2. Arus Swing: Vol5m <b>${p.vol_m5:,.0f}</b> (${at.avg_ticket_5m_usd:.0f}/tx) · Vol1h <b>${p.vol_h1:,.0f}</b> · Buy 5m/1h/6h <code>{at.buy_ratio_5m_pct:.0f}%/{at.buy_ratio_1h_pct:.0f}%/{at.buy_ratio_6h_pct:.0f}%</code>",
        f"3. Likuiditas & Eksekusi: LP <b>${at.liq_usd:,.0f}</b> ({at.liq_mc_ratio_pct:.1f}% MC · {lp_lock_txt}) · Jupiter 0.1S <code>-{ex.round_trip_loss_01_sol_pct}%</code> · 1S <code>-{ex.depth_loss_1_sol_pct}%</code>",
        f"4. Kebersihan Veteran: <b>{sec.total_holders:,} holder</b> (${sec.mc_per_holder_usd:,.0f}/H) · Dev <code>{sec.dev_pct}%</code> · Top1 <code>{sec.top1_pct}%</code> · Top10 <code>{sec.top10_pct}%</code> · RC <code>{sec.rugcheck_score}</code>",
        "",
        f"• Spot MC: <b>${at.spot_mc:,.0f}</b> → Proyeksi: <b>${at.projected_entry_mc:,.0f}</b>",
        f"• Pergerakan 5m / 1h / 6h / 24h: <code>{at.p_m5:+.1f}%</code> / <code>{at.p_h1:+.1f}%</code> / <code>{at.p_h6:+.1f}%</code> / <code>{at.p_h24:+.1f}%</code>",
    ]
    if plan:
        lines.extend(
            [
                "",
                "<b>🎯 Rencana Swing Cepat (Wajib Disiplin Keluar-Masuk):</b>",
                f"• Batas Atas Entry: <b>&lt;= ${plan.max_safe_entry_mc:,.0f}</b> (maks +4% dari spot, jangan FOMO)",
                f"• Hard Stop-Loss Ketat: <b>${plan.hard_stop_mc:,.0f} (-{plan.hard_stop_pct:.0f}%)</b>",
                f"• TP1 (Ambil 60% &amp; Geser SL ke BE): <b>${plan.tp1_mc:,.0f} (+{plan.tp1_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp1}x]",
                f"• TP2 (Tutup Sisa 40%): <b>${plan.tp2_mc:,.0f} (+{plan.tp2_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp2}x]",
            ]
        )
    lines.append(
        f'\n<a href="https://jup.ag/swap/{SOL_MINT}-{p.mint}">Jupiter</a> · '
        f'<a href="https://dexscreener.com/solana/{p.mint}">DexScreener</a> · '
        f'<a href="https://rugcheck.xyz/tokens/{p.mint}">RugCheck</a>'
    )
    return "\n".join(lines)


def format_micro_scalp_alert(audit: AuditResult) -> str:
    """Format Alert JALUR 3 — Micro-Scalp Post-Migration ($20K–$42K → TP $70K · Jupiter Verified)."""
    p = audit.pair
    at = audit.anti_top
    ex = audit.execution
    sec = audit.security
    st = audit.structure
    plan = audit.trade_plan

    age_label = (
        f"{at.age_minutes / 60.0:.1f} jam"
        if at.age_minutes >= 60.0
        else f"{at.age_minutes:.0f} menit"
    )
    chart_detail = (
        f"{_esc(st.regime)} · VWAP <b>{st.vwap_deviation_pct:+.1f}%</b> · "
        f"Wick <code>{st.upper_wick_pct:.0f}%</code> · GreenVol4 <b>{st.green_vol_last4_pct:.0f}%</b>"
        if st is not None and st.ohlcv_verified
        else f"5m Accel <b>{at.vol_m5_accel_ratio:.2f}x</b> · 1h <code>{at.p_h1:+.1f}%</code>"
    )
    lp_lock_txt = f"{sec.lp_locked_pct:.0f}% Lock" if sec.lp_locked_pct is not None else "LP Locked"

    reclaim_suffix = " · POST-DIP RECLAIM" if at.is_post_dip_reclaim else ""
    lines = [
        f"🟡 <b>[JALUR 3 · MICRO-SCALP{reclaim_suffix} $20K–$42K → TP $70K] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)",
        "🎯 <b>MODE SCALP BAWAH $42K → KELUAR $70K</b> — <i>Lulus DEX (bukan kurva mentah), bebas honeypot &amp; siap buy/sell di Jupiter!</i>",
        f"Nama: {_esc(p.name)} | DEX: <code>{_esc(p.dex_id)}</code> | Quote: <b>{_esc(sec.hard_quote_symbol)}</b> | Usia: <b>{age_label}</b>",
        f"Mint: <code>{_esc(p.mint)}</code>",
        "",
        "<b>🛡️ 4 Verifikasi Anti-Scam &amp; Rebound ($20K–$42K):</b>",
        f"1. Keamanan &amp; LP: <b>{lp_lock_txt}</b> · LP <b>${at.liq_usd:,.0f}</b> ({at.liq_mc_ratio_pct:.0f}% MC) · Dev <code>{sec.dev_pct}%</code> · RC <code>{sec.rugcheck_score}</code> · <b>Organik (0 Boost)</b>",
        f"2. Holder Padat: <b>{sec.total_holders:,} dompet</b> (<b>${sec.mc_per_holder_usd:,.0f}/H</b>) · Top1 <code>{sec.top1_pct}%</code> · Top10 <code>{sec.top10_pct}%</code>",
        f"3. Rebound Hijau: Vol5m <b>${p.vol_m5:,.0f}</b> (${at.avg_ticket_5m_usd:.0f}/tx) · Vol1h <b>${p.vol_h1:,.0f}</b> ({at.turnover_h1_ratio:.2f}x MC) · Buy 5m/1h <code>{at.buy_ratio_5m_pct:.0f}%/{at.buy_ratio_1h_pct:.0f}%</code>",
        f"4. Chart &amp; Jupiter Test: {chart_detail} | 0.1S <code>-{ex.round_trip_loss_01_sol_pct}%</code> · 1.0S <code>-{ex.depth_loss_1_sol_pct}%</code>",
        "",
        f"• Spot MC: <b>${at.spot_mc:,.0f}</b> → Proyeksi (+delay): <b>${at.projected_entry_mc:,.0f}</b>",
        f"• Pergerakan 5m / 1h / 6h: <code>{at.p_m5:+.1f}%</code> / <code>{at.p_h1:+.1f}%</code> / <code>{at.p_h6:+.1f}%</code>",
    ]
    rm_parts_m: list[str] = []
    if sec.net_dollar_inflow_5m_usd is not None and sec.buy_vol_share_5m_pct is not None:
        rm_parts_m.append(f"Net Inflow 5m <b>${sec.net_dollar_inflow_5m_usd:+,.0f}</b> (BuyVol <b>{sec.buy_vol_share_5m_pct:.0f}%</b>)")
    if sec.organic_score is not None:
        rm_parts_m.append(f"OrgScore <b>{sec.organic_score:.0f}</b>")
    if sec.holder_change_1h_pct is not None:
        rm_parts_m.append(f"HolderΔ1h <code>{sec.holder_change_1h_pct:+.1f}%</code>")
    if rm_parts_m:
        lines.append(f"• Real Money (Jup v2): {' · '.join(rm_parts_m)}")
    if plan:
        lines.extend(
            [
                "",
                "<b>⚡ Rencana Disiplin Micro-Scalp (Keluar Sebelum Tembok $100K):</b>",
                f"• Batas Atas Entry: <b>&lt;= ${plan.max_safe_entry_mc:,.0f}</b> (jangan kejar jika sudah di atas $44K)",
                f"• Hard Stop-Loss: <b>${plan.hard_stop_mc:,.0f} (-{plan.hard_stop_pct:.0f}%)</b>",
                f"• TP1 (Tarik Modal 50% + Geser SL ke BE): <b>${plan.tp1_mc:,.0f} (+{plan.tp1_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp1}x]",
                f"• TP2 (Keluar Bersih Zona $70K): <b>${plan.tp2_mc:,.0f} (+{plan.tp2_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp2}x]",
            ]
        )
    lines.append(
        f'\n<a href="https://jup.ag/swap/{SOL_MINT}-{p.mint}">Buy/Sell di Jupiter</a> · '
        f'<a href="https://dexscreener.com/solana/{p.mint}">DexScreener</a> · '
        f'<a href="https://rugcheck.xyz/tokens/{p.mint}">RugCheck</a>'
    )
    return "\n".join(lines)


def format_fresh_grad_alert(audit: AuditResult) -> str:
    """Format Alert JALUR 4 — Fresh-Grad Ignition ($20K–$42K · Usia 1–9m · 6-Factor Anti-Dump Shield → TP $70K)."""
    p = audit.pair
    at = audit.anti_top
    ex = audit.execution
    sec = audit.security
    st = audit.structure
    plan = audit.trade_plan

    turn5m = (p.vol_m5 / at.spot_mc) if at.spot_mc > 0 else 0.0
    chart_detail = (
        f"{_esc(st.regime)} · 1m VWAP <b>{st.vwap_deviation_pct:+.1f}%</b> · Wick <code>{st.upper_wick_pct:.0f}%</code> · GreenVol <b>{st.green_vol_share_pct:.0f}%</b>"
        if st is not None and st.ohlcv_verified
        else f"Dorongan 5m <b>{at.p_m5:+.1f}%</b> · Turn5m <b>{turn5m:.2f}x MC</b>"
    )
    lp_lock_txt = f"{sec.lp_locked_pct:.0f}% Lock" if sec.lp_locked_pct is not None else "LP Locked"
    dev_hist_txt = (
        f"Mints <code>{sec.dev_mints}</code> / Lulus <code>{sec.dev_migrations}</code>"
        if sec.dev_mints is not None
        else "Dev Terverifikasi"
    )
    org_txt = (
        f"OrgScore <b>{sec.organic_score:.0f}</b> · OrgBuy <code>{sec.num_organic_buyers_5m}/{sec.num_traders_5m}</code> · NetBuy <code>{sec.num_net_buyers_5m:+d}</code>"
        if sec.organic_score is not None and sec.num_net_buyers_5m is not None
        else f"Vol5m <b>${p.vol_m5:,.0f}</b> (${at.avg_ticket_5m_usd:.0f}/tx)"
    )
    wallet_txt = (
        f"Dompet Sehat <b>{sec.healthy_wallets_count}</b> · Burner <code>{sec.fresh_wallet_cluster_pct:.0f}%</code>"
        if sec.fresh_wallet_cluster_pct is not None and sec.healthy_wallets_count is not None
        else "RPC Pareto Bersih"
    )
    social_parts = []
    if p.social_count > 0:
        social_parts.append(f"{p.social_count} Sosial")
    if p.has_website:
        social_parts.append("Website")
    social_txt = " + ".join(social_parts) if social_parts else ("Profil Jup/DEX Aktif" if sec.social_dna_verified else "Terverifikasi")

    lines = [
        f"🟠 <b>[JALUR 4 · FRESH-GRAD IGNITION $20K–$42K → TP $70K] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)",
        "🚀 <b>BARU LULUS DEX (1–9 MENIT) · LOLOS 6-FAKTOR ANTI-DUMP</b> — <i>Bebas bundler/farmer/wash-bot, siap buy/sell di Jupiter!</i>",
        f"Nama: {_esc(p.name)} | DEX: <code>{_esc(p.dex_id)}</code> | Quote: <b>{_esc(sec.hard_quote_symbol)}</b> | Usia Pool: <b>{at.age_minutes:.0f} menit</b>",
        f"Mint: <code>{_esc(p.mint)}</code>",
        "",
        "<b>🛡️ 6-Faktor Anti-Dump Fresh-Grad (TERVERIFIKASI):</b>",
        f"1. Anti-Bundle/Insider: Bundle <code>{sec.bundle_insider_pct:.1f}%</code> · Top1 <code>{sec.top1_pct}%</code> · Top10 <code>{sec.top10_pct}%</code> · RC <code>{sec.rugcheck_score}</code>",
        f"2. Rekam Jejak Dev: Dev <code>{sec.dev_pct}%</code> · {dev_hist_txt} (Bebas Serial Farmer)",
        f"3. Pembeli Unik Bersih: {org_txt} · Vol5m <b>${p.vol_m5:,.0f}</b> (<b>{turn5m:.2f}x MC</b>)",
        f"4. Pola 1m Reclaim: {chart_detail} · Buy 5m/1h <code>{at.buy_ratio_5m_pct:.0f}%/{at.buy_ratio_1h_pct:.0f}%</code>",
        f"5. Kualitas Dompet &amp; LP: {wallet_txt} · <b>{sec.total_holders:,}H</b> (${sec.mc_per_holder_usd:,.0f}/H) · LP <b>${at.liq_usd:,.0f}</b> ({lp_lock_txt})",
        f"6. Sosial &amp; Eksekusi: <b>{social_txt}</b> · <b>0 Boost</b> · Jupiter 0.1S <code>-{ex.round_trip_loss_01_sol_pct}%</code> · 1.0S <code>-{ex.depth_loss_1_sol_pct}%</code>",
        "",
        f"• Spot MC: <b>${at.spot_mc:,.0f}</b> → Proyeksi (+delay): <b>${at.projected_entry_mc:,.0f}</b>",
        f"• Pergerakan 5m / 1h: <code>{at.p_m5:+.1f}%</code> / <code>{at.p_h1:+.1f}%</code>",
    ]
    if plan:
        lines.extend(
            [
                "",
                "<b>⚡ Rencana Disiplin Fresh-Grad (Target $60K–$72K):</b>",
                f"• Batas Atas Entry: <b>&lt;= ${plan.max_safe_entry_mc:,.0f}</b> (jangan kejar di atas $46K)",
                f"• Hard Stop-Loss: <b>${plan.hard_stop_mc:,.0f} (-{plan.hard_stop_pct:.0f}%)</b>",
                f"• TP1 (Tarik Modal 50% + Geser SL ke BE): <b>${plan.tp1_mc:,.0f} (+{plan.tp1_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp1}x]",
                f"• TP2 (Keluar Bersih Zona $70K): <b>${plan.tp2_mc:,.0f} (+{plan.tp2_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp2}x]",
            ]
        )
    lines.append(
        f'\n<a href="https://jup.ag/swap/{SOL_MINT}-{p.mint}">Buy/Sell di Jupiter</a> · '
        f'<a href="https://dexscreener.com/solana/{p.mint}">DexScreener</a> · '
        f'<a href="https://rugcheck.xyz/tokens/{p.mint}">RugCheck</a>'
    )
    return "\n".join(lines)


def format_mega_hype_alert(audit: AuditResult) -> str:
    """Format Alert JALUR 5 — Mega-Hype Conviction ($850K–$150M · Jupiter Mobile Ready · Hold + 20% Moonbag)."""
    p = audit.pair
    at = audit.anti_top
    ex = audit.execution
    sec = audit.security
    st = audit.structure
    plan = audit.trade_plan

    age_days = at.age_minutes / 1440.0
    age_label = f"{age_days:.1f} hari" if age_days >= 1.0 else f"{at.age_minutes / 60.0:.1f} jam"
    total_pools = max(int(p.pool_count or 1), int(sec.active_markets_count or 1))
    lp_lock_txt = f"{sec.lp_locked_pct:.0f}% Lock" if sec.lp_locked_pct is not None else "LP Tebal"
    comm_parts = []
    if p.has_socials:
        comm_parts.append(f"Socials({p.social_count})")
    if p.has_website:
        comm_parts.append("Web")
    comm_label = " + ".join(comm_parts) if comm_parts else "Komunitas Aktif"

    if st is not None and st.ohlcv_verified:
        if at.age_minutes >= 20.0 * 60.0:
            chart_detail = (
                f"{_esc(st.regime)} · Box <b>{st.base_range_pct:.0f}%</b> · DD <code>-{st.drawdown_from_peak_pct:.1f}%</code> · "
                f"GreenVol <b>{st.green_vol_share_pct:.0f}%</b> · Vol <b>{st.vol_expansion_ratio:.1f}x</b>"
            )
        else:
            chart_detail = (
                f"{_esc(st.regime)} · VWAP <b>{st.vwap_deviation_pct:+.1f}%</b> · "
                f"DD <code>-{st.drawdown_from_peak_pct:.1f}%</code> · GreenVol4 <b>{st.green_vol_last4_pct:.0f}%</b>"
            )
    else:
        chart_detail = f"1h <code>{at.p_h1:+.1f}%</code> · 6h <code>{at.p_h6:+.1f}%</code> · 24h <code>{at.p_h24:+.1f}%</code>"

    lines = [
        f"🟣👑 <b>[JALUR 5 · MEGA-HYPE CONVICTION] — ${_esc(p.symbol)}</b> (Skor <b>{audit.total_score}/100</b>)",
        "🔥 <b>RADAR KULTUS / CALON MEGA-RUNNER — SIAP BELI DI JUPITER MOBILE</b>",
        "<i>Strategi Hold Bertahap + 20% Moonbag (BUKAN scalp cepat) · Multi-Pool Likuid &amp; Rute Jupiter Terverifikasi.</i>",
        f"Nama: {_esc(p.name)} | Usia: <b>{age_label}</b> | DEX: <code>{_esc(p.dex_id)}</code> | Quote: <b>{_esc(sec.hard_quote_symbol)}</b>",
        f"Mint (Tap salin ke Jupiter Mobile): <code>{_esc(p.mint)}</code>",
        "",
        "<b>👑 4 Pilar DNA Mega-Hype &amp; Kelayakan Jupiter Mobile:</b>",
        f"1. Skala Kultus &amp; Holder: <b>{sec.total_holders:,} dompet</b> (<b>${sec.mc_per_holder_usd:,.0f}/H</b>) · Dev <code>{sec.dev_pct}%</code> · Top1 <code>{sec.top1_pct}%</code> · Top10 <code>{sec.top10_pct}%</code> · RC <code>{sec.rugcheck_score}</code>",
        f"2. Arus Modal Jutaan $: Vol24h <b>${p.vol_h24:,.0f}</b> · Vol1h <b>${p.vol_h1:,.0f}</b> · Vol5m <b>${p.vol_m5:,.0f}</b> (${at.avg_ticket_5m_usd:.0f}/tx)",
        f"3. Likuiditas &amp; Jupiter Test: LP <b>${at.liq_usd:,.0f}</b> ({at.liq_mc_ratio_pct:.1f}% MC · {lp_lock_txt} · <b>{total_pools} pool</b>) · 0.1S <code>-{ex.round_trip_loss_01_sol_pct}%</code> · 1.0S <code>-{ex.depth_loss_1_sol_pct}%</code>",
        f"4. Struktur &amp; Komunitas: {chart_detail} · <b>{comm_label}</b> · Buy 5m/1h/6h <code>{at.buy_ratio_5m_pct:.0f}%/{at.buy_ratio_1h_pct:.0f}%/{at.buy_ratio_6h_pct:.0f}%</code>",
        "",
        f"• Spot MC: <b>${at.spot_mc:,.0f}</b> → Proyeksi (+delay): <b>${at.projected_entry_mc:,.0f}</b>",
        f"• Pergerakan 5m / 1h / 6h / 24h: <code>{at.p_m5:+.1f}%</code> / <code>{at.p_h1:+.1f}%</code> / <code>{at.p_h6:+.1f}%</code> / <code>{at.p_h24:+.1f}%</code>",
    ]
    if plan:
        lines.extend(
            [
                "",
                "<b>📱 Rencana Eksekusi Jupiter Mobile (Conviction + 20% Moonbag):</b>",
                f"• Batas Atas Entry: <b>&lt;= ${plan.max_safe_entry_mc:,.0f}</b> (maks +6% dari spot, jangan FOMO)",
                f"• Hard Stop-Loss: <b>${plan.hard_stop_mc:,.0f} (-{plan.hard_stop_pct:.0f}%)</b>",
                f"• TP1 (Ambil 40% Modal + Geser SL ke BE): <b>${plan.tp1_mc:,.0f} (+{plan.tp1_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp1}x]",
                f"• TP2 (Ambil 40% Profit + <b>Sisakan 20% Moonbag</b>): <b>${plan.tp2_mc:,.0f} (+{plan.tp2_pct:.0f}%)</b> [R:R {plan.risk_reward_to_tp2}x]",
                "• Setting Jupiter Mobile: <code>Slippage 0.5%–1.0% · Priority Auto/Fast</code>",
            ]
        )
    lines.append(
        f'\n<a href="https://jup.ag/swap/{SOL_MINT}-{p.mint}">⚡ Beli di Jupiter Mobile</a> · '
        f'<a href="https://jup.ag/tokens/{p.mint}">Chart Jupiter</a> · '
        f'<a href="https://dexscreener.com/solana/{p.mint}">DexScreener</a> · '
        f'<a href="https://rugcheck.xyz/tokens/{p.mint}">RugCheck</a>'
    )
    return "\n".join(lines)


def format_entry_alert(audit: AuditResult) -> str:
    """Router format alert Penta-Track: J5 Mega-Hype vs J4 Fresh-Grad vs J3 Micro-Scalp vs J2 Veteran Swing vs J1 Early Micro-Cap."""
    if audit.signal_track == "MEGA_HYPE_CONVICTION" or audit.anti_top.is_mega_hype_conviction:
        return format_mega_hype_alert(audit)
    if audit.signal_track == "VETERAN_SWING" or audit.anti_top.is_veteran_swing:
        return format_veteran_swing_alert(audit)
    if audit.signal_track == "FRESH_GRAD_IGNITION" or audit.anti_top.is_fresh_grad_ignition:
        return format_fresh_grad_alert(audit)
    if audit.signal_track == "MICRO_SCALP" or audit.anti_top.is_micro_scalp:
        return format_micro_scalp_alert(audit)
    return format_early_microcap_alert(audit)


def format_exit_alert(pos: TrackedPosition) -> str:
    icon = "🚨" if pos.signal in {"HARD_STOP_LOSS", "LP_PULL_EMERGENCY"} else (
        "💰" if pos.signal in {"TP1_DERISK_BREAKEVEN", "TP2_TAKE_PROFIT"} else "⚠️"
    )
    return "\n".join(
        [
            f"{icon} <b>EXIT GUARD — {_esc(pos.signal)} (${_esc(pos.symbol)})</b>",
            f"Mint: <code>{_esc(pos.mint)}</code>",
            f"• Entry MC: <b>${pos.entry_mc:,.0f}</b> → Live MC: <b>${pos.live_mc:,.0f}</b> (<b>{pos.pnl_pct:+.1f}%</b>)",
            f"• Peak MC: <b>${pos.peak_mc:,.0f}</b> | LP Retention (AMM): <b>{pos.real_lp_retention_pct if pos.real_lp_retention_pct is not None else '—'}%</b>",
            f"• Detail: {_esc(pos.signal_detail)}",
            f'\n<a href="https://jup.ag/swap/{pos.mint}-{SOL_MINT}">Jual Cepat di Jupiter</a>',
        ]
    )


class TelegramNotifier:
    def __init__(self, cfg: BotConfig) -> None:
        self.token = cfg.telegram_bot_token
        self.chat_id = cfg.telegram_chat_id
        self.fresh_grad_chat_id = cfg.telegram_fresh_grad_chat_id or cfg.telegram_micro_chat_id or cfg.telegram_chat_id
        self.micro_chat_id = cfg.telegram_micro_chat_id or cfg.telegram_chat_id
        self.swing_chat_id = cfg.telegram_swing_chat_id or cfg.telegram_chat_id
        self.mega_hype_chat_id = cfg.telegram_mega_hype_chat_id or cfg.telegram_chat_id
        self.enabled = bool(self.token and self.chat_id)
        self.last_error: str = ""
        self._last_update_id = 0

    def target_chat_for_audit(self, audit: AuditResult) -> str:
        if audit.signal_track == "MEGA_HYPE_CONVICTION" or audit.anti_top.is_mega_hype_conviction:
            return self.mega_hype_chat_id
        if audit.signal_track == "VETERAN_SWING" or audit.anti_top.is_veteran_swing:
            return self.swing_chat_id
        if audit.signal_track == "FRESH_GRAD_IGNITION" or audit.anti_top.is_fresh_grad_ignition:
            return self.fresh_grad_chat_id
        if audit.signal_track == "MICRO_SCALP" or audit.anti_top.is_micro_scalp:
            return self.micro_chat_id
        return self.chat_id

    async def send_message(
        self, client: httpx.AsyncClient, text: str, chat_id: Optional[str] = None
    ) -> bool:
        target = chat_id or self.chat_id
        if not self.token or not target:
            self.last_error = "TELEGRAM_BOT_TOKEN atau TELEGRAM_CHAT_ID kosong"
            return False
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {
            "chat_id": target,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = await client.post(url, json=payload, timeout=6.0)
            if resp.status_code == 200:
                self.last_error = ""
                return True
            desc = ""
            try:
                body = resp.json()
                if isinstance(body, dict):
                    desc = str(body.get("description") or "")[:160]
            except Exception:
                desc = ""
            self.last_error = f"HTTP {resp.status_code}" + (f": {desc}" if desc else "")
            logger.warning("Telegram sendMessage ditolak (%s)", self.last_error)
            return False
        except Exception as exc:
            self.last_error = f"Network error: {type(exc).__name__}"
            logger.warning("Gagal kirim pesan Telegram: %s", type(exc).__name__)
            return False

    async def poll_commands(self, client: httpx.AsyncClient) -> list[tuple[str, str]]:
        """Ambil perintah baru hanya dari chat_id pemilik yang terotorisasi."""
        if not self.enabled:
            return []
        url = f"https://api.telegram.org/bot{self.token}/getUpdates"
        params = {"timeout": 1, "offset": self._last_update_id + 1}
        try:
            resp = await client.get(url, params=params, timeout=6.0)
            if resp.status_code != 200:
                return []
            data = resp.json()
            commands: list[tuple[str, str]] = []
            for upd in data.get("result") or []:
                self._last_update_id = max(self._last_update_id, int(upd.get("update_id", 0)))
                msg = upd.get("message") or {}
                cid = str((msg.get("chat") or {}).get("id") or "")
                text = str(msg.get("text") or "").strip()
                # Keamanan: hanya eksekusi perintah dari TELEGRAM_CHAT_ID pemilik
                if cid == self.chat_id and text.startswith("/"):
                    commands.append((cid, text))
            return commands
        except Exception:
            return []


async def handle_telegram_command(
    client: httpx.AsyncClient,
    cfg: BotConfig,
    store: object,
    tg: TelegramNotifier,
    chat_id: str,
    text: str,
) -> None:
    """Handler perintah bersama untuk Vercel Webhook (/api/webhook) maupun VPS (main.py)."""
    from .config import is_valid_solana_mint
    from .feeds import check_api_endpoints_health, fetch_pair_for_mint
    from .pipeline import inspect_mint, run_scan_cycle

    parts = text.strip().split()
    if not parts:
        return
    # Strip @BotUsername suffix if invoked in group/menu (e.g. /scan@MyBot -> /scan)
    cmd = parts[0].split("@")[0].lower()

    if cmd in {"/start", "/help"}:
        await tg.send_message(
            client,
            "\n".join(
                [
                    "<b>Corridor Desk v7.0 — Real Money &amp; Graduation Incubator (Penta-Track)</b>",
                    f"Runtime: <code>{'Vercel Serverless' if cfg.is_vercel else 'VPS Worker'}</code> | Storage: <code>{getattr(store, 'mode', 'sqlite')}</code>",
                    "",
                    "<b>5 Jalur Alert Berbeda (Tanpa Overlap) + 4-Bukti Uang Riil:</b>",
                    "• 🟣👑 <b>[JALUR 5 · MEGA-HYPE CONVICTION]</b>: $850K–$150M kultus/mega-runner (&gt;=2 jam, Vol24h &gt;=$1M, &gt;=3.500H) · Jupiter Mobile + 20% Moonbag (TP +60%/+150%, SL -20%)",
                    "• 🟠 <b>[JALUR 4 · FRESH-GRAD IGNITION]</b>: $20K–$42K baru lulus DEX (1–9m), 6-Faktor Anti-Dump → TP $70K (LP Lock &gt;=90%, RC&lt;=5, SL -18%)",
                    "• 🟡 <b>[JALUR 3 · MICRO-SCALP / POST-DIP RECLAIM]</b>: $20K–$42K (&gt;=10m) rebound akselerasi → TP $70K (Jupiter verified, SL -18%)",
                    "• 🟢 <b>[JALUR 1 · EARLY MICRO-CAP / HIGH-VEL BASE / POST-DIP RECLAIM]</b>: $42K–$850K, Anti-ATH &amp; Real Money Guard",
                    "• 🔵 <b>[JALUR 2 · VETERAN SWING]</b>: $850K–$10M, usia &gt;=7 hari, keluar-masuk cepat TP +18%/+35%, SL -10%",
                    "",
                    "<b>Daftar Perintah:</b>",
                    "• <code>/scan</code> — Pindai feed organik + Jupiter Recent + Watchlist + Incubator 8 Jam",
                    "• <code>/inspect &lt;MINT&gt;</code> — Audit penuh 5 layer (otomatis deteksi Jalur 1 / 2 / 3 / 4 / 5)",
                    "• <code>/track &lt;MINT&gt; &lt;ENTRY_MC&gt; &lt;MODAL_USD&gt;</code> — Masukkan ke Exit Guard",
                    "• <code>/positions</code> — Lihat PnL &amp; AMM LP Retention posisi aktif",
                    "• <code>/close &lt;MINT&gt;</code> — Hapus posisi dari Exit Guard",
                    "• <code>/status</code> — Cek konfigurasi Penta-Track, Watchlist, Incubator &amp; kesehatan API",
                ]
            ),
            chat_id,
        )
        return

    if cmd == "/status":
        positions = await store.list_positions()  # type: ignore[attr-defined]
        wl_mints = await store.list_watchlist_mints(limit=15)  # type: ignore[attr-defined]
        inc_mints = await store.list_incubator_mints(limit=25) if hasattr(store, "list_incubator_mints") else []  # type: ignore[attr-defined]
        api_health = await check_api_endpoints_health(client, cfg)
        mh_route = "Chat Terpisah (TELEGRAM_MEGA_HYPE_CHAT_ID)" if cfg.telegram_mega_hype_chat_id else "Chat Utama (Header 🟣👑 [JALUR 5 · MEGA-HYPE CONVICTION])"
        fg_route = "Chat Terpisah (TELEGRAM_FRESH_GRAD_CHAT_ID)" if cfg.telegram_fresh_grad_chat_id else "Chat Utama (Header 🟠 [JALUR 4 · FRESH-GRAD])"
        micro_route = "Chat Terpisah (TELEGRAM_MICRO_CHAT_ID)" if cfg.telegram_micro_chat_id else "Chat Utama (Header 🟡 [JALUR 3 · MICRO-SCALP])"
        swing_route = "Chat Terpisah (TELEGRAM_SWING_CHAT_ID)" if cfg.telegram_swing_chat_id else "Chat Utama (Header 🔵 [JALUR 2 · VETERAN SWING])"

        api_lines = ["", "<b>🩺 Kesehatan API Eksternal (Auto-Failover):</b>"]
        label_map = {
            "dexscreener": "DexScreener",
            "geckoterminal": "GeckoTerminal",
            "rugcheck": "RugCheck",
            "jupiter": "Jupiter v2",
            "solana_rpc": "Solana RPC",
        }
        any_api_fail = False
        for key, label in label_map.items():
            info = api_health.get(key) or {}
            if info.get("ok"):
                api_lines.append(f"• ✅ {label}: <code>OK</code> ({_esc(str(info.get('active_url') or ''))})")
            else:
                any_api_fail = True
                api_lines.append(
                    f"• ⚠️ {label}: <b>{_esc(str(info.get('status') or 'ERROR'))}</b> → override via <code>{_esc(str(info.get('env_override') or ''))}</code>"
                )
        if any_api_fail:
            api_lines.append("<i>Jika domain API berubah, cukup isi env var di atas pada Vercel Settings tanpa edit kode.</i>")

        await tg.send_message(
            client,
            "\n".join(
                [
                    "<b>Status Bot Corridor Desk v7.0 (Real Money Guard &amp; Graduation Incubator 8 Jam)</b>",
                    f"• Lingkungan: <code>{'Vercel Serverless' if cfg.is_vercel else 'VPS'}</code> | Storage: <code>{getattr(store, 'mode', 'sqlite')}</code>",
                    f"• Posisi Aktif: <b>{len(positions)}</b> | Watchlist: <b>{len(wl_mints)}</b> | Incubator 8 Jam: <b>{len(inc_mints)}</b>",
                    f"• Ambang Skor Minimal: <b>{cfg.min_score}/100</b> | Delay: <b>{cfg.reaction_delay_sec}s</b>",
                    f"• 🟣👑 <b>Jalur 5 (Mega-Hype Conviction)</b>: $850K–$150M · Jupiter Mobile + 20% Moonbag · SL -20% / TP +60% / +150% · Route: {mh_route}",
                    f"• 🟠 <b>Jalur 4 (Fresh-Grad 1–9m)</b>: $20K–$42K baru lulus DEX → TP $70K · SL -18% · Route: {fg_route}",
                    f"• 🟡 <b>Jalur 3 (Micro-Scalp &gt;=10m)</b>: $20K–$42K rebound → TP $70K · SL -18% · Route: {micro_route}",
                    "• 🟢 <b>Jalur 1 (Micro-Cap)</b>: $42K–$850K · High-Vel Base + Post-Dip Reclaim + Real Money Guard",
                    f"• 🔵 <b>Jalur 2 (Veteran Swing)</b>: $850K–$10M · &gt;=7 hari · SL -10% / TP +18% / +35% · Route: {swing_route}",
                    *api_lines,
                ]
            ),
            chat_id,
        )
        return

    if cmd == "/scan":
        await tg.send_message(client, "Memindai v7.0 (Feed Organik + Jupiter Recent + Watchlist + Incubator 8 Jam)...", chat_id)
        wl_mints = await store.list_watchlist_mints(limit=15)  # type: ignore[attr-defined]
        inc_mints = await store.list_incubator_mints(limit=25) if hasattr(store, "list_incubator_mints") else []  # type: ignore[attr-defined]
        new_inc: list[str] = []
        results, _ = await run_scan_cycle(
            client, cfg, watchlist_mints=wl_mints, incubator_mints=inc_mints, new_incubator_out=new_inc
        )
        ready = [r for r in results if r.verdict == "ENTRY_READY"]
        watch = [r for r in results if r.verdict == "WATCH_PULLBACK"]
        for w in watch:
            if w.security.passed:
                await store.add_watchlist_mint(w.pair.mint, ttl_minutes=120)  # type: ignore[attr-defined]
        if hasattr(store, "add_incubator_mint"):
            for m in new_inc[:10]:
                await store.add_incubator_mint(m, ttl_minutes=480)  # type: ignore[attr-defined]
        if not ready:
            extra = ""
            if watch:
                top_w = watch[0]
                track_badge = (
                    "🟣👑 Jalur 5"
                    if top_w.signal_track == "MEGA_HYPE_CONVICTION"
                    else (
                        "🔵 Jalur 2"
                        if top_w.signal_track == "VETERAN_SWING"
                        else (
                            "🟠 Jalur 4"
                            if top_w.signal_track == "FRESH_GRAD_IGNITION"
                            else ("🟡 Jalur 3" if top_w.signal_track == "MICRO_SCALP" else "🟢 Jalur 1")
                        )
                    )
                )
                extra = f"\nKandidat Watch teratas ({track_badge}): <b>${_esc(top_w.pair.symbol)}</b> ({top_w.total_score}/100) — {_esc(top_w.headline)}"
            await tg.send_message(
                client,
                f"Scan v7.0 selesai ({len(results)} diaudit | {len(watch)} Watch | {len(wl_mints)} WL | {len(inc_mints)} Incubator). Belum ada token yang lolos semua layer.{extra}",
                chat_id,
            )
        else:
            for audit in ready[:4]:
                await tg.send_message(client, format_entry_alert(audit), chat_id)
        return

    if cmd == "/inspect" and len(parts) >= 2:
        mint = parts[1].strip()
        if not is_valid_solana_mint(mint):
            await tg.send_message(client, "Format mint Base58 tidak valid (32–44 karakter).", chat_id)
            return
        audit = await inspect_mint(client, mint, cfg)
        if not audit:
            await tg.send_message(client, "Pair Solana tidak ditemukan di DexScreener.", chat_id)
            return
        track_badge = (
            "🟣👑 [JALUR 5 · MEGA-HYPE CONVICTION]"
            if audit.signal_track == "MEGA_HYPE_CONVICTION"
            else (
                "🔵 [JALUR 2 · VETERAN SWING]"
                if audit.signal_track == "VETERAN_SWING"
                else (
                    "🟠 [JALUR 4 · FRESH-GRAD IGNITION]"
                    if audit.signal_track == "FRESH_GRAD_IGNITION"
                    else ("🟡 [JALUR 3 · MICRO-SCALP $20K–$42K]" if audit.signal_track == "MICRO_SCALP" else "🟢 [JALUR 1 · EARLY MICRO-CAP]")
                )
            )
        )
        summary = (
            format_entry_alert(audit)
            if audit.verdict == "ENTRY_READY"
            else f"{track_badge}\n<b>{_esc(audit.verdict)}</b> — ${_esc(audit.pair.symbol)} ({audit.total_score}/100)\n{_esc(audit.headline)}"
        )
        await tg.send_message(client, summary, chat_id)
        return

    if cmd == "/track" and len(parts) >= 4:
        mint = parts[1].strip()
        if not is_valid_solana_mint(mint):
            await tg.send_message(client, "Format mint Base58 tidak valid.", chat_id)
            return
        try:
            entry_mc = float(parts[2])
            pos_usd = float(parts[3])
        except ValueError:
            await tg.send_message(client, "Format: <code>/track &lt;MINT&gt; &lt;ENTRY_MC&gt; &lt;MODAL_USD&gt;</code>", chat_id)
            return
        pair = await fetch_pair_for_mint(client, mint, ("manual_track",), cfg=cfg)
        pos = await store.add_position(  # type: ignore[attr-defined]
            mint=mint,
            symbol=pair.symbol if pair else "TOKEN",
            name=pair.name if pair else "Tracked Token",
            entry_mc=entry_mc,
            entry_liq_usd=pair.liquidity_usd if pair else 0.0,
            position_usd=pos_usd,
            entry_price_usd=pair.price_usd if pair else 0.0,
            pair_address=pair.pair_address if pair else "",
        )
        await tg.send_message(
            client,
            f"Tersimpan di Exit Guard (<code>{getattr(store, 'mode', 'sqlite')}</code>): "
            f"<b>${_esc(pos.symbol)}</b> | Entry ${pos.entry_mc:,.0f} | SL -{pos.hard_stop_pct:.0f}%",
            chat_id,
        )
        return

    if cmd == "/positions":
        positions = await store.list_positions()  # type: ignore[attr-defined]
        if not positions:
            await tg.send_message(client, "Belum ada posisi aktif di Exit Guard.", chat_id)
        else:
            lines = ["<b>Posisi Aktif Exit Guard:</b>"]
            for p in positions:
                lp_txt = f"{p.real_lp_retention_pct:.1f}%" if p.real_lp_retention_pct is not None else "—"
                lines.append(
                    f"• <b>${_esc(p.symbol)}</b> (<code>{_esc(p.mint[:6])}…</code>): "
                    f"<b>{p.pnl_pct:+.1f}%</b> | LP Ret {lp_txt} | {_esc(p.signal)}"
                )
            await tg.send_message(client, "\n".join(lines), chat_id)
        return

    if cmd == "/close" and len(parts) >= 2:
        ok = await store.remove_position_by_mint_or_id(parts[1])  # type: ignore[attr-defined]
        await tg.send_message(
            client,
            "Posisi ditutup dari Exit Guard." if ok else "Posisi tidak ditemukan.",
            chat_id,
        )


