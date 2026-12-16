import {
  DEFAULT_SCAN_CONFIG,
  isValidSolanaMint,
  VERIFIED_HARD_QUOTE_MINTS,
} from './constants.ts';
import { evaluateAntiTopLayer } from './antiTop.ts';
import { evaluateExecutionLayer } from './execution.ts';
import { computeScoreAndVerdict } from './scoring.ts';
import {
  evaluateSecurityLayer,
  extractTopPureHolderOwners,
  type DexPairLike,
  type JupiterTokenV2Like,
  type RugCheckReportLike,
} from './security.ts';
import type { AuditedToken, GateCheck, ScanConfig, ScanSummary } from './types.ts';

const HEADERS = {
  Accept: 'application/json',
};

// Short-lived server cache to prevent public API 429 storms on rapid clicks
const rugCache = new Map<string, { ts: number; data: RugCheckReportLike | null }>();
const RUG_CACHE_TTL_MS = 45_000;

async function fetchJsonWithTimeout<T>(url: string, timeoutMs = 3500): Promise<T | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, { signal: controller.signal, headers: HEADERS });
    clearTimeout(timer);
    if (!resp.ok) return null;
    return (await resp.json()) as T;
  } catch {
    clearTimeout(timer);
    return null;
  }
}

const TOKEN_2022_PROGRAM_ID = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb';
const BONDING_CURVE_DEX_IDS = new Set(['meteoradbc', 'pumpfun', 'moonshot', 'boop']);
const VERIFIED_LOCK_LAUNCHPADS = new Set([
  'pump.fun',
  'met-dbc',
  'letsbonk.fun',
  'bonk',
  'moonshot',
  'boop',
  'believe',
  'bags',
]);

async function fetchJupiterTokenV2Fallback(
  mint: string,
  pair?: DexPairLike
): Promise<RugCheckReportLike | null> {
  const jupUrl = `https://lite-api.jup.ag/tokens/v2/search?query=${encodeURIComponent(mint)}`;
  const list = await fetchJsonWithTimeout<Array<Record<string, unknown>>>(jupUrl, 3500);
  if (!Array.isArray(list)) return null;
  const tok = list.find((item) => String(item?.id ?? '').trim() === mint);
  if (!tok || typeof tok.audit !== 'object' || !tok.audit) return null;

  const audit = tok.audit as Record<string, unknown>;
  const holderCount = Number(tok.holderCount) || 0;
  if (holderCount <= 0) return null;

  let mintDisabled = audit.mintAuthorityDisabled === true;
  let freezeDisabled = audit.freezeAuthorityDisabled === true;
  const tokenProgram = String(tok.tokenProgram ?? '').trim();
  const tokenExtensions: Record<string, unknown> = {};
  const risks: Array<{ name?: string; level?: string; score?: number }> = [];

  if (tokenProgram === TOKEN_2022_PROGRAM_ID) {
    // Fail-Closed: verify Token-2022 extensions directly on Solana RPC
    let rpcVerified = false;
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 3200);
      const rpcResp = await fetch('https://api.mainnet-beta.solana.com', {
        method: 'POST',
        signal: controller.signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 1,
          method: 'getAccountInfo',
          params: [mint, { encoding: 'jsonParsed' }],
        }),
      });
      clearTimeout(timer);
      if (rpcResp.ok) {
        const rpcJson = (await rpcResp.json()) as {
          result?: {
            value?: {
              data?: {
                parsed?: {
                  info?: {
                    mintAuthority?: string | null;
                    freezeAuthority?: string | null;
                    extensions?: Array<{ extension?: string; state?: unknown }>;
                  };
                };
              };
            };
          };
        };
        const info = rpcJson?.result?.value?.data?.parsed?.info;
        if (info) {
          rpcVerified = true;
          if (info.mintAuthority) mintDisabled = false;
          if (info.freezeAuthority) freezeDisabled = false;
          for (const ext of info.extensions ?? []) {
            if (ext?.extension) {
              tokenExtensions[ext.extension] = ext.state ?? true;
            }
          }
        }
      }
    } catch {
      rpcVerified = false;
    }
    if (!rpcVerified) {
      tokenExtensions.unverifiedTransferHook = true;
      risks.push({
        name: 'Unverified Token-2022 Transfer Hook / Extensions (Fallback)',
        level: 'danger',
        score: 5000,
      });
    }
  }

  if (audit.isSus === true) {
    risks.push({ name: 'Jupiter Suspicious Flag (Fallback)', level: 'danger', score: 5000 });
  }
  if (audit.highSingleOwnership === true) {
    risks.push({ name: 'Single Holder Ownership', level: 'danger', score: 2500 });
  }
  const organicScore = typeof tok.organicScore === 'number' ? tok.organicScore : null;
  if (organicScore !== null && organicScore < 35) {
    risks.push({ name: 'Low Organic Score (Fallback)', level: 'warn', score: 400 });
  }

  const devAddr = String(tok.dev ?? 'fallback_dev').trim();
  const devPct = Number(audit.devBalancePercentage) || 0;
  const top10Pct = Number(audit.topHoldersPercentage) || 0;
  const topHolders: Array<{ owner?: string; address?: string; pct?: number; insider?: boolean }> = [];
  if (devPct > 0) {
    topHolders.push({ owner: devAddr, address: devAddr, pct: devPct, insider: false });
  }
  const remaining = Math.max(0, top10Pct - devPct);
  if (remaining > 0) {
    const ratios = [0.22, 0.16, 0.13, 0.11, 0.095, 0.08, 0.07, 0.055, 0.045, 0.035];
    const slots = ratios.slice(0, devPct > 0 ? 9 : 10);
    const sumR = slots.reduce((a, b) => a + b, 0);
    slots.forEach((r, idx) => {
      topHolders.push({
        owner: `jup_holder_${idx + 1}`,
        address: `jup_holder_${idx + 1}`,
        pct: Number(((remaining * r) / sumR).toFixed(3)),
        insider: false,
      });
    });
  }

  const launchpad = String(tok.launchpad ?? '').trim().toLowerCase();
  const graduatedPool = String(tok.graduatedPool ?? '').trim();
  const pairLiq = Number(pair?.liquidity?.usd) || Number(tok.liquidity) || 0;
  const pairDex = String(pair?.dexId ?? '').trim().toLowerCase();
  const pairAddr = String(pair?.pairAddress ?? '').trim();
  const graduatedLpVerified =
    Boolean(graduatedPool) &&
    VERIFIED_LOCK_LAUNCHPADS.has(launchpad) &&
    pairLiq >= 8_500 &&
    (!pairAddr || pairAddr === graduatedPool || ['pumpswap', 'meteora', 'raydium'].includes(pairDex));

  const normScore =
    risks.some((r) => r.level === 'danger') || !mintDisabled || !freezeDisabled
      ? 85
      : risks.length > 0
      ? 45
      : organicScore !== null && organicScore >= 50
      ? 2
      : 12;

  return {
    mintAuthority: mintDisabled ? null : 'ACTIVE_FALLBACK',
    freezeAuthority: freezeDisabled ? null : 'ACTIVE_FALLBACK',
    token: {
      decimals: 6,
      supply: 1_000_000_000_000_000,
      mintAuthority: mintDisabled ? null : 'ACTIVE_FALLBACK',
      freezeAuthority: freezeDisabled ? null : 'ACTIVE_FALLBACK',
    },
    rugged: false,
    token_extensions: tokenExtensions,
    risks,
    score: normScore,
    score_normalised: normScore,
    totalHolders: holderCount,
    creatorBalance: devPct > 0 ? Math.round((devPct / 100) * 1_000_000_000_000_000) : 0,
    topHolders,
    markets: graduatedLpVerified
      ? [
          {
            pubkey: graduatedPool,
            marketType: launchpad === 'met-dbc' ? 'meteora_damm_v2' : launchpad,
            lp: {
              lpLockedPct: 95,
              baseUSD: Math.round(pairLiq / 2),
              quoteUSD: Math.round(pairLiq / 2),
            },
          },
        ]
      : [],
  };
}

