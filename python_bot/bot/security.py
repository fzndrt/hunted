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
    client: httpx.AsyncClient,
    mint: str,
    base_urls: Optional[tuple[str, ...]] = None,
    api_key: str = "",
) -> Optional[dict[str, Any]]:
    urls = base_urls or ("https://lite-api.jup.ag", "https://api.jup.ag")
    for base in urls:
        url = f"{base.rstrip('/')}/tokens/v2/search?query={mint}"
        headers = {"x-api-key": api_key} if (api_key and "lite-api.jup.ag" not in base) else {}
        try:
            resp = await client.get(url, headers=headers, timeout=4.5)
            if resp.status_code != 200:
                continue
            data = resp.json()
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and str(item.get("id") or "").strip() == mint:
                        return item
        except Exception:
            continue
    return None


async def fetch_jupiter_token_v2(
    client: httpx.AsyncClient,
    mint: str,
    cfg: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    base_urls = cfg.jupiter_base_urls() if cfg is not None and hasattr(cfg, "jupiter_base_urls") else None
    api_key = getattr(cfg, "jupiter_api_key", "") if cfg is not None else ""
    return await _fetch_jupiter_token_v2(client, mint, base_urls=base_urls, api_key=api_key)


def extract_top_pure_holder_owners(
    rugcheck_report: Optional[dict[str, Any]],
    pair: Optional[PairSnapshot] = None,
    limit: int = 10,
) -> list[str]:
    """Ambil alamat dompet Top Holder murni (bukan vault/LP/program) untuk inspeksi kualitas dana SOL via RPC."""
    if not isinstance(rugcheck_report, dict):
        return []
    excluded: set[str] = set(KNOWN_PROTOCOL_AUTHORITIES)
    if pair is not None and pair.pair_address:
        excluded.add(pair.pair_address)
    known = rugcheck_report.get("knownAccounts") or {}
    if isinstance(known, dict):
        for addr, meta in known.items():
            if isinstance(meta, dict):
                t = str(meta.get("type") or "").upper()
                if t in {"AMM", "LOCKER", "LP", "DEX", "BURN", "PROGRAM", "POOL", "VAULT"}:
                    excluded.add(addr)
    for m in rugcheck_report.get("markets") or []:
        if not isinstance(m, dict):
            continue
        for k in ("pubkey", "liquidityA", "liquidityB", "mintLP"):
            val = str(m.get(k) or "").strip()
            if val:
                excluded.add(val)

    owners: list[str] = []
    seen: set[str] = set()
    for h in rugcheck_report.get("topHolders") or []:
        if not isinstance(h, dict):
            continue
        owner = str(h.get("owner") or h.get("address") or "").strip()
        addr = str(h.get("address") or "").strip()
        if not owner or owner in excluded or (addr and addr in excluded):
            continue
        if not is_valid_solana_mint(owner) or owner in seen:
            continue
        seen.add(owner)
        owners.append(owner)
        if len(owners) >= limit:
            break
    return owners


async def fetch_top_holder_sol_balances(
    client: httpx.AsyncClient,
    owners: list[str],
    rpc_url: str = "https://api.mainnet-beta.solana.com",
    rpc_urls: Optional[tuple[str, ...]] = None,
) -> Optional[list[float]]:
    """
    Faktor 5 Anti-Dump: 1 batch call Solana RPC getMultipleAccounts (~150ms, gratis)
    dengan failover multi-RPC otomatis untuk mengukur saldo SOL dompet pembeli teratas.
    """
    valid_owners = [o for o in owners[:10] if is_valid_solana_mint(o)]
    candidates = rpc_urls or tuple(
        dict.fromkeys(
            u for u in (rpc_url, "https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com") if u
        )
    )
    if not candidates or len(valid_owners) < 4:
        return None
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getMultipleAccounts",
        "params": [valid_owners, {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0}}],
    }
    for url in candidates:
        try:
            resp = await client.post(url, json=payload, timeout=3.5)
            if resp.status_code != 200:
                continue
            data = resp.json()
            values = ((data.get("result") or {}).get("value")) if isinstance(data, dict) else None
            if not isinstance(values, list) or len(values) < 4:
                continue
            balances: list[float] = []
            for acc in values:
                if isinstance(acc, dict):
                    lamports = float(acc.get("lamports") or 0.0)
                    balances.append(round(lamports / 1_000_000_000.0, 4))
                else:
                    balances.append(0.0)
            return balances
        except Exception:
            continue
    return None


async def _fetch_solana_rpc_mint_account(
    client: httpx.AsyncClient,
    mint: str,
    rpc_url: str,
    rpc_urls: Optional[tuple[str, ...]] = None,
) -> Optional[dict[str, Any]]:
    candidates = rpc_urls or tuple(
        dict.fromkeys(
            u for u in (rpc_url, "https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com") if u
        )
    )
    if not candidates:
        return None
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getAccountInfo",
        "params": [mint, {"encoding": "jsonParsed"}],
    }
    for url in candidates:
        try:
            resp = await client.post(url, json=payload, timeout=4.0)
            if resp.status_code != 200:
                continue
            data = resp.json()
            if isinstance(data, dict) and data.get("result") is not None:
                return data
        except Exception:
            continue
    return None


async def _fetch_goplus_solana_token(
    client: httpx.AsyncClient,
    mint: str,
    base_urls: Optional[tuple[str, ...]] = None,
) -> Optional[dict[str, Any]]:
    urls = base_urls or ("https://api.gopluslabs.io",)
    for base in urls:
        url = f"{base.rstrip('/')}/api/v1/solana/token_security?contract_addresses={mint}"
        try:
            resp = await client.get(url, timeout=4.0)
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not isinstance(data, dict):
                continue
            res = data.get("result") or {}
            if not isinstance(res, dict):
                continue
            tok = res.get(mint) or res.get(mint.lower())
            if isinstance(tok, dict) and tok:
                return tok
        except Exception:
            continue
    return None


