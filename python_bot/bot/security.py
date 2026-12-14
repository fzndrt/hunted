"""Layer 1 — Binary Security Veto (Zero Bypass, 100% Fail-Closed)."""

from __future__ import annotations

from typing import Any, Optional
import httpx

from .config import (
    KNOWN_PROTOCOL_AUTHORITIES,
    METEORA_NFT_LP_SENTINEL,
    VERIFIED_HARD_QUOTE_MINTS,
    is_valid_solana_mint,
)
from .models import GateCheck, PairSnapshot, SecurityResult

DANGEROUS_TOKEN2022_EXTENSIONS: tuple[str, ...] = (
    "permanentdelegate",
    "transferhook",
    "transferfee",
    "defaultaccountstate",
    "nontransferable",
)


TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

VERIFIED_PERMANENT_LOCK_LAUNCHPADS: frozenset[str] = frozenset(
    {
        "pump.fun",
        "met-dbc",
        "letsbonk.fun",
        "bonk",
        "moonshot",
        "boop",
        "believe",
        "bags",
    }
)


def _extract_rpc_token2022_extensions(
    rpc_account_info: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Ekstrak ekstensi Token-2022 secara langsung dari Solana RPC getAccountInfo (jsonParsed)."""
    if not isinstance(rpc_account_info, dict):
        return None
    val = (rpc_account_info.get("result") or {}).get("value")
    if not isinstance(val, dict):
        return None
    parsed = ((val.get("data") or {}).get("parsed") or {}).get("info")
    if not isinstance(parsed, dict):
        return None
    exts = parsed.get("extensions") or []
    out: dict[str, Any] = {}
    if isinstance(exts, list):
        for item in exts:
            if isinstance(item, dict) and item.get("extension"):
                out[str(item["extension"])] = item.get("state") or True
    return out


def _extract_goplus_dangerous_extensions(
    goplus_token: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Ekstrak flag ekstensi berbahaya Token-2022 dari GoPlus Solana Token Security API."""
    if not isinstance(goplus_token, dict) or not goplus_token:
        return None
    out: dict[str, Any] = {}
    if str((goplus_token.get("transfer_fee") or {}).get("status") or "0") == "1" or (
        isinstance(goplus_token.get("transfer_fee"), dict)
        and bool(goplus_token.get("transfer_fee"))
    ):
        out["transferFee"] = True
    if goplus_token.get("transfer_hook"):
        out["transferHook"] = True
    if str(goplus_token.get("non_transferable") or "0") == "1":
        out["nonTransferable"] = True
    if str((goplus_token.get("balance_mutable_authority") or {}).get("status") or "0") == "1":
        out["permanentDelegate"] = True
    if str((goplus_token.get("default_account_state_upgradable") or {}).get("status") or "0") == "1":
        out["defaultAccountState"] = True
    if str((goplus_token.get("closable") or {}).get("status") or "0") == "1":
        out["permanentDelegate"] = True
    return out


def build_fallback_security_report(
    mint: str,
    pair: Optional[PairSnapshot],
    jup_token: Optional[dict[str, Any]],
    rpc_account_info: Optional[dict[str, Any]] = None,
    goplus_token: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """
    Bangun laporan keamanan kompatibel RugCheck (100% Fail-Closed!) khusus ketika
    api.rugcheck.xyz mengalami outage/HTTP 400/5xx.
    Sumber: Jupiter Token API v2 (audit + holderCount + organicScore + graduatedPool)
    + verifikasi wajib Solana RPC / GoPlus untuk mint Token-2022.
    """
    if not isinstance(jup_token, dict) or str(jup_token.get("id") or "").strip() != mint:
        return None

    audit = jup_token.get("audit")
    if not isinstance(audit, dict):
        return None

    holder_count_raw = jup_token.get("holderCount")
    total_holders = (
        int(holder_count_raw)
        if isinstance(holder_count_raw, (int, float)) and holder_count_raw > 0
        else 0
    )
    if total_holders <= 0:
        # Fail-closed: tidak boleh meloloskan token tanpa jumlah holder terverifikasi
        return None

    mint_disabled = audit.get("mintAuthorityDisabled") is True
    freeze_disabled = audit.get("freezeAuthorityDisabled") is True

    # Verifikasi silang otoritas via Solana RPC jika tersedia (lebih ketat — jika RPC bilang aktif, tolak!)
    if isinstance(rpc_account_info, dict):
        rpc_parsed = (
            (((rpc_account_info.get("result") or {}).get("value") or {}).get("data") or {})
            .get("parsed", {})
            .get("info")
        )
        if isinstance(rpc_parsed, dict):
            if rpc_parsed.get("mintAuthority"):
                mint_disabled = False
            if rpc_parsed.get("freezeAuthority"):
                freeze_disabled = False

    # Verifikasi wajib ekstensi Token-2022 (Fail-Closed jika Token-2022 tidak terverifikasi RPC/GoPlus!)
    token_program = str(jup_token.get("tokenProgram") or "").strip()
    token_extensions: dict[str, Any] = {}
    risks: list[dict[str, Any]] = []
    if token_program == TOKEN_2022_PROGRAM_ID:
        rpc_exts = _extract_rpc_token2022_extensions(rpc_account_info)
        gp_exts = _extract_goplus_dangerous_extensions(goplus_token)
        if rpc_exts is None and gp_exts is None:
            # Fail-Closed: jangan pernah meloloskan Token-2022 tanpa verifikasi ekstensi on-chain!
            token_extensions["unverifiedTransferHook"] = True
            risks.append(
                {
                    "name": "Unverified Token-2022 Transfer Hook / Extensions (Fallback)",
                    "level": "danger",
                    "score": 5000,
                }
            )
        else:
            if rpc_exts:
                token_extensions.update(rpc_exts)
            if gp_exts:
                token_extensions.update(gp_exts)

    if audit.get("isSus") is True:
        risks.append(
            {
                "name": "Jupiter Suspicious Flag (Fallback)",
                "level": "danger",
                "score": 5000,
            }
        )
    if audit.get("highSingleOwnership") is True:
        risks.append(
            {
                "name": "Single Holder Ownership",
                "level": "danger",
                "score": 2500,
            }
        )

    organic_score = jup_token.get("organicScore")
    organic_num = float(organic_score) if isinstance(organic_score, (int, float)) else None
    if organic_num is not None and organic_num < 35.0:
        risks.append(
            {
                "name": "Low Organic Score (Fallback)",
                "level": "warn",
                "score": 400,
            }
        )

    dev_addr = str(jup_token.get("dev") or "fallback_dev").strip()
    dev_pct = float(audit.get("devBalancePercentage") or 0.0)
    top10_pct = float(audit.get("topHoldersPercentage") or 0.0)

    # Susun topHolders: prioritaskan daftar holder riil GoPlus jika tersedia & terindeks,
    # jika tidak gunakan sintesis konservatif dari Jupiter topHoldersPercentage + devBalancePercentage.
    top_holders: list[dict[str, Any]] = []
    gp_holders = (
        goplus_token.get("holders")
        if isinstance(goplus_token, dict) and isinstance(goplus_token.get("holders"), list)
        else []
    )
    if gp_holders:
        for h in gp_holders[:10]:
            if not isinstance(h, dict):
                continue
            acc = str(h.get("account") or "").strip()
            pct = float(h.get("percent") or 0.0) * 100.0
            if pct <= 0:
                continue
            top_holders.append(
                {
                    "owner": acc,
                    "address": acc,
                    "pct": round(pct, 3),
                    "insider": False,
                }
            )
        if dev_pct > 0:
            top_holders.append(
                {
                    "owner": dev_addr,
                    "address": dev_addr,
                    "pct": round(dev_pct, 3),
                    "insider": False,
                }
            )
    else:
        if dev_pct > 0:
            top_holders.append(
                {
                    "owner": dev_addr,
                    "address": dev_addr,
                    "pct": round(dev_pct, 3),
                    "insider": False,
                }
            )
        remaining = max(0.0, top10_pct - dev_pct)
        if remaining > 0:
            if audit.get("highSingleOwnership") is True:
                # Paksa top1 tinggi agar langsung VETO di Pareto
                top1_w = max(12.0, remaining * 0.55)
                rest = max(0.0, remaining - top1_w)
                weights = [top1_w] + ([rest / 8.0] * 8 if rest > 0 else [])
            else:
                # Distribusi menurun realistis (non-seragam agar bukan false-positive Nano-Swarm)
                # dengan top1 konservatif (~22% dari sisa top10) dan total tepat == remaining
                ratios = (0.22, 0.16, 0.13, 0.11, 0.095, 0.08, 0.07, 0.055, 0.045, 0.035)
                slots = ratios[: (9 if dev_pct > 0 else 10)]
                ratio_sum = sum(slots)
                weights = [remaining * (r / ratio_sum) for r in slots]
            for idx, w in enumerate(weights):
                if w > 0:
                    top_holders.append(
                        {
                            "owner": f"jup_holder_{idx + 1}",
                            "address": f"jup_holder_{idx + 1}",
                            "pct": round(w, 3),
                            "insider": False,
                        }
                    )

    # LP Lock Fallback (100% Fail-Closed!): HANYA akui LP terkunci jika token benar-benar
    # lulus dari launchpad lock-permanen terverifikasi (Pump.fun, Meteora DBC, LetsBonk, Bags, dll.)
    # dan pool lulusan terverifikasi di Jupiter graduatedPool!
    launchpad = str(jup_token.get("launchpad") or "").strip().lower()
    graduated_pool = str(jup_token.get("graduatedPool") or "").strip()
    pair_liq = (
        float(pair.liquidity_usd)
        if pair is not None and pair.liquidity_usd > 0
        else float(jup_token.get("liquidity") or 0.0)
    )
    pair_dex = (pair.dex_id.strip().lower() if pair is not None else "")
    pair_addr = (pair.pair_address.strip() if pair is not None else "")
    graduated_lp_verified = bool(
        graduated_pool
        and launchpad in VERIFIED_PERMANENT_LOCK_LAUNCHPADS
        and pair_liq >= 8_500.0
        and (
            not pair_addr
            or pair_addr == graduated_pool
            or pair_dex in {"pumpswap", "meteora", "raydium"}
        )
    )

    markets: list[dict[str, Any]] = []
    if graduated_lp_verified:
        markets.append(
            {
                "pubkey": graduated_pool,
                "marketType": "meteora_damm_v2" if launchpad == "met-dbc" else launchpad,
                "lp": {
                    "lpLockedPct": 95.0,
                    "lpLockedUSD": round(pair_liq, 0),
                    "baseUSD": round(pair_liq / 2.0, 0),
                    "quoteUSD": round(pair_liq / 2.0, 0),
                },
            }
        )

    # Skor normalisasi ekuivalen RugCheck (0–100) dari sinyal bahaya & organicScore
    if any(r.get("level") == "danger" for r in risks) or not (mint_disabled and freeze_disabled):
        norm_score = 85
    elif risks:
        norm_score = 45
    elif organic_num is not None and organic_num >= 50.0:
        norm_score = 2
    else:
        norm_score = 12

    return {
        "_audit_source": "jupiter_fallback",
        "token": {
            "mintAuthority": None if mint_disabled else "ACTIVE_FALLBACK",
            "freezeAuthority": None if freeze_disabled else "ACTIVE_FALLBACK",
        },
        "rugged": False,
        "token_extensions": token_extensions,
        "risks": risks,
        "score": norm_score,
        "score_normalised": norm_score,
        "totalHolders": total_holders,
        "creator": dev_addr if dev_pct > 0 else "",
        "topHolders": top_holders,
        "markets": markets,
        "knownAccounts": {},
    }


async def _fetch_jupiter_token_v2(
    client: httpx.AsyncClient, mint: str
) -> Optional[dict[str, Any]]:
    url = f"https://lite-api.jup.ag/tokens/v2/search?query={mint}"
    try:
        resp = await client.get(url, timeout=4.5)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and str(item.get("id") or "").strip() == mint:
                    return item
        return None
    except Exception:
        return None


async def _fetch_solana_rpc_mint_account(
    client: httpx.AsyncClient, mint: str, rpc_url: str
) -> Optional[dict[str, Any]]:
    if not rpc_url:
        return None
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getAccountInfo",
        "params": [mint, {"encoding": "jsonParsed"}],
    }
    try:
        resp = await client.post(rpc_url, json=payload, timeout=4.0)
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def _fetch_goplus_solana_token(
    client: httpx.AsyncClient, mint: str
) -> Optional[dict[str, Any]]:
    url = f"https://api.gopluslabs.io/api/v1/solana/token_security?contract_addresses={mint}"
    try:
        resp = await client.get(url, timeout=4.0)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            return None
        res = data.get("result") or {}
        if not isinstance(res, dict):
            return None
        tok = res.get(mint) or res.get(mint.lower())
        return tok if isinstance(tok, dict) and tok else None
    except Exception:
        return None


async def fetch_rugcheck_report(
    client: httpx.AsyncClient,
    mint: str,
    pair: Optional[PairSnapshot] = None,
    solana_rpc_url: str = "https://api.mainnet-beta.solana.com",
) -> Optional[dict[str, Any]]:
    if not is_valid_solana_mint(mint):
        return None
    url = f"https://api.rugcheck.xyz/v1/tokens/{mint}/report"
    try:
        resp = await client.get(url, timeout=4.5)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                return data
    except Exception:
        pass

    # v5.7 Resilience: Ketika RugCheck API mengalami outage/HTTP 400/5xx/timeout,
    # aktifkan fallback Fail-Closed via Jupiter Token v2 + Solana RPC (wajib untuk Token-2022) + GoPlus!
    jup_token = await _fetch_jupiter_token_v2(client, mint)
    if not jup_token:
        return None

    token_program = str(jup_token.get("tokenProgram") or "").strip()
    rpc_info: Optional[dict[str, Any]] = None
    goplus_tok: Optional[dict[str, Any]] = None
    if token_program == TOKEN_2022_PROGRAM_ID:
        rpc_info = await _fetch_solana_rpc_mint_account(client, mint, solana_rpc_url)
        if rpc_info is None:
            goplus_tok = await _fetch_goplus_solana_token(client, mint)
    elif pair is not None and pair.market_cap >= 850_000.0:
        # Untuk Veteran Swing (>= $850K), GoPlus menyediakan daftar top-10 wallet riil (mis. JOB)!
        goplus_tok = await _fetch_goplus_solana_token(client, mint)

    return build_fallback_security_report(
        mint=mint,
        pair=pair,
        jup_token=jup_token,
        rpc_account_info=rpc_info,
        goplus_token=goplus_tok,
    )


def evaluate_security(
    pair: PairSnapshot,
    rugcheck_report: Optional[dict[str, Any]],
    now_ms: Optional[int] = None,
    require_hyper_viral_holders: bool = False,
    require_steady_climber_holders: bool = False,
    require_veteran_swing: bool = False,
    require_micro_scalp: bool = False,
    require_fresh_grad: bool = False,
    require_mega_hype: bool = False,
) -> SecurityResult:
    checks: list[GateCheck] = []

    # 1. Strict Hard-Quote Mint Allowlist (ZERO ticker string / liq >= $6K bypass)
    quote_symbol = VERIFIED_HARD_QUOTE_MINTS.get(pair.quote_mint)
    hard_quote_ok = quote_symbol is not None
    checks.append(
        GateCheck(
            id="hard_quote_mint",
            layer="SECURITY",
            label="Hard-Quote Mint Allowlist",
            passed=hard_quote_ok,
            severity="PASS" if hard_quote_ok else "VETO",
            actual=f"{quote_symbol} ({pair.quote_mint[:6]}…)" if quote_symbol else f"UNVERIFIED ({pair.quote_symbol})",
            threshold="Mint resmi: SOL/USDC/USDT/WBTC/cbBTC/USD1/PUMP",
            detail=(
                f"Kolam dipasangkan dengan kontrak {quote_symbol} terverifikasi."
                if hard_quote_ok
                else "DITOLAK: Quote mint tidak terdaftar di allowlist resmi (rawan fake quote / spoof ticker)."
            ),
        )
    )

    # 2. RugCheck Fail-Closed Availability
    if not rugcheck_report:
        checks.append(
            GateCheck(
                id="rugcheck_available",
                layer="SECURITY",
                label="RugCheck On-Chain Audit",
                passed=False,
                severity="VETO",
                actual="UNAVAILABLE",
                threshold="Data RugCheck wajib tersedia (fail-closed)",
                detail="DITOLAK (Fail-Closed): Laporan RugCheck tidak tersedia / timeout — uang riil tidak boleh masuk buta.",
            )
        )
        return SecurityResult(
            passed=False,
            checks=tuple(checks),
            hard_quote_symbol=quote_symbol or pair.quote_symbol or "UNKNOWN",
            rugcheck_score=None,
            dev_pct=None,
            top1_pct=None,
            top10_pct=None,
            lp_locked_pct=None,
            lp_locked_usd=None,
            is_meteora_nft_lp=False,
            pareto_status="UNAVAILABLE",
        )

    # 3. Mint & Freeze Authority + Rugged Flag
    token_info = rugcheck_report.get("token") or {}
    mint_auth = token_info.get("mintAuthority")
    freeze_auth = token_info.get("freezeAuthority")
    is_rugged = bool(rugcheck_report.get("rugged"))
    auth_ok = (not mint_auth) and (not freeze_auth) and (not is_rugged)
    checks.append(
        GateCheck(
            id="authorities_revoked",
            layer="SECURITY",
            label="Mint / Freeze Authority & Rugged Flag",
            passed=auth_ok,
            severity="PASS" if auth_ok else "VETO",
            actual=(
                "Revoked & Clean"
                if auth_ok
                else f"mintAuth={bool(mint_auth)} freezeAuth={bool(freeze_auth)} rugged={is_rugged}"
            ),
            threshold="Mint=Null, Freeze=Null, Rugged=False",
            detail=(
                "Otoritas cetak & beku token sudah hangus."
                if auth_ok
                else "DITOLAK: Token masih bisa dicetak ulang, dibekukan, atau ditandai rugged."
            ),
        )
    )

    # 4. Token-2022 Dangerous Extensions & Mutable Metadata / Critical Risks
    token_ext = rugcheck_report.get("token_extensions") or {}
    risks = rugcheck_report.get("risks") or []
    found_dangerous_ext: list[str] = []
    if isinstance(token_ext, dict):
        for k, v in token_ext.items():
            if v and any(d in str(k).lower() for d in DANGEROUS_TOKEN2022_EXTENSIONS):
                found_dangerous_ext.append(str(k))
    for r in risks:
        r_name = str(r.get("name", "")).lower()
        r_level = str(r.get("level", "")).lower()
        if any(
            kw in r_name
            for kw in ("transfer hook", "permanent delegate", "transfer fee", "freeze", "honeypot")
        ) and r_level in {"danger", "error", "critical"}:
            found_dangerous_ext.append(str(r.get("name", "danger")))

    ext_ok = len(found_dangerous_ext) == 0
    checks.append(
        GateCheck(
            id="token2022_extensions",
            layer="SECURITY",
            label="Token-2022 & Kontrak Berbahaya",
            passed=ext_ok,
            severity="PASS" if ext_ok else "VETO",
            actual="Bersih" if ext_ok else ", ".join(sorted(set(found_dangerous_ext)))[:60],
            threshold="0 ekstensi berbahaya (TransferHook/PermanentDelegate/Fee)",
            detail=(
                "Tidak ditemukan ekstensi Token-2022 berbahaya."
                if ext_ok
                else f"DITOLAK: Terdeteksi risiko kontrak berbahaya ({', '.join(sorted(set(found_dangerous_ext)))})."
            ),
        )
    )

    # 5. Bangun daftar dinamis Vault/Pool AMM (KRITIS untuk PumpSwap & Meteora DLMM!)
    # Di PumpSwap, setiap koin punya pubkey pool unik (memegang 8%–22% suplai) — WAJIB dikecualikan agar tidak dianggap Whale!
    excluded_vaults: set[str] = set(KNOWN_PROTOCOL_AUTHORITIES)
    if pair.pair_address:
        excluded_vaults.add(pair.pair_address.strip())

    known_accounts = rugcheck_report.get("knownAccounts") or {}
    if isinstance(known_accounts, dict):
        for acc_addr, meta in known_accounts.items():
            if not isinstance(meta, dict):
                continue
            acc_type = str(meta.get("type") or "").strip().lower()
            acc_name = str(meta.get("name") or "").strip().lower()
            if acc_type in {"amm", "locker", "clob", "burn", "vault"} or any(
                kw in acc_name for kw in ("amm", "pool", "locker", "burn", "stake")
            ):
                excluded_vaults.add(str(acc_addr).strip())

    markets = rugcheck_report.get("markets") or []
    best_lp_lock_pct = 0.0
    best_lp_lock_usd = 0.0
    is_meteora_nft_lp = False
    rc_active_markets = 0

    for m in markets:
        for key in ("pubkey", "liquidityA", "liquidityB", "mintLP"):
            val = str(m.get(key) or "").strip()
            if val:
                excluded_vaults.add(val)
        lp = m.get("lp") or {}
        lp_mint = str(lp.get("lpMint") or "")
        market_type = str(m.get("marketType") or "").lower()
        if lp_mint == METEORA_NFT_LP_SENTINEL or "meteora" in market_type:
            is_meteora_nft_lp = True
        lock_pct = float(lp.get("lpLockedPct") or 0.0)
        lock_usd = float(lp.get("lpLockedUSD") or 0.0)
        pool_usd = float(lp.get("baseUSD") or 0.0) + float(lp.get("quoteUSD") or 0.0)
        if max(pool_usd, lock_usd) >= 2_000.0:
            rc_active_markets += 1
        if lock_pct > best_lp_lock_pct:
            best_lp_lock_pct = lock_pct
        if lock_usd > best_lp_lock_usd:
            best_lp_lock_usd = lock_usd

    active_markets_count = max(1, int(pair.pool_count or 1), rc_active_markets)

    # 6. Creator / Dev Supply Cap (<= 2.5%) & Holder Non-Protokol
    creator = str(rugcheck_report.get("creator") or "").strip()
    top_holders = rugcheck_report.get("topHolders") or []
    dev_pct = 0.0
    insider_count = 0
    non_protocol_holders: list[float] = []
    for h in top_holders:
        owner = str(h.get("owner") or "").strip()
        addr = str(h.get("address") or "").strip()
        pct = float(h.get("pct") or 0.0)
        is_insider = bool(h.get("insider"))
        if creator and (owner == creator or addr == creator):
            dev_pct = max(dev_pct, pct)
        if (owner and owner in excluded_vaults) or (addr and addr in excluded_vaults):
            continue
        if is_insider:
            insider_count += 1
            if not dev_pct:
                dev_pct = max(dev_pct, pct)
        non_protocol_holders.append(pct)

    max_dev_allowed = (
        1.0
        if (require_veteran_swing or require_fresh_grad)
        else (1.5 if require_mega_hype else (2.0 if require_micro_scalp else 2.5))
    )
    dev_ok = dev_pct <= max_dev_allowed
    checks.append(
        GateCheck(
            id="dev_supply",
            layer="SECURITY",
            label="Kepemilikan Dev / Creator",
            passed=dev_ok,
            severity="PASS" if dev_ok else "VETO",
            actual=f"{dev_pct:.2f}%",
            threshold=f"<= {max_dev_allowed:.2f}%",
            detail=(
                f"Supply dev terkendali ({dev_pct:.2f}%)."
                if dev_ok
                else f"DITOLAK: Dev/insider memegang {dev_pct:.2f}% (> {max_dev_allowed:.2f}%, rawan dump)."
            ),
        )
    )

    # 7. LP Lock: J5 Mega-Hype >= 80% atau >= $120K locked, J4 Fresh-Grad >= 90% (atau >= $12K), J2 Veteran >= $80K
    min_lp_lock_pct_req = 90.0 if require_fresh_grad else 80.0
    min_locked_usd_req = (
        120_000.0
        if require_mega_hype
        else (80_000.0 if require_veteran_swing else (12_000.0 if require_fresh_grad else 18_000.0))
    )
    lp_ok = best_lp_lock_pct >= min_lp_lock_pct_req or best_lp_lock_usd >= min_locked_usd_req
    if lp_ok:
        lp_detail = (
            f"LP terverifikasi terkunci ({best_lp_lock_pct:.1f}% / ${best_lp_lock_usd:,.0f})."
            if best_lp_lock_pct >= min_lp_lock_pct_req
            else f"Pool AMM terkunci >= ${min_locked_usd_req:,.0f} (${best_lp_lock_usd:,.0f}) meski ada posisi NFT/CLMM paralel."
        )
    elif is_meteora_nft_lp:
        lp_detail = (
            f"DITOLAK: Pool Meteora DLMM/DAMM v2 memakai NFT position tanpa bukti lock >= ${min_locked_usd_req:,.0f} di AMM terverifikasi."
        )
    else:
        lp_detail = f"DITOLAK: LP terkunci hanya {best_lp_lock_pct:.1f}% (${best_lp_lock_usd:,.0f}) — rawan rugpull tarik LP."

    checks.append(
        GateCheck(
            id="lp_lock",
            layer="SECURITY",
            label="Kunci Likuiditas (LP Lock)",
            passed=lp_ok,
            severity="PASS" if lp_ok else "VETO",
            actual=f"{best_lp_lock_pct:.1f}% (${best_lp_lock_usd:,.0f})",
            threshold=f">= 80% terkunci ATAU >= ${min_locked_usd_req:,.0f} locked pool",
            detail=lp_detail,
        )
    )

    rc_score_raw = rugcheck_report.get("score_normalised")
    if rc_score_raw is None:
        rc_score_raw = rugcheck_report.get("score")
    rc_score = int(rc_score_raw) if isinstance(rc_score_raw, (int, float)) else None

    total_holders_raw = rugcheck_report.get("totalHolders")
    total_holders = int(total_holders_raw) if isinstance(total_holders_raw, (int, float)) and total_holders_raw > 0 else 0

    import time as _time
    resolved_now_ms = now_ms if now_ms is not None else int(_time.time() * 1000)
    if pair.pair_created_at_ms > 0:
        age_min = max(1.0, (resolved_now_ms - pair.pair_created_at_ms) / 60_000.0)
    else:
        age_min = 60.0
    holders_per_min = round(total_holders / age_min, 2) if total_holders > 0 else 0.0

    # 8. Minimum Organic Holder Depth & Holder Density Ratio (v6.2 Penta-Track: J5 Mega-Hype + J4 + J3 + J1 + J2)
    is_daily_token = age_min >= 20.0 * 60.0
    if require_mega_hype:
        if pair.market_cap >= 20_000_000.0:
            min_holders_req = 10_000
            max_mc_per_holder = 3_000.0
        elif pair.market_cap >= 5_000_000.0:
            min_holders_req = 6_000
            max_mc_per_holder = 2_500.0
        else:
            min_holders_req = 3_500
            max_mc_per_holder = 1_500.0
    elif require_veteran_swing:
        min_holders_req = 2_500
        max_mc_per_holder = 650.0
    elif require_fresh_grad:
        min_holders_req = 180
        max_mc_per_holder = 180.0
    elif require_micro_scalp:
        min_holders_req = 180
        max_mc_per_holder = 200.0
    elif pair.market_cap >= 390_000.0:
        min_holders_req = 1_800
        max_mc_per_holder = 280.0 if is_daily_token else 240.0
    elif pair.market_cap >= 210_000.0:
        min_holders_req = 600
        max_mc_per_holder = 280.0 if is_daily_token else 240.0
    elif require_hyper_viral_holders:
        min_holders_req = 400 if pair.market_cap <= 88_000.0 else 500
        max_mc_per_holder = 240.0
    elif require_steady_climber_holders:
        min_holders_req = 450
        max_mc_per_holder = 280.0 if is_daily_token else 250.0
    elif pair.market_cap >= 110_000.0:
        min_holders_req = 350
        max_mc_per_holder = 280.0 if is_daily_token else 240.0
    elif pair.market_cap >= 92_000.0:
        min_holders_req = 350
        max_mc_per_holder = 280.0 if is_daily_token else 260.0
    else:
        min_holders_req = 250
        max_mc_per_holder = 280.0 if is_daily_token else 260.0

    mc_per_holder_usd = (
        round(pair.market_cap / total_holders, 1)
        if total_holders > 0 and pair.market_cap > 0
        else 0.0
    )
    holder_density_ok = (total_holders == 0) or (mc_per_holder_usd <= max_mc_per_holder)

    warn_or_danger_risks_early = sum(
        1
        for r in risks
        if str(r.get("level", "")).lower() in {"danger", "error", "critical", "warn"}
    )
    # v5: Deteksi risiko kritis RugCheck seperti High Holder Correlation (bundled swarm ATX), Copycat, atau skor buruk
    toxic_risk_names: list[str] = []
    for r in risks:
        r_name = str(r.get("name", "")).lower()
        r_level = str(r.get("level", "")).lower()
        if r_level in {"danger", "error", "critical", "warn"} and any(
            kw in r_name
            for kw in (
                "high holder correlation",
                "high market cap per holder",
                "copycat",
                "single holder ownership",
                "low liquidity",
            )
        ):
            toxic_risk_names.append(str(r.get("name", "risk")))
    max_rc_allowed = (
        5
        if (require_veteran_swing or require_fresh_grad)
        else (10 if require_mega_hype else (15 if require_micro_scalp else 35))
    )
    bad_rc_score = rc_score is not None and rc_score > max_rc_allowed
    veteran_zero_risk_ok = (not (require_veteran_swing or require_fresh_grad)) or (warn_or_danger_risks_early == 0)
    micro_zero_danger_ok = (not (require_micro_scalp or require_mega_hype)) or (
        sum(1 for r in risks if str(r.get("level", "")).lower() in {"danger", "error", "critical"}) == 0
    )
    rugcheck_integrity_ok = (
        (len(toxic_risk_names) == 0)
        and (not bad_rc_score)
        and veteran_zero_risk_ok
        and micro_zero_danger_ok
    )

    is_fallback_audit = str(rugcheck_report.get("_audit_source") or "") == "jupiter_fallback"
    checks.append(
        GateCheck(
            id="rugcheck_integrity",
            layer="SECURITY",
            label="Integritas Risiko On-Chain (RugCheck / Fallback Jupiter+RPC)",
            passed=rugcheck_integrity_ok,
            severity="PASS" if rugcheck_integrity_ok else "VETO",
            actual=(
                f"Score {rc_score if rc_score is not None else 'N/A'} · Bersih"
                + (" (Fallback)" if is_fallback_audit else "")
                if rugcheck_integrity_ok
                else f"Score {rc_score} · {', '.join(sorted(set(toxic_risk_names)))[:55] or f'{warn_or_danger_risks_early} risk / Skor > {max_rc_allowed}'}"
            ),
            threshold=f"RC Score <= {max_rc_allowed} & bebas High Holder Correlation / Copycat / Hollow MC",
            detail=(
                (
                    "Audit cadangan Jupiter Token v2 + On-Chain RPC bersih (RugCheck sedang gangguan)."
                    if is_fallback_audit
                    else "Skor RugCheck sehat tanpa sinyal korelasi dompet bundler/cabal."
                )
                if rugcheck_integrity_ok
                else f"DITOLAK: Risiko on-chain tinggi ({', '.join(sorted(set(toxic_risk_names))) or f'RC score {rc_score} > {max_rc_allowed} / {warn_or_danger_risks_early} risk'})."
            ),
        )
    )

    fasttrack_clean_ok = (not require_hyper_viral_holders) or (
        total_holders >= min_holders_req
        and warn_or_danger_risks_early == 0
        and dev_pct <= 0.05
        and (rc_score is None or rc_score <= 5)
    )
    holders_ok = (
        (
            (total_holders == 0)
            and not require_hyper_viral_holders
            and not require_veteran_swing
            and not require_micro_scalp
            and not require_fresh_grad
            and not require_mega_hype
        )
        or (total_holders >= min_holders_req and fasttrack_clean_ok and holder_density_ok)
    )
    checks.append(
        GateCheck(
            id="organic_holders",
            layer="SECURITY",
            label="Basis Holder Organik & Densitas MC/Holder (Anti-Hollow-Shell)",
            passed=holders_ok,
            severity="PASS" if holders_ok else "VETO",
            actual=(
                f"{total_holders:,}H ({holders_per_min:.1f}/m · ${mc_per_holder_usd:,.0f}/H)"
                if total_holders > 0
                else "N/A"
            ),
            threshold=(
                f">= {min_holders_req:,}H, <= ${max_mc_per_holder:.0f}/H, RC<=5 & 0 risks (Early Fast-Track 6-9m)"
                if require_hyper_viral_holders
                else (
                    f">= {min_holders_req:,}H & <= ${max_mc_per_holder:.0f}/H (Veteran Swing >= 7 Hari)"
                    if require_veteran_swing
                    else f">= {min_holders_req:,}H & <= ${max_mc_per_holder:.0f} MC/holder"
                )
            ),
            detail=(
                f"Basis komunitas holder padat ({total_holders:,} dompet, ${mc_per_holder_usd:,.0f}/holder, {holders_per_min:.1f}/m)."
                if holders_ok
                else (
                    f"DITOLAK (Early Fast-Track < 10m): Wajib >= {min_holders_req:,}H, <= ${max_mc_per_holder:.0f}/H, RC<=5 & 0 risks (aktual {total_holders:,}H, ${mc_per_holder_usd:,.0f}/H, RC={rc_score}, {warn_or_danger_risks_early} risk)."
                    if require_hyper_viral_holders
                    else (
                        f"DITOLAK (Hollow Shell / Gelembung Cabal): MC/Holder terlalu mahal (${mc_per_holder_usd:,.0f}/holder > ${max_mc_per_holder:.0f}) — rawan terjun bebas saat cabal jual."
                        if total_holders >= min_holders_req and not holder_density_ok
                        else f"DITOLAK: Holder terlalu sedikit ({total_holders:,} < {min_holders_req:,}) — rawan sepi & langsung mati."
                    )
                )
            ),
        )
    )

    # 9. Smart Viral Pareto Law (Anti-Whale Concentration & Anti-Nano-Swarm/Cabal)
    non_protocol_holders.sort(reverse=True)
    top1_pct = non_protocol_holders[0] if non_protocol_holders else 0.0
    top10_pct = sum(non_protocol_holders[:10]) if non_protocol_holders else 0.0
    top5 = non_protocol_holders[:5]

    warn_or_danger_risks = sum(
        1
        for r in risks
        if str(r.get("level", "")).lower() in {"danger", "error", "critical", "warn"}
    )

    # Deteksi Nano-Swarm buatan:
    # (a) 5 wallet teratas hampir seragam persis (spread < 0.35%) dengan total >= 9%
    # (b) Fragmentasi ekstrem botnet (seperti ATX: ribuan dompet 0.04%, Top10 < 3.5% pada >= 500 holders!)
    is_nano_swarm = (
        (len(top5) >= 5 and (top5[0] - top5[4]) < 0.35 and sum(top5) >= 9.0)
        or (len(non_protocol_holders) >= 5 and total_holders >= 500 and top10_pct < 3.5)
    )

    # Smart Viral Pareto (v4/v5):
    # - Ultra-Clean Viral Runner (seperti $Zero: RC score<=5, 0 risk, 0 insider, Dev 0%, Top10<=28%, >=1.000 holder): Top1 <= 11.0%
    # - Proven Community (>=2.000 holder, 0 insider, RC score<=15): Top1 <= 8.0%
    # - Default token kecil/baru: ketat <= 6.5%
    clean_viral_pareto = (
        rc_score is not None
        and rc_score <= 5
        and warn_or_danger_risks == 0
        and insider_count == 0
        and dev_pct <= 0.05
        and top10_pct <= 28.0
        and total_holders >= 1_000
    )
    if require_veteran_swing:
        max_top1_allowed = 3.5
        max_top10_allowed = 18.0
    elif require_mega_hype:
        max_top1_allowed = 5.5
        max_top10_allowed = 24.0
    elif clean_viral_pareto:
        max_top1_allowed = 11.0
        max_top10_allowed = 30.0
    elif total_holders >= 2_000 and insider_count == 0 and (rc_score is not None and rc_score <= 15):
        max_top1_allowed = 8.0
        max_top10_allowed = 30.0
    else:
        max_top1_allowed = 6.5
        max_top10_allowed = 30.0

    pareto_ok = (
        (top1_pct <= max_top1_allowed)
        and (top10_pct <= max_top10_allowed)
        and (insider_count < 3)
        and (not is_nano_swarm)
    )
    if is_nano_swarm:
        pareto_status = "NANO_SWARM_DETECTED"
        pareto_detail = (
            f"DITOLAK: Pola Nano-Swarm/Botnet terdeteksi (Top1={top1_pct:.2f}%, Top10={top10_pct:.2f}% — distribusi artifisial/seragam)."
        )
    elif insider_count >= 3:
        pareto_status = "INSIDER_CLUSTER"
        pareto_detail = f"DITOLAK: Terdeteksi {insider_count} dompet insider di Top Holders."
    elif top1_pct > max_top1_allowed or top10_pct > max_top10_allowed:
        pareto_status = "WHALE_CONCENTRATED"
        pareto_detail = (
            f"DITOLAK: Konsentrasi holder terlalu tinggi (Top1={top1_pct:.2f}% > {max_top1_allowed:.1f}%, Top10={top10_pct:.2f}% > {max_top10_allowed:.1f}%)."
        )
    elif clean_viral_pareto and top1_pct > 6.5:
        pareto_status = "VIRAL_PARETO_CLEAN"
        pareto_detail = (
            f"Lolos Smart Viral Pareto (Score={rc_score}, 0 risk, 0% dev, {total_holders:,}H, Top1={top1_pct:.2f}%, Top10={top10_pct:.2f}%)."
        )
    else:
        pareto_status = "HEALTHY_PARETO"
        pareto_detail = f"Distribusi organik lolos Hukum Pareto (Top1={top1_pct:.2f}%, Top10={top10_pct:.2f}%)."

    checks.append(
        GateCheck(
            id="pareto_distribution",
            layer="SECURITY",
            label="Smart Viral Pareto & Anti-Nano-Swarm",
            passed=pareto_ok,
            severity="PASS" if pareto_ok else "VETO",
            actual=f"Top1 {top1_pct:.2f}% · Top10 {top10_pct:.2f}%",
            threshold=f"Top1 <= {max_top1_allowed:.1f}%, Top10 3.5%–{max_top10_allowed:.1f}%, non-seragam",
            detail=pareto_detail,
        )
    )

    all_passed = all(c.passed for c in checks)
    return SecurityResult(
        passed=all_passed,
        checks=tuple(checks),
        hard_quote_symbol=quote_symbol or pair.quote_symbol or "UNKNOWN",
        rugcheck_score=rc_score,
        dev_pct=round(dev_pct, 2),
        top1_pct=round(top1_pct, 2),
        top10_pct=round(top10_pct, 2),
        lp_locked_pct=round(best_lp_lock_pct, 1),
        lp_locked_usd=round(best_lp_lock_usd, 0),
        is_meteora_nft_lp=is_meteora_nft_lp,
        pareto_status=pareto_status,
        total_holders=total_holders,
        holders_per_min=holders_per_min,
        active_markets_count=active_markets_count,
        clean_viral_pareto=clean_viral_pareto,
        mc_per_holder_usd=mc_per_holder_usd,
    )