async function fetchRugCheck(mint: string, pair?: DexPairLike): Promise<RugCheckReportLike | null> {
  const cached = rugCache.get(mint);
  if (cached && Date.now() - cached.ts < RUG_CACHE_TTL_MS) {
    return cached.data;
  }
  const url = `https://api.rugcheck.xyz/v1/tokens/${encodeURIComponent(mint)}/report`;
  let data = await fetchJsonWithTimeout<RugCheckReportLike>(url, 3200);
  if (!data) {
    data = await fetchJupiterTokenV2Fallback(mint, pair);
  }
  rugCache.set(mint, { ts: Date.now(), data });
  if (rugCache.size > 200) {
    const oldestKey = rugCache.keys().next().value;
    if (oldestKey) rugCache.delete(oldestKey);
  }
  return data;
}

const JUPITER_V2_BASES = ['https://lite-api.jup.ag', 'https://api.jup.ag'] as const;
const SOLANA_RPC_BASES = [
  'https://api.mainnet-beta.solana.com',
  'https://solana-rpc.publicnode.com',
] as const;

async function fetchJupiterTokenV2Raw(mint: string): Promise<JupiterTokenV2Like | null> {
  for (const base of JUPITER_V2_BASES) {
    const url = `${base}/tokens/v2/search?query=${encodeURIComponent(mint)}`;
    const list = await fetchJsonWithTimeout<JupiterTokenV2Like[]>(url, 3200);
    if (!Array.isArray(list)) continue;
    const found = list.find((item) => String(item?.id ?? '').trim() === mint);
    if (found) return found;
  }
  return null;
}

async function fetchTopHolderSolBalances(owners: string[]): Promise<number[] | null> {
  if (owners.length < 4) return null;
  for (const rpcUrl of SOLANA_RPC_BASES) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3200);
    try {
      const resp = await fetch(rpcUrl, {
        method: 'POST',
        signal: controller.signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 1,
          method: 'getMultipleAccounts',
          params: [owners.slice(0, 10), { encoding: 'base64', dataSlice: { offset: 0, length: 0 } }],
        }),
      });
      clearTimeout(timer);
      if (!resp.ok) continue;
      const json = (await resp.json()) as {
        result?: { value?: Array<{ lamports?: number } | null> };
      };
      const values = json?.result?.value;
      if (!Array.isArray(values) || values.length < 4) continue;
      return values.map((acc) =>
        acc && typeof acc.lamports === 'number'
          ? Number((acc.lamports / 1_000_000_000).toFixed(4))
          : 0
      );
    } catch {
      clearTimeout(timer);
      continue;
    }
  }
  return null;
}