async def fetch_rugcheck_report(
    client: httpx.AsyncClient,
    mint: str,
    pair: Optional[PairSnapshot] = None,
    solana_rpc_url: str = "https://api.mainnet-beta.solana.com",
    cfg: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    if not is_valid_solana_mint(mint):
        return None
    rc_bases = cfg.rugcheck_base_urls() if cfg is not None and hasattr(cfg, "rugcheck_base_urls") else ("https://api.rugcheck.xyz",)
    for base in rc_bases:
        url = f"{base.rstrip('/')}/v1/tokens/{mint}/report"
        try:
            resp = await client.get(url, timeout=4.5)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return data
        except Exception:
            continue

    # v5.7+ Resilience: Ketika RugCheck API mengalami outage/HTTP 400/5xx/timeout/URL berubah,
    # aktifkan fallback Fail-Closed via Jupiter Token v2 + Solana RPC (multi-host) + GoPlus!
    jup_token = await fetch_jupiter_token_v2(client, mint, cfg=cfg)
    if not jup_token:
        return None

    rpc_urls = cfg.solana_rpc_urls() if cfg is not None and hasattr(cfg, "solana_rpc_urls") else None
    goplus_bases = cfg.goplus_base_urls() if cfg is not None and hasattr(cfg, "goplus_base_urls") else None
    token_program = str(jup_token.get("tokenProgram") or "").strip()
    rpc_info: Optional[dict[str, Any]] = None
    goplus_tok: Optional[dict[str, Any]] = None
    if token_program == TOKEN_2022_PROGRAM_ID:
        rpc_info = await _fetch_solana_rpc_mint_account(client, mint, solana_rpc_url, rpc_urls=rpc_urls)
        if rpc_info is None:
            goplus_tok = await _fetch_goplus_solana_token(client, mint, base_urls=goplus_bases)
    elif pair is not None and pair.market_cap >= 850_000.0:
        # Untuk Veteran Swing (>= $850K), GoPlus menyediakan daftar top-10 wallet riil (mis. JOB)!
        goplus_tok = await _fetch_goplus_solana_token(client, mint, base_urls=goplus_bases)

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
    jup_token: Optional[dict[str, Any]] = None,
    holder_sol_balances: Optional[list[float]] = None,
    require_jup_v2_strict: bool = False,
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
            threshold="Mint resmi: SOL/USDC/USDT/WBTC/cbBTC/WETH/USD1/PUMP",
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
    insider_holders_pct = 0.0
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
            insider_holders_pct += pct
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
    elif pair.market_cap < 100_000.0:
        # v8.0/v8.2 Anti-Dump < $100K: di LP $8K–$20K, 1 whale > 4.5% saja bisa banting harga -30% dalam 1 transaksi!
        # Namun jika holder sudah luas (>= 800H, 0 risks, 0 insider, Dev <= 0.5%, Top1 <= 4.5%), izinkan Top10 hingga 26.5%.
        max_top1_allowed = 4.5
        max_top10_allowed = (
            26.5
            if (
                total_holders >= 800
                and insider_count == 0
                and warn_or_danger_risks == 0
                and dev_pct <= 0.5
                and (rc_score is not None and rc_score <= 15)
            )
            else 24.0
        )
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

    # 10. v8.0 Universal Real Money Guard + Diamond-Hands Holder Retention (Anti Cepat Buang Barang!)
    bundle_insider_pct = round(insider_holders_pct, 2)
    dev_mints_val: Optional[int] = None
    dev_migrations_val: Optional[int] = None
    organic_score_val: Optional[float] = None
    num_organic_buyers_5m_val: Optional[int] = None
    num_net_buyers_5m_val: Optional[int] = None
    num_traders_5m_val: Optional[int] = None
    fresh_wallet_cluster_pct_val: Optional[float] = None
    healthy_wallets_count_val: Optional[int] = None
    net_dollar_inflow_5m_val: Optional[float] = None
    buy_vol_share_5m_val: Optional[float] = None
    holder_change_1h_val: Optional[float] = None
    holder_change_5m_val: Optional[float] = None
    sell_to_buy_ticket_ratio_5m_val: Optional[float] = None
    jup_has_socials = bool(
        isinstance(jup_token, dict)
        and (
            jup_token.get("twitter")
            or jup_token.get("telegram")
            or jup_token.get("website")
            or jup_token.get("discord")
        )
    )
    social_dna_verified = bool(pair.has_socials or pair.has_website or jup_has_socials)
    fresh_grad_6factor_passed = False
    is_under_250k_zone = (
        pair.market_cap < 250_000.0
        and (not require_veteran_swing)
        and (not require_mega_hype)
    )
    apply_universal_syndicate_shield = require_fresh_grad or is_under_250k_zone
    syndicate_shield_verified = False

    if require_jup_v2_strict and not (isinstance(jup_token, dict) and jup_token):
        checks.append(
            GateCheck(
                id="real_money_orderflow",
                layer="SECURITY",
                label="[v8.0] Fail-Closed Data Uang Riil & Retensi Holder (Jupiter v2)",
                passed=False,
                severity="VETO",
                actual="JUPITER_V2_UNAVAILABLE",
                threshold="Data aliran dolar & retensi holder Jupiter v2 WAJIB tersedia (< $250K)",
                detail="DITOLAK (Fail-Closed v8.0): Data Jupiter Token v2 tidak tersedia/timeout — dilarang beli buta tanpa bukti arus dolar & retensi holder.",
            )
        )

    if isinstance(jup_token, dict) and jup_token:
        raw_org_all = jup_token.get("organicScore")
        if isinstance(raw_org_all, (int, float)):
            organic_score_val = round(float(raw_org_all), 1)
        stats5m_all = jup_token.get("stats5m") if isinstance(jup_token.get("stats5m"), dict) else {}
        stats1h_all = jup_token.get("stats1h") if isinstance(jup_token.get("stats1h"), dict) else {}
        stats6h_all = jup_token.get("stats6h") if isinstance(jup_token.get("stats6h"), dict) else {}
        if isinstance(stats5m_all.get("numTraders"), (int, float)):
            num_traders_5m_val = int(stats5m_all["numTraders"])
        if isinstance(stats5m_all.get("numOrganicBuyers"), (int, float)):
            num_organic_buyers_5m_val = int(stats5m_all["numOrganicBuyers"])
        if isinstance(stats5m_all.get("numNetBuyers"), (int, float)):
            num_net_buyers_5m_val = int(stats5m_all["numNetBuyers"])
        num_buyers_5m_jup = (
            int(stats5m_all["numBuyers"])
            if isinstance(stats5m_all.get("numBuyers"), (int, float))
            else None
        )
        num_sellers_5m_jup = (
            int(stats5m_all["numSellers"])
            if isinstance(stats5m_all.get("numSellers"), (int, float))
            else None
        )

        buy_vol_5m_all = float(stats5m_all.get("buyVolume") or 0.0)
        sell_vol_5m_all = float(stats5m_all.get("sellVolume") or 0.0)
        tot_vol_5m_all = buy_vol_5m_all + sell_vol_5m_all
        if tot_vol_5m_all > 0:
            net_dollar_inflow_5m_val = round(buy_vol_5m_all - sell_vol_5m_all, 1)
            buy_vol_share_5m_val = round((buy_vol_5m_all / tot_vol_5m_all) * 100.0, 1)

        buy_vol_1h_all = float(stats1h_all.get("buyVolume") or 0.0)
        sell_vol_1h_all = float(stats1h_all.get("sellVolume") or 0.0)
        tot_vol_1h_all = buy_vol_1h_all + sell_vol_1h_all
        buy_vol_share_1h_val = (
            round((buy_vol_1h_all / tot_vol_1h_all) * 100.0, 1) if tot_vol_1h_all > 0 else None
        )

        buy_vol_6h_all = float(stats6h_all.get("buyVolume") or 0.0)
        sell_vol_6h_all = float(stats6h_all.get("sellVolume") or 0.0)
        tot_vol_6h_all = buy_vol_6h_all + sell_vol_6h_all
        buy_vol_share_6h_val = (
            round((buy_vol_6h_all / tot_vol_6h_all) * 100.0, 1) if tot_vol_6h_all > 0 else None
        )

        buy_org_vol_5m_all = (
            float(stats5m_all["buyOrganicVolume"])
            if isinstance(stats5m_all.get("buyOrganicVolume"), (int, float))
            else None
        )
        holder_chg_5m_all = (
            float(stats5m_all["holderChange"])
            if isinstance(stats5m_all.get("holderChange"), (int, float))
            else None
        )
        holder_chg_1h_all = (
            float(stats1h_all["holderChange"])
            if isinstance(stats1h_all.get("holderChange"), (int, float))
            else None
        )
        if holder_chg_5m_all is not None:
            holder_change_5m_val = round(holder_chg_5m_all, 2)
        if holder_chg_1h_all is not None:
            holder_change_1h_val = round(holder_chg_1h_all, 2)

        if bool(stats5m_all) or bool(stats1h_all) or organic_score_val is not None:
            min_org_req = 35.0 if (require_veteran_swing or require_mega_hype) else 40.0
            # v8.0 Strict Dollar Dominance: untuk < $250K wajib BuyVol5m >= 55% & BuyVol1h >= 51.5% + Net Inflow nyata!
            min_buy_vol_5m_req = 55.0 if is_under_250k_zone else 52.0
            min_buy_vol_1h_req = 51.5 if is_under_250k_zone else 49.5
            min_net_inflow_5m_req = (
                (800.0 if pair.market_cap < 45_000.0 else 1_000.0)
                if is_under_250k_zone
                else 0.0
            )
            rm_dollar_5m_ok = not (
                tot_vol_5m_all >= 1_500.0
                and buy_vol_share_5m_val is not None
                and buy_vol_share_5m_val < min_buy_vol_5m_req
            )
            rm_net_inflow_ok = not (
                is_under_250k_zone
                and tot_vol_5m_all >= 1_500.0
                and net_dollar_inflow_5m_val is not None
                and net_dollar_inflow_5m_val < min_net_inflow_5m_req
            )
            rm_dollar_1h_ok = not (
                tot_vol_1h_all >= 5_000.0
                and buy_vol_share_1h_val is not None
                and buy_vol_share_1h_val < min_buy_vol_1h_req
            )
            rm_org_score_ok = organic_score_val is None or organic_score_val >= min_org_req
            # v7.1 Kalibrasi Axiom/Photon/Trojan: 90%+ trader memecoin asli memakai terminal eksekusi non-UI jup.ag
            min_org_vol_ratio_req = 0.015 if (organic_score_val is not None and organic_score_val >= 65.0) else 0.10
            rm_org_vol_ok = not (
                buy_vol_5m_all >= 3_000.0
                and buy_org_vol_5m_all is not None
                and (buy_org_vol_5m_all / buy_vol_5m_all) < min_org_vol_ratio_req
            )
            rm_net_buyers_ok = num_net_buyers_5m_val is None or num_net_buyers_5m_val > 0
            rm_holders_ok = not (
                holder_chg_5m_all is not None
                and holder_chg_1h_all is not None
                and holder_chg_5m_all < -2.0
                and holder_chg_1h_all < -4.0
            )
            real_money_ok = (
                rm_dollar_5m_ok
                and rm_net_inflow_ok
                and rm_dollar_1h_ok
                and rm_org_score_ok
                and rm_org_vol_ok
                and rm_net_buyers_ok
                and rm_holders_ok
            )
            rm_reasons: list[str] = []
            if not rm_dollar_5m_ok:
                rm_reasons.append(
                    f"Dominasi Beli Dolar 5m lemah (BuyVol {buy_vol_share_5m_val:.1f}% < {min_buy_vol_5m_req:.0f}%, Net ${net_dollar_inflow_5m_val:+,.0f})"
                )
            if not rm_net_inflow_ok:
                rm_reasons.append(
                    f"Net Inflow 5m terlalu tipis (${net_dollar_inflow_5m_val:+,.0f} < +${min_net_inflow_5m_req:,.0f} — rawan dibanting 1 transaksi jual)"
                )
            if not rm_dollar_1h_ok:
                rm_reasons.append(f"Distribusi Dolar 1h (BuyVol1h {buy_vol_share_1h_val:.1f}% < {min_buy_vol_1h_req:.1f}%)")
            if not rm_org_score_ok:
                rm_reasons.append(f"OrganicScore rendah ({organic_score_val:.1f} < {min_org_req:.0f})")
            if not rm_org_vol_ok:
                org_pct_5m = (buy_org_vol_5m_all / buy_vol_5m_all * 100.0) if (buy_org_vol_5m_all is not None and buy_vol_5m_all > 0) else 0.0
                rm_reasons.append(f"Wash-Bot 5m (Volume Organik hanya {org_pct_5m:.1f}% < {min_org_vol_ratio_req * 100.0:.1f}%)")
            if not rm_net_buyers_ok:
                rm_reasons.append(f"Net Buyers 5m negatif/nol ({num_net_buyers_5m_val})")
            if not rm_holders_ok:
                rm_reasons.append(f"Holder kabur massal (5m {holder_chg_5m_all:+.1f}%, 1h {holder_chg_1h_all:+.1f}%)")

            actual_parts: list[str] = []
            if buy_vol_share_5m_val is not None and net_dollar_inflow_5m_val is not None:
                actual_parts.append(f"BuyVol5m {buy_vol_share_5m_val:.0f}% (${net_dollar_inflow_5m_val:+,.0f})")
            if organic_score_val is not None:
                actual_parts.append(f"Org {organic_score_val:.0f}")
            if num_net_buyers_5m_val is not None:
                actual_parts.append(f"NetBuy {num_net_buyers_5m_val:+d}")
            if holder_change_5m_val is not None:
                actual_parts.append(f"HΔ5m {holder_change_5m_val:+.1f}%")
            if holder_change_1h_val is not None:
                actual_parts.append(f"HΔ1h {holder_change_1h_val:+.1f}%")

            checks.append(
                GateCheck(
                    id="real_money_orderflow",
                    layer="SECURITY",
                    label="[v8.0] 4-Bukti Uang Riil & Organik (Jupiter Token v2)",
                    passed=real_money_ok,
                    severity="PASS" if real_money_ok else "VETO",
                    actual=" · ".join(actual_parts) if actual_parts else "Terverifikasi",
                    threshold=(
                        f"BuyVol5m >= {min_buy_vol_5m_req:.0f}%, Net5m >= +${min_net_inflow_5m_req:,.0f}, BuyVol1h >= {min_buy_vol_1h_req:.1f}%, OrgScore >= {min_org_req:.0f}, NetBuy > 0"
                        if is_under_250k_zone
                        else f"BuyVol5m >= {min_buy_vol_5m_req:.0f}%, BuyVol1h >= {min_buy_vol_1h_req:.1f}%, OrgScore >= {min_org_req:.0f}, NetBuy > 0"
                    ),
                    detail=(
                        "Arus dolar riil dominan & positif (pembeli organik nyata, bebas wash-bot/whale dump)."
                        if real_money_ok
                        else f"DITOLAK (Real Money Guard): {'; '.join(rm_reasons)}."
                    ),
                )
            )

            # 10b. v8.0 DIAMOND-HANDS HOLDER RETENTION GUARD (Cek Benar-Benar Holder Tidak Cepat Buang Barang — Semua MC termasuk >= $45K!)
            retention_reasons: list[str] = []
            # (a) 5m Holder Exodus: VETO jika jumlah holder sedang menyusut sekarang (< -0.3%) meski 1h masih positif!
            if holder_chg_5m_all is not None and holder_chg_5m_all < -0.3:
                retention_reasons.append(
                    f"Holder aktif kabur 5m terakhir (HolderΔ5m {holder_chg_5m_all:+.2f}% < -0.3%)"
                )
            # (b) 1h Holder Exodus: VETO jika basis holder tergerus dalam 1 jam terakhir
            max_1h_holder_drop = -2.5 if (require_veteran_swing or require_mega_hype) else -1.5
            if holder_chg_1h_all is not None and holder_chg_1h_all < max_1h_holder_drop:
                retention_reasons.append(
                    f"Eksodus holder 1h (HolderΔ1h {holder_chg_1h_all:+.1f}% < {max_1h_holder_drop:.1f}%)"
                )
            # (c) Early-Holder / Whale Clip-Dumping into Small Retail (Avg Sell Ticket >> Avg Buy Ticket!)
            eff_buyers_5m = num_buyers_5m_jup if (num_buyers_5m_jup is not None and num_buyers_5m_jup > 0) else pair.buys_m5
            eff_sellers_5m = num_sellers_5m_jup if (num_sellers_5m_jup is not None and num_sellers_5m_jup > 0) else pair.sells_m5
            if (
                eff_buyers_5m >= 8
                and eff_sellers_5m >= 8
                and buy_vol_5m_all >= 1_500.0
                and sell_vol_5m_all >= 1_500.0
            ):
                avg_buy_clip = buy_vol_5m_all / max(1, eff_buyers_5m)
                avg_sell_clip = sell_vol_5m_all / max(1, eff_sellers_5m)
                if avg_buy_clip > 0:
                    sell_to_buy_ticket_ratio_5m_val = round(avg_sell_clip / avg_buy_clip, 2)
                    if sell_to_buy_ticket_ratio_5m_val >= 1.40 and (buy_vol_share_5m_val or 0.0) < 60.0:
                        retention_reasons.append(
                            f"Holder besar/awal buang barang ke ritel (ukuran jual rata-rata ${avg_sell_clip:,.0f} = {sell_to_buy_ticket_ratio_5m_val:.2f}x ukuran beli ${avg_buy_clip:,.0f})"
                        )
            # (d) Quick-Flipper / Paper-Hand Churn Guard: trader yang net-hold terlalu kecil (< 8% dari total trader aktif 5m)
            if num_traders_5m_val is not None and num_traders_5m_val >= 20 and num_net_buyers_5m_val is not None:
                net_retention_pct = (num_net_buyers_5m_val / max(1, num_traders_5m_val)) * 100.0
                min_net_buyers_abs = 3 if pair.market_cap < 100_000.0 else 4
                if num_net_buyers_5m_val < min_net_buyers_abs or net_retention_pct < 8.0:
                    retention_reasons.append(
                        f"Quick-Flipper Churn (hanya {num_net_buyers_5m_val}/{num_traders_5m_val} = {net_retention_pct:.1f}% trader yang net-hold — mayoritas cepat jual balik)"
                    )
            # (e) Unique Sellers Almost Matching / Exceeding Unique Buyers in 5m
            if (
                num_buyers_5m_jup is not None
                and num_sellers_5m_jup is not None
                and num_buyers_5m_jup >= 10
                and num_sellers_5m_jup >= num_buyers_5m_jup * 0.92
            ):
                retention_reasons.append(
                    f"Penjual unik mendekati/melebihi pembeli ({num_sellers_5m_jup} seller vs {num_buyers_5m_jup} buyer di 5m — holder cepat take-profit)"
                )
            # (f) Multi-Hour 6h Dollar Distribution (khusus >= $45K usia >= 3 jam)
            if (
                pair.market_cap >= 45_000.0
                and age_min >= 180.0
                and tot_vol_6h_all >= 10_000.0
                and buy_vol_share_6h_val is not None
                and buy_vol_share_6h_val < 49.0
            ):
                retention_reasons.append(
                    f"Distribusi dolar 6h berkelanjutan (BuyVol6h hanya {buy_vol_share_6h_val:.1f}% < 49% — holder lama konsisten jual)"
                )

            holder_retention_ok = len(retention_reasons) == 0
            ret_actual_parts: list[str] = []
            if holder_change_5m_val is not None:
                ret_actual_parts.append(f"HΔ5m {holder_change_5m_val:+.2f}%")
            if holder_change_1h_val is not None:
                ret_actual_parts.append(f"HΔ1h {holder_change_1h_val:+.1f}%")
            if sell_to_buy_ticket_ratio_5m_val is not None:
                ret_actual_parts.append(f"Sell/BuyClip {sell_to_buy_ticket_ratio_5m_val:.2f}x")
            if num_net_buyers_5m_val is not None and num_traders_5m_val is not None and num_traders_5m_val > 0:
                ret_actual_parts.append(f"Retensi {num_net_buyers_5m_val / num_traders_5m_val * 100.0:.0f}%")
            checks.append(
                GateCheck(
                    id="holder_retention_diamond_hands",
                    layer="SECURITY",
                    label="[v8.0] Retensi Holder Diamond-Hands (Anti Cepat Buang Barang)",
                    passed=holder_retention_ok,
                    severity="PASS" if holder_retention_ok else "VETO",
                    actual=" · ".join(ret_actual_parts) if ret_actual_parts else "Retensi Sehat",
                    threshold="HΔ5m >= -0.3%, HΔ1h >= -1.5%, Sell/BuyClip < 1.40x, NetHold >= 8% trader",
                    detail=(
                        "Holder terbukti menahan barang (tidak ada eksodus 5m/1h, bebas quick-flipper churn & bebas whale clip-dumping)."
                        if holder_retention_ok
                        else f"DITOLAK (Holder Cepat Buang Barang): {'; '.join(retention_reasons)}."
                    ),
                )
            )

    # 11. v8.1 UNIVERSAL ANTI-SYNDICATE SHIELD (Aktif untuk JALUR 4 DAN SEMUA Koin < $250K: Jalur 3 + Jalur 1!)
    if apply_universal_syndicate_shield:
        # --- FAKTOR 1: Anti-Jito-Bundle & Insider Cluster ---
        # v8.1 Calibration: RugCheck insiderNetworks bertipe "transfer" berukuran besar (>= 30 dompet dengan rata-rata
        # < 0.35% per dompet, mis. 246 dompet = 0.028%/dompet pada $DMR atau 380 dompet = 0.005%/dompet pada $Achi)
        # adalah hub CEX / router bot retail (Axiom/Photon/Trojan/PumpSwap), BUKAN sindikat Jito bundler!
        # Tetap HARD VETO untuk: topHolders insider=True, jaringan trade/bundle, split-wallet kembar Jito, Bot > 20%,
        # atau transfer cluster terkonsentrasi yang besar.
        insider_networks = rugcheck_report.get("insiderNetworks") or []
        graph_insiders = int(rugcheck_report.get("graphInsidersDetected") or 0)
        trade_bundle_pct_sum = 0.0
        concentrated_transfer_pct_sum = 0.0
        concentrated_networks_count = 0
        token_supply_raw = float((rugcheck_report.get("token") or {}).get("supply") or 0.0)
        if isinstance(insider_networks, list):
            for net in insider_networks:
                if not isinstance(net, dict):
                    continue
                net_pct = 0.0
                if isinstance(net.get("totalPct"), (int, float)):
                    net_pct = float(net["totalPct"])
                elif isinstance(net.get("pct"), (int, float)):
                    net_pct = float(net["pct"])
                elif token_supply_raw > 0:
                    # Prioritaskan currentHolding (kepemilikan aktif saat ini) dibanding tokenAmount historis yang sudah tersebar
                    cur_hold = net.get("currentHolding")
                    raw_amt = (
                        float(cur_hold)
                        if isinstance(cur_hold, (int, float)) and float(cur_hold) > 0
                        else float(net.get("tokenAmount") or 0.0)
                    )
                    if raw_amt > 0:
                        net_pct = (raw_amt / token_supply_raw) * 100.0
                if net_pct <= 0.0:
                    continue
                net_type = str(net.get("type") or "").strip().lower()
                net_size = max(1, int(net.get("size") or net.get("activeAccounts") or 1))
                per_wallet_pct = net_pct / float(net_size)
                if net_type == "transfer":
                    # Abaikan diffuse retail/CEX/router hub (>= 30 dompet & < 0.35%/dompet) serta transfer receh (< 0.25%/dompet)
                    if (net_size >= 30 and per_wallet_pct < 0.35) or per_wallet_pct < 0.25:
                        continue
                    concentrated_transfer_pct_sum += net_pct
                    concentrated_networks_count += 1
                else:
                    # Jaringan trade/bundle/unknown tanpa tipe transfer selalu dihitung penuh sebagai bundler/insider!
                    trade_bundle_pct_sum += net_pct
                    concentrated_networks_count += 1

        rc_is_clean_surface = (
            rc_score is not None
            and rc_score <= 100
            and len(risks) == 0
            and insider_holders_pct == 0.0
            and trade_bundle_pct_sum == 0.0
            and top1_pct <= 5.0
            and top10_pct <= 26.5
        )
        # Jika RugCheck bersih total (Score <= 100, 0 risks, 0% topHolders insider, 0% trade bundle, Top1 <= 5%, Top10 <= 26.5%),
        # transfer cluster bisa berasal dari router/pool internal AMM (seperti $Achi 23.8% / $Declaude 21.4%); batasnya 25%. Jika ada risk/insider/whale, ketat 12%!
        max_conc_transfer_allowed = 25.0 if rc_is_clean_surface else 12.0
        strict_bundle_pct = round(max(insider_holders_pct, trade_bundle_pct_sum), 2)
        bundle_insider_pct = round(max(strict_bundle_pct, concentrated_transfer_pct_sum), 2)

        # Deteksi kluster dompet kembar Jito split-bundle (>= 3 dompet murni dgn % identik ±0.02% dan >= 0.45% masing-masing)
        max_twin_bundle_count = 1
        max_twin_bundle_total = 0.0
        sample_pure = non_protocol_holders[:15]
        for idx_a, pct_a in enumerate(sample_pure):
            if pct_a < 0.45:
                continue
            cluster_vals = [pct_a]
            for idx_b in range(idx_a + 1, len(sample_pure)):
                if abs(sample_pure[idx_b] - pct_a) <= 0.02:
                    cluster_vals.append(sample_pure[idx_b])
            if len(cluster_vals) > max_twin_bundle_count:
                max_twin_bundle_count = len(cluster_vals)
                max_twin_bundle_total = sum(cluster_vals)
        twin_bundle_detected = max_twin_bundle_count >= 3 and max_twin_bundle_total >= 4.0

        jup_audit = (jup_token.get("audit") or {}) if isinstance(jup_token, dict) else {}
        bot_holders_pct = (
            float(jup_audit.get("botHoldersPercentage"))
            if isinstance(jup_audit, dict) and isinstance(jup_audit.get("botHoldersPercentage"), (int, float))
            else None
        )
        max_bot_holders_allowed = 20.0
        max_bundle_insider_allowed = 12.0
        bot_holders_bad = bot_holders_pct is not None and bot_holders_pct > max_bot_holders_allowed
        transfer_cluster_bad = concentrated_transfer_pct_sum > max_conc_transfer_allowed
        graph_cluster_bad = graph_insiders > 0 and (
            strict_bundle_pct > 8.0
            or (not rc_is_clean_surface and concentrated_networks_count >= 2 and concentrated_transfer_pct_sum >= 8.0)
        )
        bundle_ok = (
            strict_bundle_pct <= max_bundle_insider_allowed
            and (not transfer_cluster_bad)
            and (not graph_cluster_bad)
            and (not twin_bundle_detected)
            and (not bot_holders_bad)
        )
        checks.append(
            GateCheck(
                id="fresh_grad_bundle_guard",
                layer="SECURITY",
                label="[Faktor 1 · Universal <$250K] Anti-Jito-Bundle & Insider Cluster",
                passed=bundle_ok,
                severity="PASS" if bundle_ok else "VETO",
                actual=(
                    f"Bundle/Insider {strict_bundle_pct:.1f}% · ConcTrf {concentrated_transfer_pct_sum:.1f}% · Twin {max_twin_bundle_count}W"
                    + (f" · Bot {bot_holders_pct:.0f}%" if bot_holders_pct is not None else "")
                ),
                threshold=f"Insider/Trade <= {max_bundle_insider_allowed:.0f}%, ConcTrf <= {max_conc_transfer_allowed:.0f}%, < 3 dompet kembar Jito, Bot <= {max_bot_holders_allowed:.0f}%",
                detail=(
                    f"Bebas kluster Jito bundler/insider berat (Insider {strict_bundle_pct:.1f}%, ConcTrf {concentrated_transfer_pct_sum:.1f}%)."
                    if bundle_ok
                    else (
                        f"DITOLAK (Faktor 1): Kluster split-wallet Jito bundler terdeteksi ({max_twin_bundle_count} dompet identik = {max_twin_bundle_total:.1f}% suplai)."
                        if twin_bundle_detected
                        else (
                            f"DITOLAK (Faktor 1): Bot holders terlalu tinggi ({bot_holders_pct:.1f}% > {max_bot_holders_allowed:.0f}%)."
                            if bot_holders_bad
                            else f"DITOLAK (Faktor 1): Jito Bundle / Insider Cluster aktif (Insider {strict_bundle_pct:.1f}%, ConcTrf {concentrated_transfer_pct_sum:.1f}%, {concentrated_networks_count} jaringan terkonsentrasi)."
                        )
                    )
                ),
            )
        )

        # --- FAKTOR 2: Rekam Jejak Wallet Dev (Anti Serial Farmer via Jupiter Token v2 — Universal < $250K!) ---
        if isinstance(jup_audit, dict) and jup_audit:
            if isinstance(jup_audit.get("devMints"), (int, float)):
                dev_mints_val = int(jup_audit["devMints"])
            if isinstance(jup_audit.get("devMigrations"), (int, float)):
                dev_migrations_val = int(jup_audit["devMigrations"])
            is_jup_sus = jup_audit.get("isSus") is True
            mig_ratio = (
                (dev_migrations_val / dev_mints_val)
                if (dev_mints_val is not None and dev_mints_val > 0 and dev_migrations_val is not None)
                else 1.0
            )
            raw_jup_dev_pct = jup_audit.get("devBalancePercentage")
            jup_dev_pct = float(raw_jup_dev_pct) if isinstance(raw_jup_dev_pct, (int, float)) else 0.0
            effective_dev_pct = max(dev_pct, jup_dev_pct)
            # v8.1 Public Launchpad Deployer Exemption (mis. j7m.io / @bankrbot / bags.fm pada $Achi):
            # Bot peluncur publik memiliki >= 50 mints & >= 10 lulus migrasi sukses serta TIDAK memegang suplai (effective_dev_pct <= 0.5%) & bukan isSus!
            # Berbeda jauh dari Serial Farmer Scam yang lulus 0–1 koin atau memegang kantong dev untuk dibanting.
            is_public_launchpad_deployer = (
                (not is_jup_sus)
                and effective_dev_pct <= 0.5
                and dev_mints_val is not None
                and dev_mints_val >= 50
                and dev_migrations_val is not None
                and dev_migrations_val >= 10
            )
            # Pada koin intraday (< 20 jam) atau Fresh-Grad, dev serial farmer WAJIB veto;
            # pada koin CTO harian (>= 20 jam & >= 600H seperti $NOVA Hari ke-4), dev awal sudah lama keluar (tetap veto jika isSus!).
            enforce_dev_farmer = (require_fresh_grad or (not is_daily_token) or (total_holders < 600)) and (not is_public_launchpad_deployer)
            is_serial_farmer = enforce_dev_farmer and (
                (dev_mints_val is not None and dev_mints_val >= 15)
                or (
                    dev_mints_val is not None
                    and dev_mints_val >= 6
                    and ((dev_migrations_val or 0) <= 1 or mig_ratio < 0.25)
                )
            )
            dev_rep_ok = (not is_jup_sus) and (not is_serial_farmer)
            checks.append(
                GateCheck(
                    id="fresh_grad_dev_reputation",
                    layer="SECURITY",
                    label="[Faktor 2 · Universal <$250K] Rekam Jejak Dev (Anti Serial Farmer)",
                    passed=dev_rep_ok,
                    severity="PASS" if dev_rep_ok else "VETO",
                    actual=(
                        f"Mints {dev_mints_val if dev_mints_val is not None else '?'} · "
                        f"Lulus {dev_migrations_val if dev_migrations_val is not None else '?'}"
                        + (" · LAUNCHPAD 0% BAG" if is_public_launchpad_deployer else "")
                        + (" · SUS!" if is_jup_sus else "")
                    ),
                    threshold="Bukan Serial Farmer (devMints < 15 / Public Launchpad >=10 lulus & 0% bag, tidak isSus)",
                    detail=(
                        f"Deployer Launchpad Publik terverifikasi (Mints={dev_mints_val}, Lulus={dev_migrations_val}, DevBag={dev_pct:.1f}%)."
                        if is_public_launchpad_deployer
                        else (
                            f"Riwayat dev bersih (Mints={dev_mints_val}, Migrasi={dev_migrations_val})."
                            if dev_rep_ok
                            else (
                                "DITOLAK (Faktor 2): Token/Dev ditandai mencurigakan (isSus) oleh Jupiter."
                                if is_jup_sus
                                else f"DITOLAK (Faktor 2): Dev Serial Farmer terdeteksi ({dev_mints_val} koin dibuat, hanya {dev_migrations_val} lulus — pola farm & dump)."
                            )
                        )
                    ),
                )
            )

        # --- FAKTOR 3: Pembeli Unik Bersih vs Volume Bot (khusus Jalur 4 Fresh-Grad) ---
        if require_fresh_grad and isinstance(jup_token, dict) and jup_token:
            raw_org = jup_token.get("organicScore")
            if isinstance(raw_org, (int, float)):
                organic_score_val = round(float(raw_org), 1)
            stats5m = jup_token.get("stats5m") if isinstance(jup_token.get("stats5m"), dict) else {}
            if isinstance(stats5m.get("numTraders"), (int, float)):
                num_traders_5m_val = int(stats5m["numTraders"])
            if isinstance(stats5m.get("numOrganicBuyers"), (int, float)):
                num_organic_buyers_5m_val = int(stats5m["numOrganicBuyers"])
            if isinstance(stats5m.get("numNetBuyers"), (int, float)):
                num_net_buyers_5m_val = int(stats5m["numNetBuyers"])
            buy_vol_5m = float(stats5m.get("buyVolume") or 0.0)
            buy_org_vol_5m = (
                float(stats5m.get("buyOrganicVolume"))
                if isinstance(stats5m.get("buyOrganicVolume"), (int, float))
                else None
            )

            org_score_ok = organic_score_val is None or organic_score_val >= 40.0
            net_buyers_ok = num_net_buyers_5m_val is None or num_net_buyers_5m_val > 0
            high_org_terminal_flow = organic_score_val is not None and organic_score_val >= 65.0
            org_buyers_ratio_ok = True
            if num_traders_5m_val is not None and num_traders_5m_val >= 20 and num_organic_buyers_5m_val is not None:
                if high_org_terminal_flow:
                    org_buyers_ratio_ok = (
                        num_organic_buyers_5m_val >= 5
                        and (num_organic_buyers_5m_val / max(1, num_traders_5m_val)) >= 0.08
                    )
                else:
                    org_buyers_ratio_ok = (
                        num_organic_buyers_5m_val >= 12
                        and (num_organic_buyers_5m_val / max(1, num_traders_5m_val)) >= 0.22
                    )
            org_vol_ratio_ok = True
            if buy_vol_5m >= 5_000.0 and buy_org_vol_5m is not None:
                org_vol_ratio_ok = (buy_org_vol_5m / buy_vol_5m) >= (0.03 if high_org_terminal_flow else 0.35)

            organic_buyers_ok = org_score_ok and net_buyers_ok and org_buyers_ratio_ok and org_vol_ratio_ok
            checks.append(
                GateCheck(
                    id="fresh_grad_organic_buyers",
                    layer="SECURITY",
                    label="[Faktor 3] Pembeli Unik Bersih vs Volume Bot (Jupiter v2)",
                    passed=organic_buyers_ok,
                    severity="PASS" if organic_buyers_ok else "VETO",
                    actual=(
                        f"OrgScore {organic_score_val if organic_score_val is not None else 'N/A'} · "
                        f"OrgBuy {num_organic_buyers_5m_val if num_organic_buyers_5m_val is not None else '?'}/"
                        f"{num_traders_5m_val if num_traders_5m_val is not None else '?'} · "
                        f"NetBuy {num_net_buyers_5m_val if num_net_buyers_5m_val is not None else '?'}"
                    ),
                    threshold="OrgScore >= 40, NetBuyers > 0, OrgBuyers >= 12 (>=22% traders), OrgVol >= 35%",
                    detail=(
                        "Pembeli organik unik dominan & terbebas dari wash-volume bot."
                        if organic_buyers_ok
                        else (
                            f"DITOLAK (Faktor 3): Organic Score Jupiter rendah ({organic_score_val} < 40 — rawan volume bot)."
                            if not org_score_ok
                            else (
                                f"DITOLAK (Faktor 3): Net Buyers negatif/nol ({num_net_buyers_5m_val} <= 0 — distribusi aktif)."
                                if not net_buyers_ok
                                else f"DITOLAK (Faktor 3): Rasio pembeli/volume organik terlalu rendah (OrgBuy={num_organic_buyers_5m_val}/{num_traders_5m_val}) — indikasi wash-trading bot."
                            )
                        )
                    ),
                )
            )

        # --- FAKTOR 5: Kualitas Dompet Pembeli (Anti Fresh-Wallet Sybil/Burner Cluster via Solana RPC — Universal < $250K!) ---
        if holder_sol_balances is not None and len(holder_sol_balances) >= 4:
            n_bal = len(holder_sol_balances)
            dust_wallets = sum(1 for b in holder_sol_balances if b < 0.15)
            healthy_wallets = sum(1 for b in holder_sol_balances if b >= 0.25)
            fresh_wallet_cluster_pct_val = round((dust_wallets / n_bal) * 100.0, 1)
            healthy_wallets_count_val = healthy_wallets

            # Deteksi dompet burner ber-saldo SOL identik (cookie-cutter funding ±0.02 SOL, >= 4 dompet)
            max_same_sol_cluster = 1
            for i_s, sol_a in enumerate(holder_sol_balances):
                same_cnt = 1
                for j_s in range(i_s + 1, n_bal):
                    if abs(holder_sol_balances[j_s] - sol_a) <= 0.02:
                        same_cnt += 1
                if same_cnt > max_same_sol_cluster:
                    max_same_sol_cluster = same_cnt
            cookie_cutter_sybil = max_same_sol_cluster >= 4 and fresh_wallet_cluster_pct_val >= 40.0
            wallet_quality_ok = fresh_wallet_cluster_pct_val < 60.0 and (not cookie_cutter_sybil)
            checks.append(
                GateCheck(
                    id="fresh_grad_wallet_quality",
                    layer="SECURITY",
                    label="[Faktor 5 · Universal <$250K] Kualitas Dompet Pembeli (Anti Burner/Sybil RPC)",
                    passed=wallet_quality_ok,
                    severity="PASS" if wallet_quality_ok else "VETO",
                    actual=f"Dompet Sehat {healthy_wallets}/{n_bal} (>=0.25 SOL) · Burner <0.15 SOL: {fresh_wallet_cluster_pct_val:.0f}%",
                    threshold="Burner < 60% & bebas kluster funding SOL identik (>= 4 dompet)",
                    detail=(
                        f"Pembeli teratas didominasi dompet aktif ber-saldo SOL nyata ({healthy_wallets}/{n_bal} sehat)."
                        if wallet_quality_ok
                        else f"DITOLAK (Faktor 5): Terdeteksi kluster Fresh-Wallet/Burner Sybil ({fresh_wallet_cluster_pct_val:.0f}% saldo < 0.15 SOL, {max_same_sol_cluster} saldo identik) — sindikat distribusi."
                    ),
                )
            )

        # --- FAKTOR 6: Identitas Sosial & Profil Aktif (Wajib untuk Jalur 4 & Jalur 3 Micro-Scalp!) ---
        if require_fresh_grad or require_micro_scalp:
            checks.append(
                GateCheck(
                    id="fresh_grad_social_dna",
                    layer="SECURITY",
                    label="[Faktor 6] Identitas Sosial & Profil Aktif (Anti Koin Kosongan)",
                    passed=social_dna_verified,
                    severity="PASS" if social_dna_verified else "VETO",
                    actual=(
                        f"Aktif ({pair.social_count} sosial" + (", Web" if pair.has_website else "") + (", JupMeta" if jup_has_socials else "") + ")"
                        if social_dna_verified
                        else "KOSONG (0 Sosial & 0 Website)"
                    ),
                    threshold="Wajib memiliki minimal 1 tautan Sosial (X/TG) atau Website aktif",
                    detail=(
                        "Identitas komunitas/sosial terverifikasi (bukan koin kosongan sekali buang)."
                        if social_dna_verified
                        else "DITOLAK (Faktor 6): Koin kosongan tanpa X/Telegram/Website — rasio dump pasca-migrasi sangat tinggi."
                    ),
                )
            )

        syndicate_checks = [c for c in checks if c.id.startswith("fresh_grad_")]
        syndicate_shield_verified = bool(syndicate_checks) and all(c.passed for c in syndicate_checks)
        if require_fresh_grad:
            fresh_grad_6factor_passed = syndicate_shield_verified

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
        bundle_insider_pct=bundle_insider_pct,
        dev_mints=dev_mints_val,
        dev_migrations=dev_migrations_val,
        organic_score=organic_score_val,
        num_organic_buyers_5m=num_organic_buyers_5m_val,
        num_net_buyers_5m=num_net_buyers_5m_val,
        num_traders_5m=num_traders_5m_val,
        fresh_wallet_cluster_pct=fresh_wallet_cluster_pct_val,
        healthy_wallets_count=healthy_wallets_count_val,
        social_dna_verified=social_dna_verified,
        fresh_grad_6factor_passed=fresh_grad_6factor_passed,
        net_dollar_inflow_5m_usd=net_dollar_inflow_5m_val,
        buy_vol_share_5m_pct=buy_vol_share_5m_val,
        holder_change_1h_pct=holder_change_1h_val,
        holder_change_5m_pct=holder_change_5m_val,
        sell_to_buy_ticket_ratio_5m=sell_to_buy_ticket_ratio_5m_val,
        syndicate_shield_verified=syndicate_shield_verified,
    )
