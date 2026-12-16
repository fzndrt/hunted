"""Konfigurasi terpusat, allowlist mint resmi, dan batas koridor entry."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse
from dotenv import load_dotenv

load_dotenv()

BASE58_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

SOL_MINT = "So11111111111111111111111111111111111111112"
METEORA_NFT_LP_SENTINEL = "11111111111111111111111111111111"

# HANYA alamat kontrak mint Solana yang terverifikasi.
# Ticker string ("NVDA", "USDG", dll.) DILARANG keras digunakan sebagai validasi.
VERIFIED_HARD_QUOTE_MINTS: dict[str, str] = {
    SOL_MINT: "SOL",
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh": "WBTC",
    "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij": "cbBTC",
    "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs": "WETH",
    "USD1ttGY1N17NEEHLmELoaybftRBUSErhqYiQzvEmuB": "USD1",
    "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn": "PUMP",
}

# Program & otoritas pool DEX — WAJIB dikecualikan agar tidak salah dilabeli sebagai Whale/Dev.
KNOWN_PROTOCOL_AUTHORITIES: frozenset[str] = frozenset(
    {
        "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",  # Raydium Authority V4
        "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM V4
        "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",  # Raydium CLMM
        "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",  # Raydium CPMM
        "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",   # Pump.fun Program
        "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg",  # Pump.fun Migration
        "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",   # PumpSwap AMM
        "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",   # Orca Whirlpool
        "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",   # Meteora DLMM
        "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",  # Meteora Pools
        "srmqPvymJeFKQ4zGQed1GFppgkRHL9kaELCbyksJtPX",   # OpenBook / Serum
        "11111111111111111111111111111111",              # System Program
    }
)

# Host eksternal yang diizinkan (SSRF guard)
ALLOWED_EXTERNAL_HOSTS: frozenset[str] = frozenset(
    {
        "api.dexscreener.com",
        "api.geckoterminal.com",
        "api.rugcheck.xyz",
        "lite-api.jup.ag",
        "api.jup.ag",
        "api.telegram.org",
    }
)


ORGANIC_FEED_SOURCES: frozenset[str] = frozenset(
    {
        "watchlist_rescan",
        "incubator_rescan",
        "jup_recent_grad",
        "jup_organic_5m",
        "jup_trending_5m",
        "jup_toptraded_5m",
        "jup_organic_1h",
        "jup_organic_6h",
        "jup_trending_24h",
        "gecko_new_pools",
        "gecko_trending_5m",
        "gecko_trending_5m_p2",
        "gecko_trending_1h",
        "gecko_trending_1h_p2",
        "gecko_trending_6h",
        "gecko_trending_24h",
        "dex_pumpswap",
        "dex_meteora",
        "dex_raydium",
        "dex_etch",
        "dex_community_takeovers",
        "dex_token_profiles",
    }
)


@dataclass(frozen=True)
class EntryCorridor:
    corridor_id: str
    label: str
    min_mc: float
    max_mc: float
    ceiling_mc: float
    default_hard_stop_pct: float
    default_tp1_pct: float
    default_tp2_pct: float


ENTRY_CORRIDORS: tuple[EntryCorridor, ...] = (
    EntryCorridor(
        corridor_id="CORRIDOR_M_MICRO_SCALP",
        label="Jalur 3 · Micro-Scalp Post-Migration ($20K–$42K → TP $70K)",
        min_mc=20_000.0,
        max_mc=42_000.0,
        ceiling_mc=72_000.0,
        default_hard_stop_pct=18.0,
        default_tp1_pct=45.0,
        default_tp2_pct=90.0,
    ),
    EntryCorridor(
        corridor_id="CORRIDOR_A_EARLY",
        label="Corridor A (Early Post-Migration $42K–$92K)",
        min_mc=42_000.01,
        max_mc=92_000.0,
        ceiling_mc=125_000.0,
        default_hard_stop_pct=16.0,
        default_tp1_pct=35.0,
        default_tp2_pct=85.0,
    ),
    EntryCorridor(
        corridor_id="CORRIDOR_B_POST100K",
        label="Corridor B (Momentum Breakout $92K–$210K)",
        min_mc=92_000.0,
        max_mc=210_000.0,
        ceiling_mc=300_000.0,
        default_hard_stop_pct=15.0,
        default_tp1_pct=35.0,
        default_tp2_pct=80.0,
    ),
    EntryCorridor(
        corridor_id="CORRIDOR_C_EXPANSION",
        label="Corridor C (Expansion Runner $210K–$390K)",
        min_mc=210_000.0,
        max_mc=390_000.0,
        ceiling_mc=560_000.0,
        default_hard_stop_pct=14.0,
        default_tp1_pct=30.0,
        default_tp2_pct=65.0,
    ),
    EntryCorridor(
        corridor_id="CORRIDOR_D_VIRAL_BASE",
        label="Corridor D (Viral Base Breakout $390K–$850K)",
        min_mc=390_000.0,
        max_mc=850_000.0,
        ceiling_mc=1_300_000.0,
        default_hard_stop_pct=14.0,
        default_tp1_pct=35.0,
        default_tp2_pct=85.0,
    ),
    EntryCorridor(
        corridor_id="CORRIDOR_E_VETERAN_SWING",
        label="Corridor E (Veteran Swing $850K–$10M · Usia >= 7 Hari)",
        min_mc=850_000.0,
        max_mc=10_000_000.0,
        ceiling_mc=13_500_000.0,
        default_hard_stop_pct=10.0,
        default_tp1_pct=18.0,
        default_tp2_pct=35.0,
    ),
    EntryCorridor(
        corridor_id="CORRIDOR_F_MEGA_HYPE",
        label="Jalur 5 · Mega-Hype Conviction ($850K–$150M · Jupiter Mobile)",
        min_mc=850_000.0,
        max_mc=150_000_000.0,
        ceiling_mc=250_000_000.0,
        default_hard_stop_pct=20.0,
        default_tp1_pct=60.0,
        default_tp2_pct=150.0,
    ),
)


def is_valid_solana_mint(value: str) -> bool:
    return bool(BASE58_MINT_RE.match(value.strip()))


def _env_float(key: str, default: float, lo: float, hi: float) -> float:
    try:
        val = float(os.getenv(key, str(default)))
    except ValueError:
        return default
    return max(lo, min(hi, val))


def _env_int(key: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int(os.getenv(key, str(default)))
    except ValueError:
        return default
    return max(lo, min(hi, val))


def _env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


DEFAULT_DEXSCREENER_API_BASE = "https://api.dexscreener.com"
DEFAULT_GECKOTERMINAL_API_BASE = "https://api.geckoterminal.com"
DEFAULT_RUGCHECK_API_BASE = "https://api.rugcheck.xyz"
DEFAULT_JUPITER_API_BASE = "https://lite-api.jup.ag"
DEFAULT_JUPITER_FALLBACK_BASES: tuple[str, ...] = (
    "https://lite-api.jup.ag",
    "https://api.jup.ag",
)
DEFAULT_GOPLUS_API_BASE = "https://api.gopluslabs.io"
DEFAULT_SOLANA_RPC_URL = "https://api.mainnet-beta.solana.com"
DEFAULT_SOLANA_RPC_FALLBACKS: tuple[str, ...] = (
    "https://api.mainnet-beta.solana.com",
    "https://solana-rpc.publicnode.com",
)


def sanitize_api_base_url(raw: str) -> Optional[str]:
    """
    Validasi SSRF-safe untuk override base URL API eksternal dari Environment Variable:
      - Wajib HTTPS
      - Tolak kredensial user:pass@host
      - Tolak localhost, domain internal (.local/.internal), dan IP privat/loopback/link-local/metadata
    """
    text = (raw or "").strip().rstrip("/")
    if not text:
        return None
    try:
        parsed = urlparse(text)
    except Exception:
        return None
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    host = parsed.hostname.lower().strip(".")
    if (
        not host
        or host == "localhost"
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
        or "." not in host
    ):
        return None
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return None
    except ValueError:
        pass
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    path = parsed.path.rstrip("/")
    return f"https://{netloc}{path}"


def parse_api_base_urls(raw: str, defaults: tuple[str, ...]) -> tuple[str, ...]:
    """
    Parse satu atau beberapa base URL dipisahkan koma (mis. 'https://primary,https://backup'),
    validasi SSRF-safe, lalu tambahkan URL default sebagai cadangan otomatis jika belum ada.
    """
    ordered: list[str] = []
    seen: set[str] = set()
    for part in (raw or "").split(","):
        cleaned = sanitize_api_base_url(part)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    for d in defaults:
        cleaned = sanitize_api_base_url(d)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return tuple(ordered)


@dataclass(frozen=True)
class BotConfig:
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_fresh_grad_chat_id: str = ""
    telegram_micro_chat_id: str = ""
    telegram_swing_chat_id: str = ""
    telegram_mega_hype_chat_id: str = ""
    telegram_webhook_secret: str = ""
    cron_secret: str = ""
    jupiter_api_key: str = ""
    solana_rpc_url: str = DEFAULT_SOLANA_RPC_URL
    dexscreener_api_base_url: str = DEFAULT_DEXSCREENER_API_BASE
    geckoterminal_api_base_url: str = DEFAULT_GECKOTERMINAL_API_BASE
    rugcheck_api_base_url: str = DEFAULT_RUGCHECK_API_BASE
    jupiter_api_base_url: str = DEFAULT_JUPITER_API_BASE
    goplus_api_base_url: str = DEFAULT_GOPLUS_API_BASE
    db_path: str = "./data/corridor_desk.db"
    upstash_redis_rest_url: str = ""
    upstash_redis_rest_token: str = ""
    is_vercel: bool = False

    scan_interval_sec: int = 45
    exit_check_interval_sec: int = 20
    alert_cooldown_min: int = 30

    reaction_delay_sec: int = 22
    min_score: int = 80
    max_round_trip_loss_pct: float = 4.5
    max_depth_cliff_loss_pct: float = 13.5
    min_net_headroom_pct: float = 18.0
    max_m5_change_pct: float = 22.0
    max_fresh_h1_change_pct: float = 115.0
    max_h1_change_pct: float = 210.0
    min_pair_age_minutes: float = 10.0
    min_liquidity_usd: float = 12_000.0
    min_vol_m5_usd: float = 8_000.0
    min_vol_h1_usd: float = 55_000.0
    min_turnover_h1_ratio: float = 0.60
    min_vol_m5_accel_ratio: float = 0.55
    include_midcap_corridor: bool = True

    enable_pumpportal_stream: bool = False
    pumpportal_min_sol_trade: float = 3.0
    sol_price_fallback_usd: float = 160.0

    @classmethod
    def from_env(cls) -> "BotConfig":
        is_vercel = os.getenv("VERCEL", "").strip() in {"1", "true", "TRUE"}
        default_db = "/tmp/corridor_desk.db" if is_vercel else "./data/corridor_desk.db"
        raw_db_path = os.getenv("DB_PATH", "").strip()
        if not raw_db_path:
            resolved_db = default_db
        elif is_vercel and not raw_db_path.startswith("/tmp/"):
            # Vercel filesystem bersifat read-only kecuali /tmp
            resolved_db = "/tmp/corridor_desk.db"
        else:
            resolved_db = raw_db_path

        redis_url = (
            os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
            or os.getenv("KV_REST_API_URL", "").strip()
        )
        redis_token = (
            os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
            or os.getenv("KV_REST_API_TOKEN", "").strip()
        )

        return cls(
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            telegram_fresh_grad_chat_id=os.getenv("TELEGRAM_FRESH_GRAD_CHAT_ID", "").strip(),
            telegram_micro_chat_id=os.getenv("TELEGRAM_MICRO_CHAT_ID", "").strip(),
            telegram_swing_chat_id=os.getenv("TELEGRAM_SWING_CHAT_ID", "").strip(),
            telegram_mega_hype_chat_id=os.getenv("TELEGRAM_MEGA_HYPE_CHAT_ID", "").strip(),
            telegram_webhook_secret=os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip(),
            cron_secret=os.getenv("CRON_SECRET", "").strip(),
            jupiter_api_key=os.getenv("JUPITER_API_KEY", "").strip(),
            solana_rpc_url=os.getenv(
                "SOLANA_RPC_URL", DEFAULT_SOLANA_RPC_URL
            ).strip() or DEFAULT_SOLANA_RPC_URL,
            dexscreener_api_base_url=os.getenv(
                "DEXSCREENER_API_BASE_URL", DEFAULT_DEXSCREENER_API_BASE
            ).strip() or DEFAULT_DEXSCREENER_API_BASE,
            geckoterminal_api_base_url=os.getenv(
                "GECKOTERMINAL_API_BASE_URL", DEFAULT_GECKOTERMINAL_API_BASE
            ).strip() or DEFAULT_GECKOTERMINAL_API_BASE,
            rugcheck_api_base_url=os.getenv(
                "RUGCHECK_API_BASE_URL", DEFAULT_RUGCHECK_API_BASE
            ).strip() or DEFAULT_RUGCHECK_API_BASE,
            jupiter_api_base_url=os.getenv(
                "JUPITER_API_BASE_URL", DEFAULT_JUPITER_API_BASE
            ).strip() or DEFAULT_JUPITER_API_BASE,
            goplus_api_base_url=os.getenv(
                "GOPLUS_API_BASE_URL", DEFAULT_GOPLUS_API_BASE
            ).strip() or DEFAULT_GOPLUS_API_BASE,
            db_path=resolved_db,
            upstash_redis_rest_url=redis_url,
            upstash_redis_rest_token=redis_token,
            is_vercel=is_vercel,
            scan_interval_sec=_env_int("SCAN_INTERVAL_SEC", 45, 15, 600),
            exit_check_interval_sec=_env_int("EXIT_CHECK_INTERVAL_SEC", 20, 10, 300),
            alert_cooldown_min=_env_int("ALERT_COOLDOWN_MIN", 30, 5, 1440),
            reaction_delay_sec=_env_int("REACTION_DELAY_SEC", 22, 5, 90),
            min_score=_env_int("MIN_SCORE", 80, 40, 95),
            max_round_trip_loss_pct=_env_float("MAX_ROUND_TRIP_LOSS_PCT", 4.5, 1.5, 12.0),
            max_depth_cliff_loss_pct=_env_float("MAX_DEPTH_CLIFF_LOSS_PCT", 13.5, 4.0, 25.0),
            min_net_headroom_pct=_env_float("MIN_NET_HEADROOM_PCT", 18.0, 8.0, 60.0),
            max_m5_change_pct=_env_float("MAX_M5_CHANGE_PCT", 22.0, 8.0, 60.0),
            max_fresh_h1_change_pct=_env_float("MAX_FRESH_H1_CHANGE_PCT", 115.0, 40.0, 250.0),
            max_h1_change_pct=_env_float("MAX_H1_CHANGE_PCT", 210.0, 40.0, 500.0),
            min_pair_age_minutes=_env_float("MIN_PAIR_AGE_MINUTES", 10.0, 0.0, 240.0),
            min_liquidity_usd=_env_float("MIN_LIQUIDITY_USD", 12_000.0, 5_000.0, 250_000.0),
            min_vol_m5_usd=_env_float("MIN_VOL_M5_USD", 8_000.0, 1_000.0, 100_000.0),
            min_vol_h1_usd=_env_float("MIN_VOL_H1_USD", 55_000.0, 5_000.0, 500_000.0),
            min_turnover_h1_ratio=_env_float("MIN_TURNOVER_H1_RATIO", 0.60, 0.05, 5.0),
            min_vol_m5_accel_ratio=_env_float("MIN_VOL_M5_ACCEL_RATIO", 0.55, 0.1, 3.0),
            include_midcap_corridor=_env_bool("INCLUDE_MIDCAP_CORRIDOR", True),
            enable_pumpportal_stream=_env_bool("ENABLE_PUMPPORTAL_STREAM", False),
            pumpportal_min_sol_trade=_env_float("PUMPPORTAL_MIN_SOL_TRADE", 3.0, 0.5, 100.0),
            sol_price_fallback_usd=_env_float("SOL_PRICE_FALLBACK_USD", 160.0, 10.0, 2000.0),
        )

    def dexscreener_base_urls(self) -> tuple[str, ...]:
        return parse_api_base_urls(self.dexscreener_api_base_url, (DEFAULT_DEXSCREENER_API_BASE,))

    def geckoterminal_base_urls(self) -> tuple[str, ...]:
        return parse_api_base_urls(self.geckoterminal_api_base_url, (DEFAULT_GECKOTERMINAL_API_BASE,))

    def rugcheck_base_urls(self) -> tuple[str, ...]:
        return parse_api_base_urls(self.rugcheck_api_base_url, (DEFAULT_RUGCHECK_API_BASE,))

    def jupiter_base_urls(self) -> tuple[str, ...]:
        defaults = (
            ("https://api.jup.ag", DEFAULT_JUPITER_API_BASE)
            if self.jupiter_api_key
            else DEFAULT_JUPITER_FALLBACK_BASES
        )
        raw = self.jupiter_api_base_url
        if self.jupiter_api_key and raw.strip().rstrip("/") == DEFAULT_JUPITER_API_BASE:
            return defaults
        return parse_api_base_urls(raw, defaults)

    def goplus_base_urls(self) -> tuple[str, ...]:
        return parse_api_base_urls(self.goplus_api_base_url, (DEFAULT_GOPLUS_API_BASE,))

    def solana_rpc_urls(self) -> tuple[str, ...]:
        return parse_api_base_urls(self.solana_rpc_url, DEFAULT_SOLANA_RPC_FALLBACKS)