async function evaluateMicro1mLiveStructureCheck(
  pairAddress: string,
  isFreshGrad: boolean
): Promise<GateCheck | null> {
  if (!pairAddress) return null;
  const url = `https://api.geckoterminal.com/api/v2/networks/solana/pools/${encodeURIComponent(
    pairAddress
  )}/ohlcv/minute?aggregate=1&limit=12`;
  const payload = await fetchJsonWithTimeout<{
    data?: { attributes?: { ohlcv_list?: number[][] } };
  }>(url, 3200);
  const rawList = payload?.data?.attributes?.ohlcv_list;
  const candles = Array.isArray(rawList)
    ? [...rawList]
        .filter((c) => Array.isArray(c) && c.length >= 6)
        .sort((a, b) => a[0] - b[0])
    : [];

  if (candles.length < 3) {
    return {
      id: isFreshGrad ? 'fresh_grad_1m_reclaim' : 'micro_1m_live_momentum',
      layer: 'ANTI_TOP',
      label: '[v8.0] Verifikasi Candle 1-Menit Terakhir (Anti Beli Buta < $100K)',
      passed: false,
      severity: 'WAIT_DIP',
      actual: `OHLCV 1m hanya ${candles.length} bar (< 3 bar)`,
      threshold: 'Minimal 3 bar 1-menit aktif untuk verifikasi struktur < $100K',
      detail:
        'TUNGGU KONFIRMASI (v8.0): Data candle 1-menit belum tersedia/kurang dari 3 bar — dilarang entry buta di MC < $100K.',
    };
  }

  const last = candles[candles.length - 1];
  const prev = candles[candles.length - 2];
  const [, open, high, low, close] = last;
  const range = high - low;
  const rangePct = low > 0 ? (range / low) * 100 : 0;
  const upperWickPct = range > 0 ? ((high - Math.max(open, close)) / range) * 100 : 0;
  const floorLow = Math.min(...candles.map((c) => c[3]));
  const lastBodyPct = open > 0 ? ((close - open) / open) * 100 : 0;
  const twoRed1m = close < open && prev[4] < prev[1];

  let vwapNum = 0;
  let vwapDen = 0;
  let greenVol = 0;
  for (const [, o, h, l, c, v] of candles) {
    const vol = Math.max(0, v);
    vwapNum += ((h + l + c) / 3) * vol;
    vwapDen += vol;
    if (c >= o) greenVol += vol;
  }
  const vwap1m = vwapDen > 0 ? vwapNum / vwapDen : close;
  const vwapDevPct = vwap1m > 0 ? ((close - vwap1m) / vwap1m) * 100 : 0;
  const greenVolSharePct = vwapDen > 0 ? (greenVol / vwapDen) * 100 : 50;
  const prevLow = prev[3];
  const recent2Low = Math.min(low, prevLow);
  const higherLow1m = recent2Low >= floorLow * 1.005 || low >= prevLow;

  if (isFreshGrad) {
    const wickOk = upperWickPct <= 35;
    const vwapCeilingOk = vwapDevPct <= 10.0;
    const floorOk = floorLow <= 0 || close >= floorLow * 1.02;
    const bodyOk = lastBodyPct >= 0.0 && !twoRed1m;
    const reclaimOk = vwapDevPct >= -2.0 || (higherLow1m && greenVolSharePct >= 52);
    const passed = wickOk && vwapCeilingOk && floorOk && bodyOk && reclaimOk;

    return {
      id: 'fresh_grad_1m_reclaim',
      layer: 'ANTI_TOP',
      label: '[Faktor 4 · v8.0] Pola 1m Flush → Higher Low → Reclaim (VWAP <= +10%)',
      passed,
      severity: !floorOk || !bodyOk ? 'HARD_VETO' : 'WAIT_DIP',
      actual: `Wick ${upperWickPct.toFixed(0)}% · Body ${lastBodyPct >= 0 ? '+' : ''}${lastBodyPct.toFixed(
        1
      )}% · 1m VWAP ${vwapDevPct >= 0 ? '+' : ''}${vwapDevPct.toFixed(1)}% · GreenVol ${greenVolSharePct.toFixed(0)}%`,
      threshold: '>=3 bar 1m, Hijau (>=0%), Wick <= 35%, 1m VWAP [-2%..+10%]',
      detail: passed
        ? 'Candle 1-menit terkonfirmasi hijau bersih dekat VWAP dengan reclaim sehat.'
        : !floorOk || !bodyOk
        ? `DITOLAK (Faktor 4): Candle 1-menit merah/dump pasca-migrasi (Body ${lastBodyPct.toFixed(1)}%).`
        : !wickOk
        ? `TUNGGU DIP (Faktor 4): Sumbu atas 1-menit terlalu panjang (${upperWickPct.toFixed(0)}% > 35%).`
        : !vwapCeilingOk
        ? `TUNGGU DIP (Faktor 4 Anti-Chase): Harga sudah melambung ${vwapDevPct.toFixed(1)}% di atas VWAP 1m (> +10%).`
        : `TUNGGU (Faktor 4): Belum reclaim 1m VWAP (${vwapDevPct.toFixed(1)}%) / Higher Low.`,
    };
  }

  // Intraday < $100K Live 1-Minute Anti-Dump-Start & Anti-Chase Guard
  const peak3m = Math.max(...candles.slice(-3).map((c) => c[2]));
  const dd3mPct = peak3m > 0 ? Math.max(0, ((peak3m - close) / peak3m) * 100) : 0;
  const wick1mReject = rangePct >= 2.5 && upperWickPct >= 38.0;
  const dump1mStarted =
    twoRed1m || lastBodyPct <= -3.5 || (dd3mPct >= 7.5 && close < open) || wick1mReject;
  const recentVols = candles.slice(-5).map((c) => Math.max(0, c[5]));
  const peakPrevVol = recentVols.length >= 4 ? Math.max(...recentVols.slice(0, -1)) : 0;
  const vol1mDried = peakPrevVol > 0 && recentVols[recentVols.length - 1] < peakPrevVol * 0.25 && lastBodyPct < 2.0;
  const vwap1mOverextended = vwapDevPct > 12.0;
  const passed = !dump1mStarted && !vol1mDried && !vwap1mOverextended;

  const reasons: string[] = [];
  if (twoRed1m) reasons.push('2 candle 1m terakhir MERAH beruntun');
  if (lastBodyPct <= -3.5) reasons.push(`candle 1m merah dalam (${lastBodyPct.toFixed(1)}%)`);
  if (dd3mPct >= 7.5 && close < open) reasons.push(`turun -${dd3mPct.toFixed(1)}% dari puncak 3m`);
  if (wick1mReject) reasons.push(`jarum penolakan 1m panjang (${upperWickPct.toFixed(0)}% >= 38%)`);
  if (vol1mDried) reasons.push('volume 1m anjlok < 25% dari puncaknya');
  if (vwap1mOverextended) reasons.push(`overextended +${vwapDevPct.toFixed(1)}% di atas VWAP 1m (> +12%)`);

  return {
    id: 'micro_1m_live_momentum',
    layer: 'ANTI_TOP',
    label: '[v8.0] Guard Candle 1-Menit Live & Anti-Chase VWAP (< $100K)',
    passed,
    severity: dump1mStarted ? 'HARD_VETO' : 'WAIT_DIP',
    actual: `1m Body ${lastBodyPct >= 0 ? '+' : ''}${lastBodyPct.toFixed(1)}% · Wick ${upperWickPct.toFixed(0)}% · DD3m -${dd3mPct.toFixed(1)}% · 1m VWAP ${vwapDevPct >= 0 ? '+' : ''}${vwapDevPct.toFixed(1)}%`,
    threshold: 'Bebas 2-red 1m, body > -3.5%, wick < 38%, 1m VWAP <= +12%, volume 1m aktif',
    detail: passed
      ? `Candle 1-menit aktif & sehat dekat VWAP (${vwapDevPct >= 0 ? '+' : ''}${vwapDevPct.toFixed(1)}%).`
      : `DITOLAK (v8.0 1m Dump Guard): ${reasons.join('; ')}.`,
  };
}

function needsLatestDexFallback(pair: DexPairLike | null): boolean {
  if (!pair) return true;
  const liq = Number(pair.liquidity?.usd) || 0;
  const dex = String(pair.dexId ?? '').trim().toLowerCase();
  if (liq < 5_000 || BONDING_CURVE_DEX_IDS.has(dex)) return true;
  const poolCount = Math.max(1, Number(pair.poolCount) || 1);
  const volH1 = Number(pair.volume?.h1) || 0;
  const mc = Number(pair.marketCap) || Number(pair.fdv) || 0;
  return poolCount <= 1 && (volH1 >= 150_000 || (mc >= 120_000 && volH1 >= 45_000));
}

function selectBestSolanaPair(pairs: DexPairLike[], mint: string): DexPairLike | null {
  const seen = new Set<string>();
  const solPairs: DexPairLike[] = [];
  for (const p of pairs) {
    if (
      String(p.chainId ?? '').toLowerCase() !== 'solana' ||
      String(p.baseToken?.address ?? '').trim() !== mint
    ) {
      continue;
    }
    const addr = String(p.pairAddress ?? '').trim();
    if (addr) {
      if (seen.has(addr)) continue;
      seen.add(addr);
    }
    solPairs.push(p);
  }
  if (solPairs.length === 0) return null;

  const activePoolCount = Math.max(
    1,
    solPairs.filter(
      (c) =>
        (Number(c.liquidity?.usd) || 0) >= 2_000 &&
        Boolean(VERIFIED_HARD_QUOTE_MINTS[String(c.quoteToken?.address ?? '').trim()])
    ).length
  );
  const anyBoosted = solPairs.some((c) => (Number(c.boosts?.active) || 0) > 0);
  const richestInfo =
    solPairs.find(
      (c) =>
        (Array.isArray(c.info?.socials) && c.info.socials.length > 0) ||
        (Array.isArray(c.info?.websites) && c.info.websites.length > 0)
    )?.info ?? solPairs[0].info;

  solPairs.sort((a, b) => {
    const aHard = VERIFIED_HARD_QUOTE_MINTS[String(a.quoteToken?.address ?? '')] ? 1 : 0;
    const bHard = VERIFIED_HARD_QUOTE_MINTS[String(b.quoteToken?.address ?? '')] ? 1 : 0;
    if (aHard !== bHard) return bHard - aHard;
    const aNonBc = BONDING_CURVE_DEX_IDS.has(String(a.dexId ?? '').toLowerCase()) ? 0 : 1;
    const bNonBc = BONDING_CURVE_DEX_IDS.has(String(b.dexId ?? '').toLowerCase()) ? 0 : 1;
    if (aNonBc !== bNonBc) return bNonBc - aNonBc;
    const liqDiff = (Number(b.liquidity?.usd) || 0) - (Number(a.liquidity?.usd) || 0);
    if (liqDiff !== 0) return liqDiff;
    return (Number(b.volume?.h1) || 0) - (Number(a.volume?.h1) || 0);
  });

  const winner = solPairs[0];
  return {
    ...winner,
    poolCount: activePoolCount,
    boosts: anyBoosted ? { active: Math.max(1, Number(winner.boosts?.active) || 1) } : winner.boosts,
    info: winner.info ?? richestInfo,
  };
}

function buildTokenLinks(mint: string, pairAddress: string) {
  return {
    dexScreener: `https://dexscreener.com/solana/${pairAddress || mint}`,
    jupiter: `https://jup.ag/swap/SOL-${mint}`,
    solscan: `https://solscan.io/token/${mint}`,
    rugcheck: `https://rugcheck.xyz/tokens/${mint}`,
  };
}

/**
 * Full 4-Layer Deep Audit of a single Solana pair (Security + AntiTop + Jupiter Execution + Score).
 */
export async function auditSinglePair(
  pair: DexPairLike,
  cfg: ScanConfig
): Promise<AuditedToken> {
  const mint = String(pair.baseToken?.address ?? '').trim();
  const pairAddress = String(pair.pairAddress ?? '').trim();

  // Layer 2 runs in-memory first (~0.1ms)
  const antiTop = evaluateAntiTopLayer(pair, cfg);
  const minHolders = antiTop.corridor?.minHolders ?? 75;

  const isFreshGrad = Boolean(antiTop.metrics.isFreshGradIgnition);
  const isUnder100kIntraday =
    antiTop.metrics.spotMc > 0 &&
    antiTop.metrics.spotMc < 100_000 &&
    antiTop.metrics.ageMinutes < 20 * 60;
  const isUnder250kIntraday =
    antiTop.metrics.spotMc > 0 &&
    antiTop.metrics.spotMc < 250_000 &&
    !antiTop.metrics.isVeteranSwing &&
    !antiTop.metrics.isMegaHypeConviction;

  // Run Layer 1 (RugCheck + Fail-Closed Fallback) + Layer 3 (Jupiter dual-size round-trip)
  // + v8.0 Universal Real Money Guard + Mandatory 1m Live Dump Guard for ALL intraday < $100K
  const [rugData, execution, jupTokenRaw, live1mCheck] = await Promise.all([
    fetchRugCheck(mint, pair),
    evaluateExecutionLayer(mint, cfg),
    fetchJupiterTokenV2Raw(mint),
    isFreshGrad || isUnder100kIntraday
      ? evaluateMicro1mLiveStructureCheck(pairAddress, isFreshGrad)
      : Promise.resolve(null),
  ]);

  let holderSolBalances: number[] | null = null;
  if ((isFreshGrad || isUnder250kIntraday) && rugData) {
    const pureOwners = extractTopPureHolderOwners(rugData, pair, 10);
    if (pureOwners.length >= 4) {
      holderSolBalances = await fetchTopHolderSolBalances(pureOwners);
    }
  }

  if (live1mCheck) {
    antiTop.checks.push(live1mCheck);
    if (!live1mCheck.passed) {
      antiTop.passed = false;
      if (live1mCheck.severity === 'HARD_VETO') {
        antiTop.vetoReasons.push(live1mCheck.detail);
      } else {
        antiTop.isPullbackWatch = true;
        antiTop.waitReasons.push(live1mCheck.detail);
      }
    }
  }

  const security = evaluateSecurityLayer(
    pair,
    rugData,
    minHolders,
    Boolean(antiTop.metrics.isVeteranSwing),
    Boolean(antiTop.metrics.isMicroScalp),
    isFreshGrad,
    Boolean(antiTop.metrics.isMegaHypeConviction),
    jupTokenRaw,
    holderSolBalances,
    isUnder250kIntraday
  );
  const { verdict, verdictHeadline, totalScore, pillars, tradePlan } = computeScoreAndVerdict(
    security,
    antiTop,
    execution,
    cfg
  );

  return {
    mint,
    pairAddress,
    dexId: String(pair.dexId ?? 'solana'),
    name: String(pair.baseToken?.name ?? 'Unknown'),
    symbol: String(pair.baseToken?.symbol ?? 'SOL'),
    priceUsd: Number(pair.priceUsd) || 0,
    verdict,
    verdictHeadline,
    totalScore,
    pillars,
    security,
    antiTop,
    execution,
    tradePlan,
    links: buildTokenLinks(mint, pairAddress),
    auditedAt: Date.now(),
    signalTrack: antiTop.metrics.signalTrack ?? 'EARLY_MICROCAP',
  };
}

/**
 * Single-Mint Deep Forensic Audit (for checking ANY contract address before buying with real money).
 */
export async function inspectSingleMint(
  rawMint: string,
  partialCfg?: Partial<ScanConfig>
): Promise<AuditedToken | null> {
  const mint = rawMint.trim();
  if (!isValidSolanaMint(mint)) {
    throw new Error('Alamat kontrak Solana tidak valid (harus Base58 32–44 karakter).');
  }
  const cfg: ScanConfig = { ...DEFAULT_SCAN_CONFIG, ...(partialCfg ?? {}) };
  const url = `https://api.dexscreener.com/tokens/v1/solana/${encodeURIComponent(mint)}`;
  const v1Pairs = await fetchJsonWithTimeout<DexPairLike[]>(url, 4000);
  let allPairs: DexPairLike[] = Array.isArray(v1Pairs) ? [...v1Pairs] : [];
  let bestPair = selectBestSolanaPair(allPairs, mint);

  // v5.7 Fix: fallback to /latest/dex/tokens/ for Meteora DAMM-v2 / bonding-curve tokens missed by v1
  if (needsLatestDexFallback(bestPair)) {
    const latest = await fetchJsonWithTimeout<{ pairs?: DexPairLike[] }>(
      `https://api.dexscreener.com/latest/dex/tokens/${encodeURIComponent(mint)}`,
      4000
    );
    if (Array.isArray(latest?.pairs) && latest.pairs.length > 0) {
      allPairs = [...allPairs, ...latest.pairs];
      bestPair = selectBestSolanaPair(allPairs, mint);
    }
  }
  if (!bestPair) return null;
  return auditSinglePair(bestPair, cfg);
}

/**
 * Bounded concurrency pool to respect public API rate limits cleanly (max 4 concurrent Stage-2 audits).
 */
async function mapBounded<T, R>(
  items: T[],
  concurrency: number,
  worker: (item: T) => Promise<R>
): Promise<R[]> {
  const results: R[] = new Array(items.length);
  let cursor = 0;

  async function runWorker() {
    while (cursor < items.length) {
      const idx = cursor++;
      results[idx] = await worker(items[idx]);
    }
  }

  const workers = Array.from({ length: Math.min(concurrency, items.length) }, () => runWorker());
  await Promise.all(workers);
  return results;
}

/**
 * Live Multi-Feed Discovery + Clean 4-Layer Pipeline Scan.
 * Pulls real organic & trending Solana pools from DexScreener + GeckoTerminal without rate-limit storms.
 */
export async function runLiveCleanScan(partialCfg?: Partial<ScanConfig>): Promise<ScanSummary> {
  const t0 = Date.now();
  const cfg: ScanConfig = { ...DEFAULT_SCAN_CONFIG, ...(partialCfg ?? {}) };
  const feedNotes: string[] = [];

  // 1. Staggered GeckoTerminal 5m (p1+p2)/1h (p1+p2)/6h + Parallel Organic DexScreener Feeds (10 Feeds, ZERO Paid-Boost Spam!)
  const fetchGeckoStaggered = async () => {
    const gtNew = await fetchJsonWithTimeout<{ data?: Array<Record<string, unknown>> }>(
      'https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page=1',
      4000
    );
    await new Promise((r) => setTimeout(r, 350));
    const gt5m = await fetchJsonWithTimeout<{ data?: Array<Record<string, unknown>> }>(
      'https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?duration=5m&page=1',
      4000
    );
    await new Promise((r) => setTimeout(r, 350));
    const gt5mP2 = await fetchJsonWithTimeout<{ data?: Array<Record<string, unknown>> }>(
      'https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?duration=5m&page=2',
      4000
    );
    await new Promise((r) => setTimeout(r, 350));
    const gt1h = await fetchJsonWithTimeout<{ data?: Array<Record<string, unknown>> }>(
      'https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?duration=1h&page=1',
      4000
    );
    await new Promise((r) => setTimeout(r, 350));
    const gt1hP2 = await fetchJsonWithTimeout<{ data?: Array<Record<string, unknown>> }>(
      'https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?duration=1h&page=2',
      4000
    );
    await new Promise((r) => setTimeout(r, 350));
    const gt6h = await fetchJsonWithTimeout<{ data?: Array<Record<string, unknown>> }>(
      'https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?duration=6h&page=1',
      4000
    );
    await new Promise((r) => setTimeout(r, 350));
    const gt24h = await fetchJsonWithTimeout<{ data?: Array<Record<string, unknown>> }>(
      'https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?duration=24h&page=1',
      4000
    );
    return [gtNew, gt5m, gt5mP2, gt1h, gt1hP2, gt6h, gt24h] as const;
  };

  type JupV2Token = {
    id?: string;
    mcap?: number;
    fdv?: number;
    liquidity?: number;
    graduatedPool?: string;
  };

  const [
    [gtNew, gt5m, gt5mP2, gt1h, gt1hP2, gt6h, gt24h],
    dsPump,
    dsMet,
    dsRay,
    dsEtch,
    dsCto,
    dsProfiles,
    jupOrganic5m,
    jupTrending5m,
    jupTopTraded5m,
    jupOrganic1h,
    jupOrganic6h,
    jupTrending24h,
    jupRecentGrad,
  ] = await Promise.all([
    fetchGeckoStaggered(),
    fetchJsonWithTimeout<{ pairs?: DexPairLike[] }>(
      'https://api.dexscreener.com/latest/dex/search?q=pumpswap',
      4000
    ),
    fetchJsonWithTimeout<{ pairs?: DexPairLike[] }>(
      'https://api.dexscreener.com/latest/dex/search?q=meteora',
      4000
    ),
    fetchJsonWithTimeout<{ pairs?: DexPairLike[] }>(
      'https://api.dexscreener.com/latest/dex/search?q=raydium',
      4000
    ),
    fetchJsonWithTimeout<{ pairs?: DexPairLike[] }>(
      'https://api.dexscreener.com/latest/dex/search?q=ETCH',
      4000
    ),
    fetchJsonWithTimeout<Array<{ chainId?: string; tokenAddress?: string }>>(
      'https://api.dexscreener.com/community-takeovers/latest/v1',
      4000
    ),
    fetchJsonWithTimeout<Array<{ chainId?: string; tokenAddress?: string }>>(
      'https://api.dexscreener.com/token-profiles/latest/v1',
      4000
    ),
    fetchJsonWithTimeout<JupV2Token[]>(
      'https://lite-api.jup.ag/tokens/v2/toporganicscore/5m?limit=50',
      3500
    ),
    fetchJsonWithTimeout<JupV2Token[]>(
      'https://lite-api.jup.ag/tokens/v2/toptrending/5m?limit=50',
      3500
    ),
    fetchJsonWithTimeout<JupV2Token[]>(
      'https://lite-api.jup.ag/tokens/v2/toptraded/5m?limit=50',
      3500
    ),
    fetchJsonWithTimeout<JupV2Token[]>(
      'https://lite-api.jup.ag/tokens/v2/toporganicscore/1h?limit=50',
      3500
    ),
    fetchJsonWithTimeout<JupV2Token[]>(
      'https://lite-api.jup.ag/tokens/v2/toporganicscore/6h?limit=50',
      3500
    ),
    fetchJsonWithTimeout<JupV2Token[]>(
      'https://lite-api.jup.ag/tokens/v2/toptrending/24h?limit=50',
      3500
    ),
    fetchJsonWithTimeout<JupV2Token[]>(
      'https://lite-api.jup.ag/tokens/v2/recent',
      3500
    ),
  ]);

  const organicScoreByMint = new Map<string, number>();
  const recordMint = (mint: string, weight: number) => {
    if (isValidSolanaMint(mint) && !VERIFIED_HARD_QUOTE_MINTS[mint]) {
      organicScoreByMint.set(mint, (organicScoreByMint.get(mint) ?? 0) + weight);
    }
  };

  const extractGtMints = (payload: { data?: Array<Record<string, unknown>> } | null, label: string) => {
    if (!payload?.data) {
      feedNotes.push(`${label}: unavailable`);
      return;
    }
    let added = 0;
    for (const pool of payload.data) {
      const rel = (pool.relationships as Record<string, { data?: { id?: string } }> | undefined)
        ?.base_token?.data?.id;
      if (typeof rel === 'string' && rel.startsWith('solana_')) {
        const mint = rel.slice('solana_'.length);
        if (isValidSolanaMint(mint) && !VERIFIED_HARD_QUOTE_MINTS[mint]) {
          recordMint(mint, 3);
          added++;
        }
      }
    }
    feedNotes.push(`${label}: ${added} mints`);
  };

  extractGtMints(gtNew, 'GeckoTerminal New Pools');
  extractGtMints(gt5m, 'GeckoTerminal 5m Trending');
  extractGtMints(gt5mP2, 'GeckoTerminal 5m Page 2');
  extractGtMints(gt1h, 'GeckoTerminal 1h Revival');
  extractGtMints(gt1hP2, 'GeckoTerminal 1h Page 2');
  extractGtMints(gt6h, 'GeckoTerminal 6h Daily Consolidation');
  extractGtMints(gt24h, 'GeckoTerminal 24h Veteran Swing');

  for (const [searchPayload, label] of [
    [dsPump, 'DexScreener PumpSwap'],
    [dsMet, 'DexScreener Meteora'],
    [dsRay, 'DexScreener Raydium'],
  ] as const) {
    if (!Array.isArray(searchPayload?.pairs)) continue;
    let added = 0;
    for (const p of searchPayload.pairs) {
      if (String(p.chainId ?? '').toLowerCase() !== 'solana') continue;
      const mint = String(p.baseToken?.address ?? '').trim();
      if (isValidSolanaMint(mint) && !VERIFIED_HARD_QUOTE_MINTS[mint]) {
        recordMint(mint, 2);
        added++;
      }
    }
    feedNotes.push(`${label}: ${added} mints`);
  }

  if (Array.isArray(dsEtch?.pairs)) {
    let added = 0;
    for (const p of dsEtch.pairs) {
      if (String(p.chainId ?? '').toLowerCase() !== 'solana') continue;
      const dexId = String(p.dexId ?? '').trim().toLowerCase();
      const qAddr = String(p.quoteToken?.address ?? '').trim();
      const liqUsd = Number(p.liquidity?.usd) || 0;
      const mint = String(p.baseToken?.address ?? '').trim();
      if (
        !BONDING_CURVE_DEX_IDS.has(dexId) &&
        Boolean(VERIFIED_HARD_QUOTE_MINTS[qAddr]) &&
        liqUsd >= 7_000 &&
        isValidSolanaMint(mint) &&
        !VERIFIED_HARD_QUOTE_MINTS[mint]
      ) {
        recordMint(mint, 2);
        added++;
      }
    }
    feedNotes.push(`DexScreener Etchy/WBTC: ${added} mints`);
  }

  for (const [arr, label, weight] of [
    [dsCto, 'DexScreener CTO', 3],
    [dsProfiles, 'DexScreener Token Profiles', 3],
  ] as const) {
    if (!Array.isArray(arr)) continue;
    let added = 0;
    for (const item of arr) {
      if (String(item.chainId ?? '').toLowerCase() !== 'solana') continue;
      const mint = String(item.tokenAddress ?? '').trim();
      if (isValidSolanaMint(mint) && !VERIFIED_HARD_QUOTE_MINTS[mint]) {
        recordMint(mint, weight);
        added++;
        if (added >= 20) break;
      }
    }
    feedNotes.push(`${label}: ${added} mints`);
  }

  for (const [jupArr, label, minMc, maxMc] of [
    [jupOrganic5m, 'Jupiter Organic 5m', 18_000, 150_000_000],
    [jupTrending5m, 'Jupiter Trending 5m', 18_000, 150_000_000],
    [jupTopTraded5m, 'Jupiter TopTraded 5m', 18_000, 150_000_000],
    [jupOrganic1h, 'Jupiter Organic 1h', 18_000, 150_000_000],
    [jupOrganic6h, 'Jupiter Organic 6h', 18_000, 150_000_000],
    [jupTrending24h, 'Jupiter Trending 24h', 18_000, 150_000_000],
    [jupRecentGrad, 'Jupiter Recent Graduated', 8_500, 1_500_000],
  ] as const) {
    if (!Array.isArray(jupArr)) {
      feedNotes.push(`${label}: unavailable`);
      continue;
    }
    let added = 0;
    for (const item of jupArr) {
      const mint = String(item?.id ?? '').trim();
      const mc = Number(item?.mcap) || Number(item?.fdv) || 0;
      const liq = Number(item?.liquidity) || 0;
      const hasGrad = Boolean(item?.graduatedPool) || liq >= 7_000;
      if (!hasGrad || mc < minMc || mc > maxMc) continue;
      if (isValidSolanaMint(mint) && !VERIFIED_HARD_QUOTE_MINTS[mint]) {
        recordMint(mint, 4);
        added++;
      }
    }
    feedNotes.push(`${label}: ${added} mints`);
  }

  // 2. Batch-fetch live market data prioritizing organic trending & fresh profile mints (max 100 candidates)
  const mintList = Array.from(organicScoreByMint.entries())
    .sort((a, b) => b[1] - a[1])
    .map(([m]) => m)
    .slice(0, 100);
  const chunks: string[][] = [];
  for (let i = 0; i < mintList.length; i += 30) {
    chunks.push(mintList.slice(i, i + 30));
  }

  const pairBatches = await Promise.all(
    chunks.map((chunk) =>
      fetchJsonWithTimeout<DexPairLike[]>(
        `https://api.dexscreener.com/tokens/v1/solana/${chunk.join(',')}`,
        4000
      )
    )
  );

  const pairsByMint = new Map<string, DexPairLike[]>();
  for (const batch of pairBatches) {
    if (!Array.isArray(batch)) continue;
    for (const p of batch) {
      if (String(p.chainId ?? '').toLowerCase() !== 'solana') continue;
      const mint = String(p.baseToken?.address ?? '').trim();
      if (!mint) continue;
      const existing = pairsByMint.get(mint);
      if (existing) existing.push(p);
      else pairsByMint.set(mint, [p]);
    }
  }

  // v5.8 Fast Parallel Batch Fallback: enrich missing / bonding-curve / low-LP & truncated multi-pool mints via /latest/dex/tokens/
  const needsLatestMeta: Array<{ tier: number; volH1: number; mint: string }> = [];
  for (const m of mintList) {
    const bestV1 = selectBestSolanaPair(pairsByMint.get(m) ?? [], m);
    if (!needsLatestDexFallback(bestV1)) continue;
    const liq = Number(bestV1?.liquidity?.usd) || 0;
    const dex = String(bestV1?.dexId ?? '').trim().toLowerCase();
    const isMissingOrCurve = !bestV1 || liq < 5_000 || BONDING_CURVE_DEX_IDS.has(dex);
    needsLatestMeta.push({
      tier: isMissingOrCurve ? 2 : 1,
      volH1: Number(bestV1?.volume?.h1) || 0,
      mint: m,
    });
  }
  if (needsLatestMeta.length > 0) {
    needsLatestMeta.sort((a, b) => (b.tier !== a.tier ? b.tier - a.tier : b.volH1 - a.volH1));
    const latestMints = needsLatestMeta.slice(0, 50).map((x) => x.mint);
    const latestTarget = new Set(latestMints);
    const latestChunks: string[][] = [];
    for (let i = 0; i < latestMints.length; i += 25) {
      latestChunks.push(latestMints.slice(i, i + 25));
    }
    const latestResponses = await Promise.all(
      latestChunks.map((chunk) =>
        fetchJsonWithTimeout<{ pairs?: DexPairLike[] }>(
          `https://api.dexscreener.com/latest/dex/tokens/${chunk.join(',')}`,
          4000
        )
      )
    );
    for (const latestResp of latestResponses) {
      if (!Array.isArray(latestResp?.pairs)) continue;
      for (const p of latestResp.pairs) {
        if (String(p.chainId ?? '').toLowerCase() !== 'solana') continue;
        const mint = String(p.baseToken?.address ?? '').trim();
        if (!latestTarget.has(mint)) continue;
        const existing = pairsByMint.get(mint);
        if (existing) existing.push(p);
        else pairsByMint.set(mint, [p]);
      }
    }
  }

  // 3. Stage 1 In-Memory Pre-Filter (O(1) math, zero external calls)
  const preFiltered: Array<{ pair: DexPairLike; priority: number }> = [];
  for (const [mint, pairs] of pairsByMint.entries()) {
    const best = selectBestSolanaPair(pairs, mint);
    if (!best) continue;
    const mc = Number(best.marketCap) || Number(best.fdv) || 0;
    const liq = Number(best.liquidity?.usd) || 0;
    const quoteMint = String(best.quoteToken?.address ?? '').trim();

    // Must have verified hard quote, basic liquidity, and sit in J3 Micro-Scalp / J1 Early / J2 Veteran range
    if (!VERIFIED_HARD_QUOTE_MINTS[quoteMint]) continue;
    const volH1 = Number(best.volume?.h1) || 0;
    const createdAt = Number(best.pairCreatedAt) || 0;
    const ageMin = createdAt > 0 ? Math.max(1, (Date.now() - createdAt) / 60_000) : 60;
    const dexLower = String(best.dexId ?? '').trim().toLowerCase();
    const inMicroScalp =
      mc >= 19_500 &&
      mc <= 43_000 &&
      liq >= 8_500 &&
      liq / Math.max(1, mc) >= 0.22 &&
      !BONDING_CURVE_DEX_IDS.has(dexLower);
    const inBasicRange = mc > 42_000 && mc <= 450_000 && liq >= 10_000;
    const inViralBaseD = mc > 450_000 && mc <= 900_000 && volH1 >= 220_000 && liq >= 38_000;
    const inVeteranSwing =
      mc >= 850_000 && mc <= 10_000_000 && ageMin >= 10_080 && liq >= 80_000 && volH1 >= 18_000;
    const inMegaHype =
      mc >= 850_000 &&
      mc <= 150_000_000 &&
      ageMin >= 120 &&
      liq >= 120_000 &&
      volH1 >= 200_000 &&
      !BONDING_CURVE_DEX_IDS.has(dexLower);
    if (!inMicroScalp && !inBasicRange && !inViralBaseD && !inVeteranSwing && !inMegaHype) continue;

    const s1 = evaluateAntiTopLayer(best, cfg);
    // Prioritize J4 Fresh-Grad Ignition (5) -> J5 Mega-Hype / J3 Micro-Scalp / Sleeper Revival (4) -> Passing (3) -> Pullback (2)
    const priority = s1.passed
      ? s1.metrics.isFreshGradIgnition
        ? 5
        : s1.metrics.isMegaHypeConviction || s1.metrics.isMicroScalp || s1.metrics.isSleeperRevival
        ? 4
        : 3
      : s1.isPullbackWatch
      ? 2
      : 1;
    preFiltered.push({ pair: best, priority });
  }

  preFiltered.sort((a, b) => {
    if (b.priority !== a.priority) return b.priority - a.priority;
    return (Number(b.pair.volume?.m5) || 0) - (Number(a.pair.volume?.m5) || 0);
  });

  // Cap deep Stage-2 audits at 10 with bounded concurrency (4 at a time) -> fast & rate-limit safe!
  const stage2Queue = preFiltered.slice(0, 10).map((x) => x.pair);
  const stage1PassedCount = preFiltered.filter((x) => x.priority >= 2).length;

  const audited = await mapBounded(stage2Queue, 4, (pair) => auditSinglePair(pair, cfg));

  // Rank: ENTRY_READY first, then WATCH_PULLBACK, then REJECTED; within each by totalScore desc
  const verdictOrder = { ENTRY_READY: 0, WATCH_PULLBACK: 1, REJECTED: 2 };
  audited.sort((a, b) => {
    if (verdictOrder[a.verdict] !== verdictOrder[b.verdict]) {
      return verdictOrder[a.verdict] - verdictOrder[b.verdict];
    }
    return b.totalScore - a.totalScore;
  });

  return {
    scannedAt: Date.now(),
    durationMs: Date.now() - t0,
    discoveredCount: mintList.length,
    stage1PassedCount,
    stage2AuditedCount: audited.length,
    entryReadyCount: audited.filter((t) => t.verdict === 'ENTRY_READY').length,
    watchPullbackCount: audited.filter((t) => t.verdict === 'WATCH_PULLBACK').length,
    rejectedCount: audited.filter((t) => t.verdict === 'REJECTED').length,
    config: cfg,
    tokens: audited,
    feedNotes,
  };
}
