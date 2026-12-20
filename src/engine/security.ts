import {
  KNOWN_PROTOCOL_AUTHORITIES,
  VERIFIED_HARD_QUOTE_MINTS,
} from './constants.ts';
import type { GateCheck, SecurityAuditResult } from './types.ts';

export interface DexPairLike {
  chainId?: string;
  dexId?: string;
  pairAddress?: string;
  pairCreatedAt?: number;
  priceUsd?: string | number;
  marketCap?: number;
  fdv?: number;
  baseToken?: { address?: string; name?: string; symbol?: string };
  quoteToken?: { address?: string; name?: string; symbol?: string };
  liquidity?: { usd?: number; base?: number; quote?: number };
  volume?: { m5?: number; h1?: number; h6?: number; h24?: number };
  priceChange?: { m5?: number; h1?: number; h6?: number; h24?: number };
  txns?: {
    m5?: { buys?: number; sells?: number };
    h1?: { buys?: number; sells?: number };
    h6?: { buys?: number; sells?: number };
    h24?: { buys?: number; sells?: number };
  };
  poolCount?: number;
  boosts?: { active?: number };
  info?: {
    imageUrl?: string;
    websites?: Array<{ url?: string }>;
    socials?: Array<{ type?: string; url?: string }>;
  };
}

export interface RugCheckReportLike {
  rugged?: boolean;
  score?: number;
  score_normalised?: number;
  totalHolders?: number;
  creatorBalance?: number;
  mintAuthority?: string | null;
  freezeAuthority?: string | null;
  token?: {
    decimals?: number;
    supply?: number | string;
    mintAuthority?: string | null;
    freezeAuthority?: string | null;
  };
  token_extensions?: Record<string, unknown> | Array<Record<string, unknown> | string> | null;
  transferFee?: { pct?: number; maxAmount?: number } | null;
  risks?: Array<{ name?: string; level?: string }>;
  topHolders?: Array<{
    address?: string;
    owner?: string;
    pct?: number;
    insider?: boolean;
    uiAmount?: number;
  }>;
  knownAccounts?: Record<string, { name?: string; type?: string }>;
  insiderNetworks?: Array<{
    totalPct?: number;
    pct?: number;
    tokenAmount?: number;
    currentHolding?: number;
    size?: number;
    activeAccounts?: number;
    type?: string;
  }>;
  graphInsidersDetected?: number;
  markets?: Array<{
    pubkey?: string;
    marketType?: string;
    mintA?: string;
    mintB?: string;
    liquidityA?: string;
    liquidityB?: string;
    mintLP?: string;
    lp?: {
      baseMint?: string;
      quoteMint?: string;
      baseUSD?: number;
      quoteUSD?: number;
      lpLockedPct?: number;
    };
  }>;
}

export interface JupiterTokenV2Like {
  id?: string;
  organicScore?: number;
  twitter?: string;
  telegram?: string;
  website?: string;
  discord?: string;
  audit?: {
    isSus?: boolean;
    devMints?: number;
    devMigrations?: number;
    devBalancePercentage?: number;
    topHoldersPercentage?: number;
    botHoldersPercentage?: number;
  };
  stats5m?: {
    numTraders?: number;
    numBuyers?: number;
    numSellers?: number;
    numOrganicBuyers?: number;
    numNetBuyers?: number;
    buyVolume?: number;
    sellVolume?: number;
    buyOrganicVolume?: number;
    holderChange?: number;
  };
  stats1h?: {
    buyVolume?: number;
    sellVolume?: number;
    holderChange?: number;
  };
  stats6h?: {
    buyVolume?: number;
    sellVolume?: number;
    holderChange?: number;
  };
}

export function extractTopPureHolderOwners(
  rug: RugCheckReportLike | null,
  pair?: DexPairLike,
  limit = 10
): string[] {
  if (!rug || typeof rug !== 'object') return [];
  const excluded = new Set<string>(KNOWN_PROTOCOL_AUTHORITIES);
  if (pair?.pairAddress) excluded.add(pair.pairAddress.toLowerCase());
  if (rug.knownAccounts && typeof rug.knownAccounts === 'object') {
    for (const [addr, meta] of Object.entries(rug.knownAccounts)) {
      const t = String(meta?.type ?? '').toLowerCase();
      if (['amm', 'locker', 'lp', 'dex', 'burn', 'program', 'pool', 'vault', 'clob'].includes(t)) {
        excluded.add(addr.toLowerCase());
      }
    }
  }
  for (const m of rug.markets ?? []) {
    for (const key of [m.pubkey, m.liquidityA, m.liquidityB, m.mintLP]) {
      if (key) excluded.add(key.toLowerCase());
    }
  }
  const owners: string[] = [];
  const seen = new Set<string>();
  const base58Re = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
  for (const h of rug.topHolders ?? []) {
    const owner = String(h.owner ?? h.address ?? '').trim();
    const addr = String(h.address ?? '').trim();
    if (!owner || excluded.has(owner.toLowerCase()) || (addr && excluded.has(addr.toLowerCase()))) {
      continue;
    }
    if (!base58Re.test(owner) || seen.has(owner)) continue;
    seen.add(owner);
    owners.push(owner);
    if (owners.length >= limit) break;
  }
  return owners;
}

function asNum(v: unknown, fallback = 0): number {
  const n = Number(v);
  return Number.isFinite(n) ? n : fallback;
}

/**
 * LAYER 1: HARD BINARY SECURITY VETO (Zero Bypasses).
 * Fixes all critical security loopholes found in the old monolith:
 *  - Strict mint-address hard-quote allowlist (no ticker spoofing, no liq >= $6k bypass)
 *  - Token-2022 dangerous extension check (null/false safe, active hooks/delegates blocked)
 *  - Pareto Conservation Law (blocks both concentrated cabals AND Nano-Swarm botnets)
 *  - Fail-closed when RugCheck data is missing
 */
export function evaluateSecurityLayer(
  pair: DexPairLike,
  rug: RugCheckReportLike | null,
  minHoldersRequired: number,
  isVeteranSwing = false,
  isMicroScalp = false,
  isFreshGrad = false,
  isMegaHype = false,
  jupToken: JupiterTokenV2Like | null = null,
  holderSolBalances: number[] | null = null,
  requireJupV2Strict = false
): SecurityAuditResult {
  const checks: GateCheck[] = [];
  const vetoReasons: string[] = [];

  const quoteMint = String(pair.quoteToken?.address ?? '').trim();
  const hardQuoteSymbol = VERIFIED_HARD_QUOTE_MINTS[quoteMint] ?? '';
  const hardQuoteVerified = Boolean(hardQuoteSymbol);

  checks.push({
    id: 'hard_quote_mint',
    layer: 'SECURITY',
    label: 'Verified Hard-Quote Mint',
    passed: hardQuoteVerified,
    severity: 'HARD_VETO',
    actual: hardQuoteVerified
      ? `${hardQuoteSymbol} (${quoteMint.slice(0, 6)}...)`
      : `Unverified (${pair.quoteToken?.symbol ?? 'UNKNOWN'})`,
    threshold: 'Strict SOL/USDC/USDT/WBTC/cbBTC/WETH/USD1/PUMP mint',
    detail: hardQuoteVerified
      ? 'Pool berpasangan dengan aset likuid terverifikasi (berdasarkan alamat mint, bukan nama ticker).'
      : 'Quote token tidak termasuk daftar mint resmi. Rawan kolam likuiditas palsu.',
  });
  if (!hardQuoteVerified) {
    vetoReasons.push(`Quote asset tidak terverifikasi (${pair.quoteToken?.symbol ?? 'UNKNOWN'})`);
  }

  if (!rug || typeof rug !== 'object') {
    checks.push({
      id: 'rugcheck_available',
      layer: 'SECURITY',
      label: 'On-Chain Security Report',
      passed: false,
      severity: 'HARD_VETO',
      actual: 'Unavailable / Timeout',
      threshold: 'Verified RugCheck JSON required (Fail-Closed)',
      detail: 'Audit kontrak on-chain gagal diambil. Sistem fail-closed menolak entry tanpa bukti keamanan.',
    });
    vetoReasons.push('Audit kontrak RugCheck gagal/timeout (Fail-Closed)');
    return {
      passed: false,
      source: 'UNAVAILABLE',
      vetoReasons,
      checks,
      metrics: {
        mintAuthorityRevoked: false,
        freezeAuthorityRevoked: false,
        hasDangerousToken2022Ext: false,
        transferFeePct: 0,
        creatorBalancePct: 0,
        totalHolders: 0,
        top10PurePct: 0,
        maxSinglePurePct: 0,
        rank5PurePct: 0,
        outsidePoolPct: 0,
        lpLockedPct: null,
        hardQuoteVerified,
        hardQuoteSymbol: hardQuoteSymbol || String(pair.quoteToken?.symbol ?? 'UNKNOWN'),
        hardQuoteReserveRatioPct: null,
        rugScore: null,
      },
    };
  }

  // 1. Rugged flag
  const isRugged = rug.rugged === true;
  if (isRugged) {
    vetoReasons.push('Token ditandai RUGGED oleh RugCheck');
  }

  // 2. Mint & Freeze Authority
  const mintAuthority = rug.token?.mintAuthority ?? rug.mintAuthority ?? null;
  const freezeAuthority = rug.token?.freezeAuthority ?? rug.freezeAuthority ?? null;
  const mintAuthorityRevoked = !mintAuthority;
  const freezeAuthorityRevoked = !freezeAuthority;

  checks.push({
    id: 'mint_freeze_auth',
    layer: 'SECURITY',
    label: 'Mint & Freeze Authority',
    passed: mintAuthorityRevoked && freezeAuthorityRevoked && !isRugged,
    severity: 'HARD_VETO',
    actual: isRugged
      ? 'RUGGED'
      : `Mint: ${mintAuthorityRevoked ? 'Revoked' : 'ACTIVE'} · Freeze: ${freezeAuthorityRevoked ? 'Revoked' : 'ACTIVE'}`,
    threshold: 'Both Revoked & Not Rugged',
    detail:
      mintAuthorityRevoked && freezeAuthorityRevoked && !isRugged
        ? 'Suplai terkunci permanen dan dompet pembeli tidak dapat dibekukan.'
        : 'Otoritas Mint atau Freeze masih aktif — dev dapat mencetak suplai atau membekukan saldo.',
  });
  if (!mintAuthorityRevoked) vetoReasons.push('Mint Authority masih aktif');
  if (!freezeAuthorityRevoked) vetoReasons.push('Freeze Authority masih aktif');

  // 3. Token-2022 Dangerous Extensions (handles null/false cleanly for PumpSwap Token-2022)
  let hasDangerousToken2022Ext = false;
  let extReason = 'Clean SPL / Token-2022';
  const tokExt = rug.token_extensions;
  if (tokExt && !Array.isArray(tokExt) && typeof tokExt === 'object') {
    if (tokExt.nonTransferable === true) {
      hasDangerousToken2022Ext = true;
      extReason = 'NonTransferable aktif';
    }
    const pd = tokExt.permanentDelegate as Record<string, unknown> | null | undefined;
    if (pd && (typeof pd !== 'object' || pd.delegate || pd.authority)) {
      hasDangerousToken2022Ext = true;
      extReason = 'PermanentDelegate aktif';
    }
    const th = tokExt.transferHook as Record<string, unknown> | null | undefined;
    if (th && (typeof th !== 'object' || th.programId || th.authority)) {
      hasDangerousToken2022Ext = true;
      extReason = 'TransferHook aktif';
    }
    const pc = tokExt.pausableConfig as Record<string, unknown> | null | undefined;
    if (pc && (typeof pc !== 'object' || pc.authority || pc.paused)) {
      hasDangerousToken2022Ext = true;
      extReason = 'PausableConfig aktif';
    }
  } else if (Array.isArray(tokExt)) {
    for (const item of tokExt) {
      const name = String(
        typeof item === 'string' ? item : item?.extension ?? item?.name ?? ''
      ).toLowerCase();
      if (['permanentdelegate', 'transferhook', 'nontransferable', 'pausableconfig'].includes(name)) {
        hasDangerousToken2022Ext = true;
        extReason = `Ekstensi ${name} terdeteksi`;
      }
    }
  }

  const transferFeePct = asNum(rug.transferFee?.pct, 0);
  const feeTooHigh = transferFeePct > 2.0;

  checks.push({
    id: 'token2022_ext',
    layer: 'SECURITY',
    label: 'Token-2022 Extensions & Tax',
    passed: !hasDangerousToken2022Ext && !feeTooHigh,
    severity: 'HARD_VETO',
    actual: `${extReason} · Fee ${transferFeePct.toFixed(2)}%`,
    threshold: 'No PermanentDelegate/TransferHook · Fee <= 2.0%',
    detail:
      !hasDangerousToken2022Ext && !feeTooHigh
        ? 'Tidak ada ekstensi penyedot saldo atau pajak transfer tinggi.'
        : `Ditolak: ${hasDangerousToken2022Ext ? extReason : `Pajak transfer ${transferFeePct.toFixed(2)}% > 2%`}.`,
  });
  if (hasDangerousToken2022Ext) vetoReasons.push(`Token-2022 berbahaya: ${extReason}`);
  if (feeTooHigh) vetoReasons.push(`Transfer fee terlalu tinggi (${transferFeePct.toFixed(2)}%)`);

  // 4. Creator Balance Check
  const supplyRaw = asNum(rug.token?.supply, 0);
  const creatorBalRaw = asNum(rug.creatorBalance, 0);
  const creatorBalancePct = supplyRaw > 0 ? (creatorBalRaw / supplyRaw) * 100 : 0;
  const maxCreatorPct = isVeteranSwing || isFreshGrad ? 1.0 : isMegaHype ? 1.5 : isMicroScalp ? 2.0 : 2.5;
  const creatorOk = creatorBalancePct <= maxCreatorPct;

  checks.push({
    id: 'dev_balance',
    layer: 'SECURITY',
    label: 'Creator / Dev Holding',
    passed: creatorOk,
    severity: 'HARD_VETO',
    actual: `${creatorBalancePct.toFixed(2)}%`,
    threshold: `<= ${maxCreatorPct.toFixed(2)}%`,
    detail: creatorOk
      ? 'Dompet pembuat kontrak memegang porsi kecil atau sudah nol.'
      : `Dev masih memegang ${creatorBalancePct.toFixed(2)}% suplai (> ${maxCreatorPct}%) — rawan dev dump.`,
  });
  if (!creatorOk) vetoReasons.push(`Dev masih memegang ${creatorBalancePct.toFixed(2)}% (> ${maxCreatorPct}%)`);

  // 5. Vault Separation, LP Lock & True Hard-Quote Backing Ratio
  const marketVaults = new Set<string>(KNOWN_PROTOCOL_AUTHORITIES);
  if (pair.pairAddress) marketVaults.add(pair.pairAddress.toLowerCase());

  if (rug.knownAccounts && typeof rug.knownAccounts === 'object') {
    for (const [addr, meta] of Object.entries(rug.knownAccounts)) {
      const t = String(meta?.type ?? '').toLowerCase();
      if (['amm', 'locker', 'clob', 'burn', 'vault'].includes(t)) {
        marketVaults.add(addr.toLowerCase());
      }
    }
  }

  let lpLockedPct: number | null = null;
  let hardQuoteReserveRatioPct: number | null = null;
  const markets = Array.isArray(rug.markets) ? rug.markets : [];

  const sortedMarkets = [...markets].sort((a, b) => {
    const aUsd = asNum(a.lp?.baseUSD) + asNum(a.lp?.quoteUSD);
    const bUsd = asNum(b.lp?.baseUSD) + asNum(b.lp?.quoteUSD);
    return bUsd - aUsd;
  });

  for (const m of sortedMarkets) {
    if (m.liquidityA) marketVaults.add(m.liquidityA.toLowerCase());
    if (m.liquidityB) marketVaults.add(m.liquidityB.toLowerCase());
    if (m.pubkey) marketVaults.add(m.pubkey.toLowerCase());
    if (m.mintLP) marketVaults.add(m.mintLP.toLowerCase());
  }

  const targetMarket =
    sortedMarkets.find(
      (m) => pair.pairAddress && String(m.pubkey ?? '').toLowerCase() === pair.pairAddress.toLowerCase()
    ) ?? sortedMarkets[0];

  let totalLockedUsd = 0;
  for (const m of sortedMarkets) {
    const mBase = asNum(m.lp?.baseUSD);
    const mQuote = asNum(m.lp?.quoteUSD);
    const mLock = asNum(m.lp?.lpLockedPct, 0);
    if (mLock >= 80 && mBase + mQuote > 0) {
      totalLockedUsd += (mBase + mQuote) * (Math.min(100, mLock) / 100);
    }
  }

  let isUnverifiableNftLp = false;
  if (targetMarket?.lp) {
    const baseUsd = asNum(targetMarket.lp.baseUSD);
    const quoteUsd = asNum(targetMarket.lp.quoteUSD);
    const totalPoolUsd = baseUsd + quoteUsd;
    const baseMint = String(targetMarket.lp.baseMint ?? targetMarket.mintA ?? '').trim();
    const quoteM = String(targetMarket.lp.quoteMint ?? targetMarket.mintB ?? '').trim();
    const lpMintAddr = String(
      (targetMarket.lp as Record<string, unknown>).lpMint ?? targetMarket.mintLP ?? ''
    ).trim();

    if (typeof targetMarket.lp.lpLockedPct === 'number') {
      lpLockedPct = targetMarket.lp.lpLockedPct;
    }

    if (lpMintAddr === '11111111111111111111111111111111' && (lpLockedPct ?? 0) < 80) {
      isUnverifiableNftLp = true;
    }

    if (totalPoolUsd > 0) {
      let hardSideUsd = 0;
      if (VERIFIED_HARD_QUOTE_MINTS[baseMint]) hardSideUsd = baseUsd;
      else if (VERIFIED_HARD_QUOTE_MINTS[quoteM]) hardSideUsd = quoteUsd;
      hardQuoteReserveRatioPct = (hardSideUsd / totalPoolUsd) * 100;
    }
  }

  const minLockPctReq = isFreshGrad ? 90 : 80;
  const minLockedUsdReq = isMegaHype ? 120_000 : isVeteranSwing ? 80_000 : isFreshGrad ? 12_000 : 18_000;
  const lpLockOk =
    lpLockedPct === null
      ? !isFreshGrad
      : lpLockedPct >= minLockPctReq || totalLockedUsd >= minLockedUsdReq;
  const hardReserveOk = hardQuoteReserveRatioPct === null ? hardQuoteVerified : hardQuoteReserveRatioPct >= 22;

  checks.push({
    id: 'lp_security',
    layer: 'SECURITY',
    label: 'LP Lock & Hard-Quote Backing',
    passed: lpLockOk && hardReserveOk,
    severity: 'HARD_VETO',
    actual: `Locked: ${
      lpLockedPct !== null
        ? isUnverifiableNftLp
          ? '0% (NFT/DLMM)'
          : `${lpLockedPct.toFixed(1)}%`
        : 'N/A'
    } · Hard Side: ${
      hardQuoteReserveRatioPct !== null ? `${hardQuoteReserveRatioPct.toFixed(1)}%` : 'N/A'
    }`,
    threshold: `LP Lock >= ${minLockPctReq}% (or >= $${Math.round(minLockedUsdReq).toLocaleString()} locked pool) · Hard-Quote Reserve >= 22%`,
    detail:
      lpLockOk && hardReserveOk
        ? 'Cadangan aset keras di kolam seimbang dan likuiditas utama terkunci.'
        : isUnverifiableNftLp
        ? 'Pool berbasis posisi NFT (Meteora DLMM/DAMM v2) tanpa kunci LP terverifikasi — rawan penarikan likuiditas sepihak.'
        : 'Kolam LP tidak terkunci memadai atau dominan single-sided token tanpa cadangan SOL/USDC cukup.',
  });
  if (!lpLockOk) {
    vetoReasons.push(
      isUnverifiableNftLp
        ? 'Pool Meteora NFT/DLMM tanpa kunci LP terverifikasi (rawan LP pull)'
        : `LP Lock rendah (${lpLockedPct !== null ? lpLockedPct.toFixed(1) : 'N/A'}% < ${minLockPctReq}%)`
    );
  }
  if (!hardReserveOk) {
    vetoReasons.push(`Cadangan Hard-Quote tipis (${hardQuoteReserveRatioPct?.toFixed(1)}% < 22%)`);
  }

  // 6. Pure Holder Distribution & Pareto Conservation Law (Anti-Cabal & Anti-Nano-Swarm)
  const rawHolders = Array.isArray(rug.topHolders) ? rug.topHolders : [];
  let poolHoldingsPct = 0;
  const pureHolders: number[] = [];
  let insiderHoldersCount = 0;

  for (const h of rawHolders) {
    const pct = asNum(h.pct, 0);
    const addr = String(h.address ?? '').toLowerCase();
    const owner = String(h.owner ?? '').toLowerCase();
    if (marketVaults.has(addr) || marketVaults.has(owner)) {
      poolHoldingsPct += pct;
      continue;
    }
    if (h.insider) insiderHoldersCount += 1;
    pureHolders.push(pct);
  }

  pureHolders.sort((a, b) => b - a);
  const top10PurePct = pureHolders.slice(0, 10).reduce((s, v) => s + v, 0);
  const maxSinglePurePct = pureHolders[0] ?? 0;
  const rank5PurePct = pureHolders[4] ?? 0;
  const outsidePoolPct = Math.max(0, 100 - poolHoldingsPct);
  const totalHolders = asNum(rug.totalHolders, 0);

  const rugScoreVal = typeof rug.score_normalised === 'number' ? rug.score_normalised : rug.score ?? null;
  const warnOrDangerRisks = Array.isArray(rug.risks)
    ? rug.risks.filter((r) => ['danger', 'error', 'critical', 'warn'].includes(String(r?.level ?? '').toLowerCase())).length
    : 0;
  const createdAtMs = asNum(pair.pairCreatedAt, 0);
  const ageMin = createdAtMs > 0 ? Math.max(1, (Date.now() - createdAtMs) / 60_000) : 60;
  const holdersPerMin = totalHolders > 0 ? Number((totalHolders / ageMin).toFixed(2)) : 0;

  const cleanViralPareto =
    rugScoreVal !== null &&
    rugScoreVal <= 5 &&
    warnOrDangerRisks === 0 &&
    insiderHoldersCount === 0 &&
    creatorBalancePct <= 0.05 &&
    top10PurePct <= 28.0 &&
    totalHolders >= 1000;

  const spotMcVal = asNum(pair.marketCap) || asNum(pair.fdv);
  const isUnder100k = spotMcVal > 0 && spotMcVal < 100_000;
  const maxSingleAllowed = isMegaHype
    ? 5.5
    : isVeteranSwing
    ? 3.5
    : cleanViralPareto
    ? 11.0
    : totalHolders >= 2000 && insiderHoldersCount === 0 && (rugScoreVal === null || rugScoreVal <= 15)
    ? 8.0
    : isUnder100k
    ? 4.5
    : 6.5;
  const top10Ceiling = isMegaHype
    ? 24.0
    : isVeteranSwing
    ? 18.0
    : isUnder100k && !cleanViralPareto
    ? totalHolders >= 800 &&
      insiderHoldersCount === 0 &&
      warnOrDangerRisks === 0 &&
      creatorBalancePct <= 0.5 &&
      (rugScoreVal === null || rugScoreVal <= 15)
      ? 26.5
      : 24.0
    : outsidePoolPct >= 80 && totalHolders >= 1000 && insiderHoldersCount === 0 && maxSinglePurePct <= maxSingleAllowed
    ? Math.min(30.0, outsidePoolPct * 0.32)
    : 28.0;

  const mcPerHolderUsd = totalHolders > 0 && spotMcVal > 0 ? Number((spotMcVal / totalHolders).toFixed(1)) : 0;
  const isDailyToken = ageMin >= 20 * 60;
  const megaHypeMinHolders =
    spotMcVal >= 20_000_000 ? 10_000 : spotMcVal >= 5_000_000 ? 6_000 : 3_500;
  const megaHypeMaxMcPerHolder =
    spotMcVal >= 20_000_000 ? 3_000 : spotMcVal >= 5_000_000 ? 2_500 : 1_500;
  const maxMcPerHolder = isMegaHype
    ? megaHypeMaxMcPerHolder
    : isVeteranSwing
    ? 650
    : isFreshGrad
    ? 180
    : isMicroScalp
    ? 200
    : isDailyToken
    ? 280
    : spotMcVal >= 110_000
    ? 240
    : 260;
  const effectiveMinHolders = isMegaHype
    ? Math.max(megaHypeMinHolders, minHoldersRequired)
    : isVeteranSwing
    ? Math.max(2_500, minHoldersRequired)
    : isFreshGrad
    ? Math.max(180, minHoldersRequired)
    : isMicroScalp
    ? Math.max(180, minHoldersRequired)
    : minHoldersRequired;
  const holderDensityOk = totalHolders === 0 || mcPerHolderUsd <= maxMcPerHolder;

  const toxicRisks = Array.isArray(rug.risks)
    ? rug.risks
        .filter((r) => {
          const lvl = String(r?.level ?? '').toLowerCase();
          const name = String(r?.name ?? '').toLowerCase();
          return (
            ['danger', 'error', 'critical', 'warn'].includes(lvl) &&
            (name.includes('high holder correlation') ||
              name.includes('high market cap per holder') ||
              name.includes('copycat') ||
              name.includes('single holder ownership') ||
              name.includes('low liquidity'))
          );
        })
        .map((r) => String(r?.name ?? 'risk'))
    : [];
  const dangerRisksCount = Array.isArray(rug.risks)
    ? rug.risks.filter((r) => ['danger', 'error', 'critical'].includes(String(r?.level ?? '').toLowerCase())).length
    : 0;
  const maxRcScore = isVeteranSwing || isFreshGrad ? 5 : isMegaHype ? 10 : isMicroScalp ? 15 : 35;
  const badRcScore = rugScoreVal !== null && rugScoreVal > maxRcScore;
  const strictRisksFail = (isVeteranSwing || isFreshGrad) && warnOrDangerRisks > 0;
  const microDangerFail = (isMicroScalp || isMegaHype) && dangerRisksCount > 0;
  const rugIntegrityOk = toxicRisks.length === 0 && !badRcScore && !strictRisksFail && !microDangerFail;

  checks.push({
    id: 'rugcheck_integrity',
    layer: 'SECURITY',
    label: 'Integritas Risiko RugCheck (Anti-Bundler)',
    passed: rugIntegrityOk,
    severity: 'HARD_VETO',
    actual: rugIntegrityOk
      ? `Score ${rugScoreVal ?? 'N/A'} · Bersih`
      : `Score ${rugScoreVal ?? 'N/A'} · ${toxicRisks.join(', ') || (strictRisksFail ? `${warnOrDangerRisks} risk` : microDangerFail ? `${dangerRisksCount} danger` : `Skor > ${maxRcScore}`)}`,
    threshold: isMegaHype
      ? 'Jalur 5 Mega-Hype: RC Score <= 10 & 0 danger risks'
      : isVeteranSwing
      ? 'Veteran Swing: RC Score <= 5 & 0 warning/danger risks'
      : isFreshGrad
      ? 'Jalur 4 Fresh-Grad: RC Score <= 5 & 0 warning/danger risks'
      : isMicroScalp
      ? 'Micro-Scalp: RC Score <= 15 & 0 danger risks'
      : 'RC Score <= 35 & bebas High Holder Correlation / Copycat / Hollow MC',
    detail: rugIntegrityOk
      ? 'Skor RugCheck sehat tanpa sinyal korelasi dompet bundler/cabal.'
      : `Ditolak: Risiko on-chain tinggi (${toxicRisks.join(', ') || `RC score ${rugScoreVal} > ${maxRcScore} / ${warnOrDangerRisks} risk`}).`,
  });
  if (!rugIntegrityOk) {
    vetoReasons.push(`Risiko RugCheck tinggi (${toxicRisks[0] ?? `score ${rugScoreVal} > ${maxRcScore}`})`);
  }

  const isNanoSwarm =
    !isVeteranSwing &&
    !isMegaHype &&
    ((outsidePoolPct >= 65 &&
      (top10PurePct < 5.2 || maxSinglePurePct < 0.65 || (outsidePoolPct >= 70 && rank5PurePct < 0.45))) ||
      (totalHolders >= 500 && pureHolders.length >= 5 && top10PurePct < 3.5));
  const isCabalConcentrated =
    top10PurePct > top10Ceiling || maxSinglePurePct > maxSingleAllowed || insiderHoldersCount >= 3;
  const holdersEnough =
    (totalHolders === 0 && !isMicroScalp && !isFreshGrad && !isVeteranSwing && !isMegaHype) ||
    (totalHolders >= effectiveMinHolders && holderDensityOk);

  // Detect identical twin-wallet split clusters (>= 4 wallets within 0.015% of each other)
  let maxTwinCluster = 1;
  for (let i = 0; i < Math.min(pureHolders.length, 15); i++) {
    let cluster = 1;
    for (let j = i + 1; j < Math.min(pureHolders.length, 15); j++) {
      if (Math.abs(pureHolders[i] - pureHolders[j]) <= 0.015 && pureHolders[i] >= 0.35) {
        cluster += 1;
      }
    }
    if (cluster > maxTwinCluster) maxTwinCluster = cluster;
  }
  const hasTwinCabal = maxTwinCluster >= 4 && totalHolders < 600;

  const paretoOk = !isNanoSwarm && !isCabalConcentrated && !hasTwinCabal && holdersEnough;

  checks.push({
    id: 'pareto_holders',
    layer: 'SECURITY',
    label: 'Smart Viral Pareto & Densitas MC/Holder (Anti-Hollow-Shell)',
    passed: paretoOk,
    severity: 'HARD_VETO',
    actual: `Top10: ${top10PurePct.toFixed(1)}% · Max: ${maxSinglePurePct.toFixed(2)}% · ${totalHolders.toLocaleString()}H ($${Math.round(mcPerHolderUsd)}/H)`,
    threshold: `Top10 3.5%–${top10Ceiling.toFixed(1)}% · >= ${effectiveMinHolders}H · <= $${maxMcPerHolder}/H`,
    detail: isNanoSwarm
      ? 'Pola Nano-Swarm terdeteksi: suplai dipecah ke ratusan/ribuan dompet bot mikro terkoordinasi.'
      : isCabalConcentrated
      ? `Konsentrasi whale/insider terlalu tinggi (Top10 ${top10PurePct.toFixed(1)}%, Max ${maxSinglePurePct.toFixed(2)}%).`
      : hasTwinCabal
      ? `Kluster ${maxTwinCluster} dompet kembar identik terdeteksi (indikasi split-wallet bundler).`
      : !holderDensityOk
      ? `Hollow Shell / Gelembung Cabal: MC/Holder terlalu mahal ($${Math.round(mcPerHolderUsd)}/H > $${maxMcPerHolder}/H) — rawan terjun bebas.`
      : !holdersEnough
      ? `Jumlah holder terlalu sedikit (${totalHolders} < ${effectiveMinHolders}).`
      : cleanViralPareto && maxSinglePurePct > 6.5
      ? `Lolos Smart Viral Pareto (Score ${rugScoreVal}, 0 risk, 0% dev, ${totalHolders.toLocaleString()}H).`
      : 'Kurva distribusi holder & densitas MC/holder sehat mengikuti hukum Pareto organik.',
  });

  if (isNanoSwarm) vetoReasons.push('Pola Nano-Swarm / Decoy Botnet terdeteksi (Hukum Pareto gagal)');
  if (isCabalConcentrated) {
    vetoReasons.push(`Konsentrasi Top-10/Whale tinggi (Top10 ${top10PurePct.toFixed(1)}%, Max ${maxSinglePurePct.toFixed(2)}%)`);
  }
  if (hasTwinCabal) vetoReasons.push(`Kluster ${maxTwinCluster} dompet kembar bundler terdeteksi`);
  if (!holderDensityOk) vetoReasons.push(`Hollow Shell: MC/Holder $${Math.round(mcPerHolderUsd)}/H > $${maxMcPerHolder}/H`);
  if (totalHolders > 0 && totalHolders < effectiveMinHolders) {
    vetoReasons.push(`Holders terlalu minim (${totalHolders} < ${effectiveMinHolders})`);
  }

  // =========================================================================
  // v8.0 UNIVERSAL REAL MONEY GUARD + DIAMOND-HANDS HOLDER RETENTION
  // =========================================================================
  let bundleInsiderPct = 0;
  let devMintsVal: number | null = null;
  let devMigrationsVal: number | null = null;
  let organicScoreVal: number | null = null;
  let numOrganicBuyers5mVal: number | null = null;
  let numNetBuyers5mVal: number | null = null;
  let numTraders5mVal: number | null = null;
  let freshWalletClusterPctVal: number | null = null;
  let healthyWalletsCountVal: number | null = null;
  let netDollarInflow5mVal: number | null = null;
  let buyVolShare5mVal: number | null = null;
  let holderChange1hVal: number | null = null;
  let holderChange5mVal: number | null = null;
  let sellToBuyTicketRatio5mVal: number | null = null;

  const hasDexSocials = Array.isArray(pair.info?.socials) && pair.info.socials.length > 0;
  const hasDexWeb = Array.isArray(pair.info?.websites) && pair.info.websites.length > 0;
  const jupHasSocials = Boolean(
    jupToken &&
      (String(jupToken.twitter ?? '').trim() ||
        String(jupToken.telegram ?? '').trim() ||
        String(jupToken.website ?? '').trim() ||
        String(jupToken.discord ?? '').trim())
  );
  const socialDnaVerified = hasDexSocials || hasDexWeb || jupHasSocials;
  let freshGrad6FactorPassed = false;
  const isUnder250kZone = spotMcVal > 0 && spotMcVal < 250_000 && !isVeteranSwing && !isMegaHype;
  const applyUniversalSyndicateShield = isFreshGrad || isUnder250kZone;
  let syndicateShieldVerified = false;

  if (requireJupV2Strict && !jupToken) {
    checks.push({
      id: 'real_money_orderflow',
      layer: 'SECURITY',
      label: '[v8.0] Fail-Closed Data Uang Riil & Retensi Holder (Jupiter v2)',
      passed: false,
      severity: 'HARD_VETO',
      actual: 'JUPITER_V2_UNAVAILABLE',
      threshold: 'Data aliran dolar & retensi holder Jupiter v2 WAJIB tersedia (< $250K)',
      detail:
        'DITOLAK (Fail-Closed v8.0): Data Jupiter Token v2 tidak tersedia/timeout — dilarang beli buta tanpa bukti arus dolar & retensi holder.',
    });
    vetoReasons.push('[v8.0 Fail-Closed] Data Jupiter v2 tidak tersedia untuk verifikasi arus dolar & retensi holder');
  }

  if (jupToken) {
    if (typeof jupToken.organicScore === 'number') {
      organicScoreVal = Number(jupToken.organicScore.toFixed(1));
    }
    const s5All = jupToken.stats5m;
    const s1hAll = jupToken.stats1h;
    const s6hAll = jupToken.stats6h;
    if (typeof s5All?.numTraders === 'number') numTraders5mVal = Math.round(s5All.numTraders);
    if (typeof s5All?.numOrganicBuyers === 'number') {
      numOrganicBuyers5mVal = Math.round(s5All.numOrganicBuyers);
    }
    if (typeof s5All?.numNetBuyers === 'number') numNetBuyers5mVal = Math.round(s5All.numNetBuyers);
    const numBuyers5mJup = typeof s5All?.numBuyers === 'number' ? Math.round(s5All.numBuyers) : null;
    const numSellers5mJup = typeof s5All?.numSellers === 'number' ? Math.round(s5All.numSellers) : null;

    const buyVol5mAll = asNum(s5All?.buyVolume, 0);
    const sellVol5mAll = asNum(s5All?.sellVolume, 0);
    const totVol5mAll = buyVol5mAll + sellVol5mAll;
    if (totVol5mAll > 0) {
      netDollarInflow5mVal = Number((buyVol5mAll - sellVol5mAll).toFixed(1));
      buyVolShare5mVal = Number(((buyVol5mAll / totVol5mAll) * 100).toFixed(1));
    }

    const buyVol1hAll = asNum(s1hAll?.buyVolume, 0);
    const sellVol1hAll = asNum(s1hAll?.sellVolume, 0);
    const totVol1hAll = buyVol1hAll + sellVol1hAll;
    const buyVolShare1hVal =
      totVol1hAll > 0 ? Number(((buyVol1hAll / totVol1hAll) * 100).toFixed(1)) : null;

    const buyVol6hAll = asNum(s6hAll?.buyVolume, 0);
    const sellVol6hAll = asNum(s6hAll?.sellVolume, 0);
    const totVol6hAll = buyVol6hAll + sellVol6hAll;
    const buyVolShare6hVal =
      totVol6hAll > 0 ? Number(((buyVol6hAll / totVol6hAll) * 100).toFixed(1)) : null;

    const buyOrgVol5mAll =
      typeof s5All?.buyOrganicVolume === 'number' ? s5All.buyOrganicVolume : null;
    const holderChg5mAll = typeof s5All?.holderChange === 'number' ? s5All.holderChange : null;
    const holderChg1hAll = typeof s1hAll?.holderChange === 'number' ? s1hAll.holderChange : null;
    if (holderChg5mAll !== null) {
      holderChange5mVal = Number(holderChg5mAll.toFixed(2));
    }
    if (holderChg1hAll !== null) {
      holderChange1hVal = Number(holderChg1hAll.toFixed(2));
    }

    if (s5All || s1hAll || organicScoreVal !== null) {
      const minOrgReq = isVeteranSwing || isMegaHype ? 35 : 40;
      const minBuyVol5mReq = isUnder250kZone ? 55.0 : 52.0;
      const minBuyVol1hReq = isUnder250kZone ? 51.5 : 49.5;
      const minNetInflow5mReq = isUnder250kZone ? (spotMcVal < 45_000 ? 800 : 1_000) : 0;

      const rmDollar5mOk = !(
        totVol5mAll >= 1_500 &&
        buyVolShare5mVal !== null &&
        buyVolShare5mVal < minBuyVol5mReq
      );
      const rmNetInflowOk = !(
        isUnder250kZone &&
        totVol5mAll >= 1_500 &&
        netDollarInflow5mVal !== null &&
        netDollarInflow5mVal < minNetInflow5mReq
      );
      const rmDollar1hOk = !(
        totVol1hAll >= 5_000 &&
        buyVolShare1hVal !== null &&
        buyVolShare1hVal < minBuyVol1hReq
      );
      const rmOrgScoreOk = organicScoreVal === null || organicScoreVal >= minOrgReq;
      const minOrgVolRatioReq = organicScoreVal !== null && organicScoreVal >= 65 ? 0.015 : 0.1;
      const rmOrgVolOk = !(
        buyVol5mAll >= 3_000 &&
        buyOrgVol5mAll !== null &&
        buyOrgVol5mAll / buyVol5mAll < minOrgVolRatioReq
      );
      const rmNetBuyersOk = numNetBuyers5mVal === null || numNetBuyers5mVal > 0;
      const rmHoldersOk = !(
        holderChg5mAll !== null &&
        holderChg1hAll !== null &&
        holderChg5mAll < -2.0 &&
        holderChg1hAll < -4.0
      );
      const realMoneyOk =
        rmDollar5mOk &&
        rmNetInflowOk &&
        rmDollar1hOk &&
        rmOrgScoreOk &&
        rmOrgVolOk &&
        rmNetBuyersOk &&
        rmHoldersOk;

      const rmReasons: string[] = [];
      if (!rmDollar5mOk) {
        rmReasons.push(
          `Dominasi Beli Dolar 5m lemah (BuyVol ${buyVolShare5mVal?.toFixed(1)}% < ${minBuyVol5mReq}%, Net $${Math.round(netDollarInflow5mVal ?? 0).toLocaleString()})`
        );
      }
      if (!rmNetInflowOk) {
        rmReasons.push(
          `Net Inflow 5m terlalu tipis ($${Math.round(netDollarInflow5mVal ?? 0).toLocaleString()} < +$${minNetInflow5mReq.toLocaleString()})`
        );
      }
      if (!rmDollar1hOk) {
        rmReasons.push(`Distribusi Dolar 1h (BuyVol1h ${buyVolShare1hVal?.toFixed(1)}% < ${minBuyVol1hReq}%)`);
      }
      if (!rmOrgScoreOk) {
        rmReasons.push(`OrganicScore rendah (${organicScoreVal?.toFixed(1)} < ${minOrgReq})`);
      }
      if (!rmOrgVolOk) {
        const orgPct5m = buyOrgVol5mAll !== null && buyVol5mAll > 0 ? (buyOrgVol5mAll / buyVol5mAll) * 100 : 0;
        rmReasons.push(`Wash-Bot 5m (Volume Organik ${orgPct5m.toFixed(1)}% < ${(minOrgVolRatioReq * 100).toFixed(1)}%)`);
      }
      if (!rmNetBuyersOk) {
        rmReasons.push(`Net Buyers 5m negatif/nol (${numNetBuyers5mVal})`);
      }
      if (!rmHoldersOk) {
        rmReasons.push(`Holder kabur massal (5m ${holderChg5mAll?.toFixed(1)}%, 1h ${holderChg1hAll?.toFixed(1)}%)`);
      }

      const actualParts: string[] = [];
      if (buyVolShare5mVal !== null && netDollarInflow5mVal !== null) {
        actualParts.push(
          `BuyVol5m ${buyVolShare5mVal.toFixed(0)}% (${netDollarInflow5mVal >= 0 ? '+' : '-'}$${Math.abs(Math.round(netDollarInflow5mVal)).toLocaleString()})`
        );
      }
      if (organicScoreVal !== null) actualParts.push(`Org ${organicScoreVal.toFixed(0)}`);
      if (numNetBuyers5mVal !== null) {
        actualParts.push(`NetBuy ${numNetBuyers5mVal >= 0 ? '+' : ''}${numNetBuyers5mVal}`);
      }
      if (holderChange5mVal !== null) {
        actualParts.push(`HΔ5m ${holderChange5mVal >= 0 ? '+' : ''}${holderChange5mVal.toFixed(1)}%`);
      }
      if (holderChange1hVal !== null) {
        actualParts.push(`HΔ1h ${holderChange1hVal >= 0 ? '+' : ''}${holderChange1hVal.toFixed(1)}%`);
      }

      checks.push({
        id: 'real_money_orderflow',
        layer: 'SECURITY',
        label: '[v8.0] 4-Bukti Uang Riil & Organik (Jupiter Token v2)',
        passed: realMoneyOk,
        severity: 'HARD_VETO',
        actual: actualParts.length > 0 ? actualParts.join(' · ') : 'Terverifikasi',
        threshold: `BuyVol5m >= ${minBuyVol5mReq}% (Net >= +$${minNetInflow5mReq}), BuyVol1h >= ${minBuyVol1hReq}%, OrgScore >= ${minOrgReq}, NetBuy > 0`,
        detail: realMoneyOk
          ? 'Arus dolar riil positif (pembeli organik dominan & bebas wash-bot/whale dump).'
          : `DITOLAK (Real Money Guard): ${rmReasons.join('; ')}.`,
      });
      if (!realMoneyOk) {
        vetoReasons.push(`[Real Money Guard] ${rmReasons[0]}`);
      }

      // 10b. v8.0 DIAMOND-HANDS HOLDER RETENTION GUARD (Berlaku SEMUA jalur — khususnya MC >= $45K!)
      const buysM5Count = Math.max(0, Math.round(asNum(pair.txns?.m5?.buys)));
      const sellsM5Count = Math.max(0, Math.round(asNum(pair.txns?.m5?.sells)));
      if (buyVol5mAll >= 1_500 && sellVol5mAll >= 1_000 && buysM5Count >= 10 && sellsM5Count >= 6) {
        const avgBuyClip = buyVol5mAll / buysM5Count;
        const avgSellClip = sellVol5mAll / sellsM5Count;
        if (avgBuyClip > 0) {
          sellToBuyTicketRatio5mVal = Number((avgSellClip / avgBuyClip).toFixed(2));
        }
      }

      const holderExodus5m = holderChg5mAll !== null && holderChg5mAll < -0.3;
      const max1hLossAllowed = isVeteranSwing || isMegaHype ? -2.5 : -1.5;
      const holderExodus1h = holderChg1hAll !== null && holderChg1hAll < max1hLossAllowed;
      const whaleClipDumping =
        sellToBuyTicketRatio5mVal !== null &&
        sellToBuyTicketRatio5mVal >= 1.4 &&
        (buyVolShare5mVal === null || buyVolShare5mVal < 60.0);
      const minNetHoldCount = spotMcVal >= 45_000 ? 4 : 3;
      const quickFlipChurn =
        numTraders5mVal !== null &&
        numTraders5mVal >= 25 &&
        numNetBuyers5mVal !== null &&
        (numNetBuyers5mVal < minNetHoldCount || numNetBuyers5mVal / Math.max(1, numTraders5mVal) < 0.08);
      const sellerPressureChurn =
        numBuyers5mJup !== null &&
        numSellers5mJup !== null &&
        numBuyers5mJup >= 15 &&
        numSellers5mJup >= numBuyers5mJup * 0.92;
      const h6DollarBleed =
        spotMcVal >= 45_000 &&
        ageMin >= 180 &&
        totVol6hAll >= 15_000 &&
        buyVolShare6hVal !== null &&
        buyVolShare6hVal < 49.0;

      const retentionOk =
        !holderExodus5m &&
        !holderExodus1h &&
        !whaleClipDumping &&
        !quickFlipChurn &&
        !sellerPressureChurn &&
        !h6DollarBleed;
      const retReasons: string[] = [];
      if (holderExodus5m) {
        retReasons.push(`eksodus holder 5m (${holderChg5mAll?.toFixed(2)}% < -0.3% — holder kabur sekarang)`);
      }
      if (holderExodus1h) {
        retReasons.push(`eksodus holder 1h (${holderChg1hAll?.toFixed(2)}% < ${max1hLossAllowed}% — distribusi jangka pendek)`);
      }
      if (whaleClipDumping) {
        retReasons.push(`whale/holder awal buang klip besar ke ritel (Sell/BuyClip ${sellToBuyTicketRatio5mVal?.toFixed(2)}x >= 1.40x)`);
      }
      if (quickFlipChurn) {
        const netPct = ((numNetBuyers5mVal ?? 0) / Math.max(1, numTraders5mVal ?? 1)) * 100;
        retReasons.push(`quick-flipper tinggi (hanya ${numNetBuyers5mVal}/${numTraders5mVal} = ${netPct.toFixed(0)}% trader yg menahan)`);
      }
      if (sellerPressureChurn) {
        retReasons.push(`penjual unik hampir menyamai pembeli (${numSellers5mJup}S vs ${numBuyers5mJup}B)`);
      }
      if (h6DollarBleed) {
        retReasons.push(`distribusi dolar 6h berkelanjutan (BuyVol6h ${buyVolShare6hVal?.toFixed(1)}% < 49%)`);
      }

      const retActualParts: string[] = [];
      if (holderChange5mVal !== null) retActualParts.push(`HΔ5m ${holderChange5mVal >= 0 ? '+' : ''}${holderChange5mVal.toFixed(1)}%`);
      if (holderChange1hVal !== null) retActualParts.push(`HΔ1h ${holderChange1hVal >= 0 ? '+' : ''}${holderChange1hVal.toFixed(1)}%`);
      if (sellToBuyTicketRatio5mVal !== null) retActualParts.push(`Sell/BuyClip ${sellToBuyTicketRatio5mVal.toFixed(2)}x`);
      if (numNetBuyers5mVal !== null && numTraders5mVal !== null && numTraders5mVal > 0) {
        retActualParts.push(`HoldRate ${Math.round((numNetBuyers5mVal / numTraders5mVal) * 100)}%`);
      }

      checks.push({
        id: 'holder_retention_diamond_hands',
        layer: 'SECURITY',
        label: '[v8.0] Retensi Holder Diamond-Hands (Anti Cepat Buang Barang / Quick-Flip)',
        passed: retentionOk,
        severity: 'HARD_VETO',
        actual: retActualParts.length > 0 ? retActualParts.join(' · ') : 'Retensi Stabil',
        threshold: `HΔ5m >= -0.3%, HΔ1h >= ${max1hLossAllowed}%, Sell/BuyClip < 1.40x, HoldRate >= 8%`,
        detail: retentionOk
          ? 'Holder konsisten menahan posisi (bebas eksodus 5m/1h, bebas klip jual whale, & rasio quick-flip rendah).'
          : `DITOLAK (Holder Cepat Buang Barang): ${retReasons.join('; ')}.`,
      });
      if (!retentionOk) {
        vetoReasons.push(`[Diamond-Hands Retention] ${retReasons[0]}`);
      }
    }
  }

  // =========================================================================
  // v8.1 UNIVERSAL ANTI-SYNDICATE SHIELD (Aktif untuk SEMUA koin < $250K!)
  // =========================================================================
  if (applyUniversalSyndicateShield) {
    // --- FAKTOR 1: Anti-Jito-Bundle & Insider Cluster ---
    // v8.1: Pisahkan giant diffuse CEX/router transfer hub (size >= 30 & < 0.35%/wallet, atau dust < 0.25%/wallet)
    // dari jaringan trade/bundle atau transfer cluster terkonsentrasi yang nyata.
    let tradeBundlePctSum = 0;
    let concTransferPctSum = 0;
    let concNetworksCount = 0;
    const insiderNetworks = Array.isArray(rug.insiderNetworks) ? rug.insiderNetworks : [];
    for (const net of insiderNetworks) {
      let netPct = 0;
      if (typeof net?.totalPct === 'number') netPct = net.totalPct;
      else if (typeof net?.pct === 'number') netPct = net.pct;
      else if (supplyRaw > 0) {
        const rawAmt =
          typeof net?.currentHolding === 'number' && net.currentHolding > 0
            ? net.currentHolding
            : typeof net?.tokenAmount === 'number'
            ? net.tokenAmount
            : 0;
        if (rawAmt > 0) netPct = (rawAmt / supplyRaw) * 100;
      }
      if (netPct <= 0) continue;
      const netType = String(net?.type ?? '').trim().toLowerCase();
      const netSize = Math.max(1, Number(net?.size ?? net?.activeAccounts ?? 1));
      const perWalletPct = netPct / netSize;
      if (netType === 'transfer') {
        if ((netSize >= 30 && perWalletPct < 0.35) || perWalletPct < 0.25) continue;
        concTransferPctSum += netPct;
        concNetworksCount += 1;
      } else {
        tradeBundlePctSum += netPct;
        concNetworksCount += 1;
      }
    }
    const insiderFlagPct = rawHolders
      .filter((h) => {
        const addr = String(h.address ?? '').toLowerCase();
        const owner = String(h.owner ?? '').toLowerCase();
        return h.insider && !marketVaults.has(addr) && !marketVaults.has(owner);
      })
      .reduce((sum, h) => sum + asNum(h.pct, 0), 0);
    const rawRugScore = typeof rug.score === 'number' ? rug.score : (rugScoreVal ?? 9999);
    const rawRisksLen = Array.isArray(rug.risks) ? rug.risks.length : 0;
    const rcIsCleanSurface =
      rawRugScore <= 100 &&
      rawRisksLen === 0 &&
      insiderFlagPct === 0 &&
      tradeBundlePctSum === 0 &&
      maxSinglePurePct <= 5.0 &&
      top10PurePct <= 26.5;
    const maxConcTransferAllowed = rcIsCleanSurface ? 25.0 : 12.0;
    const strictBundlePct = Number(Math.max(insiderFlagPct, tradeBundlePctSum).toFixed(2));
    bundleInsiderPct = Number(Math.max(strictBundlePct, concTransferPctSum).toFixed(2));
    const graphInsiders = asNum(rug.graphInsidersDetected, 0);

    let maxTwinBundleCount = 1;
    let maxTwinBundleTotal = 0;
    const samplePure = pureHolders.slice(0, 15);
    for (let i = 0; i < samplePure.length; i++) {
      if (samplePure[i] < 0.45) continue;
      let cnt = 1;
      let tot = samplePure[i];
      for (let j = i + 1; j < samplePure.length; j++) {
        if (Math.abs(samplePure[j] - samplePure[i]) <= 0.02) {
          cnt += 1;
          tot += samplePure[j];
        }
      }
      if (cnt > maxTwinBundleCount) {
        maxTwinBundleCount = cnt;
        maxTwinBundleTotal = tot;
      }
    }
    const twinBundleDetected = maxTwinBundleCount >= 3 && maxTwinBundleTotal >= 4.0;
    const botHoldersPct =
      typeof jupToken?.audit?.botHoldersPercentage === 'number'
        ? jupToken.audit.botHoldersPercentage
        : null;
    const botHoldersBad = botHoldersPct !== null && botHoldersPct > 20;
    const transferClusterBad = concTransferPctSum > maxConcTransferAllowed;
    const graphClusterBad =
      graphInsiders > 0 &&
      (strictBundlePct > 8 || (!rcIsCleanSurface && concNetworksCount >= 2 && concTransferPctSum >= 8));
    const bundleOk =
      strictBundlePct <= 12 &&
      !transferClusterBad &&
      !graphClusterBad &&
      !twinBundleDetected &&
      !botHoldersBad;

    checks.push({
      id: 'fresh_grad_bundle_guard',
      layer: 'SECURITY',
      label: '[v8.1 Anti-Sindikat] Anti-Jito-Bundle & Insider Cluster (< $250K)',
      passed: bundleOk,
      severity: 'HARD_VETO',
      actual: `Insider ${strictBundlePct.toFixed(1)}% · ConcTrf ${concTransferPctSum.toFixed(1)}% · Twin ${maxTwinBundleCount}W${
        botHoldersPct !== null ? ` · Bot ${botHoldersPct.toFixed(0)}%` : ''
      }`,
      threshold: `Insider/Trade <= 12%, ConcTrf <= ${maxConcTransferAllowed.toFixed(0)}%, < 3 dompet kembar Jito, Bot <= 20%`,
      detail: bundleOk
        ? `Bebas kluster Jito bundler/insider berat (Insider ${strictBundlePct.toFixed(1)}%, ConcTrf ${concTransferPctSum.toFixed(1)}%).`
        : twinBundleDetected
        ? `DITOLAK (Anti-Sindikat): Kluster split-wallet Jito bundler (${maxTwinBundleCount} dompet identik = ${maxTwinBundleTotal.toFixed(1)}%).`
        : botHoldersBad
        ? `DITOLAK (Anti-Sindikat): Bot holders terlalu tinggi (${botHoldersPct?.toFixed(1)}% > 20%).`
        : `DITOLAK (Anti-Sindikat): Jito Bundle / Insider Cluster aktif (Insider ${strictBundlePct.toFixed(1)}%, ConcTrf ${concTransferPctSum.toFixed(1)}%).`,
    });
    if (!bundleOk) {
      vetoReasons.push(`[Anti-Sindikat] Jito Bundle / Insider Cluster terdeteksi (${bundleInsiderPct.toFixed(1)}%)`);
    }

    // --- FAKTOR 2: Rekam Jejak Wallet Dev (Anti Serial Farmer + Public Launchpad Exemption) ---
    if (jupToken?.audit) {
      if (typeof jupToken.audit.devMints === 'number') devMintsVal = Math.round(jupToken.audit.devMints);
      if (typeof jupToken.audit.devMigrations === 'number') {
        devMigrationsVal = Math.round(jupToken.audit.devMigrations);
      }
      const isJupSus = jupToken.audit.isSus === true;
      const migRatio =
        devMintsVal !== null && devMintsVal > 0 && devMigrationsVal !== null
          ? devMigrationsVal / devMintsVal
          : 1;
      const jupDevPct =
        typeof jupToken.audit.devBalancePercentage === 'number'
          ? jupToken.audit.devBalancePercentage
          : 0;
      const effectiveDevPct = Math.max(creatorBalancePct, jupDevPct);
      const isPublicLaunchpadDeployer =
        !isJupSus &&
        effectiveDevPct <= 0.5 &&
        devMintsVal !== null &&
        devMintsVal >= 50 &&
        devMigrationsVal !== null &&
        devMigrationsVal >= 10;
      const isCtoMatured = isDailyToken && totalHolders >= 600 && creatorBalancePct <= 0.1;
      const isSerialFarmer =
        !isCtoMatured &&
        !isPublicLaunchpadDeployer &&
        ((devMintsVal !== null && devMintsVal >= 15) ||
          (devMintsVal !== null &&
            devMintsVal >= 6 &&
            ((devMigrationsVal ?? 0) <= 1 || migRatio < 0.25)));
      const devRepOk = !isJupSus && !isSerialFarmer;

      checks.push({
        id: 'fresh_grad_dev_reputation',
        layer: 'SECURITY',
        label: '[v8.1 Anti-Sindikat] Rekam Jejak Dev (Anti Serial Farmer & isSus)',
        passed: devRepOk,
        severity: 'HARD_VETO',
        actual: `Mints ${devMintsVal ?? '?'} · Lulus ${devMigrationsVal ?? '?'}${
          isPublicLaunchpadDeployer ? ' · LAUNCHPAD 0% BAG' : ''
        }${isJupSus ? ' · SUS!' : ''}`,
        threshold: 'Bukan Serial Farmer (devMints < 15 / Public Launchpad >=10 lulus & 0% bag, tidak isSus)',
        detail: isPublicLaunchpadDeployer
          ? `Deployer Launchpad Publik terverifikasi (Mints=${devMintsVal}, Lulus=${devMigrationsVal}, DevBag=${creatorBalancePct.toFixed(1)}%).`
          : devRepOk
          ? `Riwayat dev bersih (Mints=${devMintsVal ?? '?'}, Migrasi=${devMigrationsVal ?? '?'}).`
          : isJupSus
          ? 'DITOLAK (Anti-Sindikat): Token/Dev ditandai mencurigakan (isSus) oleh Jupiter.'
          : `DITOLAK (Anti-Sindikat): Dev Serial Farmer terdeteksi (${devMintsVal} koin dibuat, hanya ${devMigrationsVal ?? 0} lulus).`,
      });
      if (!devRepOk) {
        vetoReasons.push(
          isJupSus
            ? '[Anti-Sindikat] Dev/Token ditandai isSus oleh Jupiter'
            : `[Anti-Sindikat] Dev Serial Farmer (${devMintsVal} mints, ${devMigrationsVal ?? 0} migrasi)`
        );
      }
    }

    // --- FAKTOR 3: Pembeli Unik Bersih vs Volume Bot (khusus Jalur 4 Fresh-Grad) ---
    if (isFreshGrad && jupToken) {
      const s5 = jupToken.stats5m;
      const buyVol5m = asNum(s5?.buyVolume, 0);
      const buyOrgVol5m = typeof s5?.buyOrganicVolume === 'number' ? s5.buyOrganicVolume : null;

      const orgScoreOk = organicScoreVal === null || organicScoreVal >= 40;
      const netBuyersOk = numNetBuyers5mVal === null || numNetBuyers5mVal > 0;
      const highOrgTerminalFlow = organicScoreVal !== null && organicScoreVal >= 65;
      const orgBuyersRatioOk =
        numTraders5mVal === null ||
        numTraders5mVal < 20 ||
        numOrganicBuyers5mVal === null ||
        (highOrgTerminalFlow
          ? numOrganicBuyers5mVal >= 5 && numOrganicBuyers5mVal / Math.max(1, numTraders5mVal) >= 0.08
          : numOrganicBuyers5mVal >= 12 && numOrganicBuyers5mVal / Math.max(1, numTraders5mVal) >= 0.22);
      const orgVolRatioOk =
        buyVol5m < 5_000 ||
        buyOrgVol5m === null ||
        buyOrgVol5m / buyVol5m >= (highOrgTerminalFlow ? 0.03 : 0.35);

      const organicBuyersOk = orgScoreOk && netBuyersOk && orgBuyersRatioOk && orgVolRatioOk;
      checks.push({
        id: 'fresh_grad_organic_buyers',
        layer: 'SECURITY',
        label: '[Faktor 3] Pembeli Unik Bersih vs Volume Bot (Jupiter v2)',
        passed: organicBuyersOk,
        severity: 'HARD_VETO',
        actual: `OrgScore ${organicScoreVal ?? 'N/A'} · OrgBuy ${numOrganicBuyers5mVal ?? '?'}/${numTraders5mVal ?? '?'} · NetBuy ${numNetBuyers5mVal ?? '?'}`,
        threshold: 'OrgScore >= 40, NetBuyers > 0, OrgBuyers >= 12 (>=22%), OrgVol >= 35%',
        detail: organicBuyersOk
          ? 'Pembeli organik unik dominan & terbebas dari wash-volume bot.'
          : !orgScoreOk
          ? `DITOLAK (Faktor 3): Organic Score Jupiter rendah (${organicScoreVal} < 40).`
          : !netBuyersOk
          ? `DITOLAK (Faktor 3): Net Buyers negatif/nol (${numNetBuyers5mVal} <= 0 — distribusi aktif).`
          : `DITOLAK (Faktor 3): Rasio pembeli/volume organik terlalu rendah (${numOrganicBuyers5mVal}/${numTraders5mVal}) — indikasi volume bot.`,
      });
      if (!organicBuyersOk) {
        vetoReasons.push(`[Faktor 3] Pembeli organik rendah / indikasi volume bot (OrgScore ${organicScoreVal ?? 'N/A'})`);
      }
    }

    // --- FAKTOR 5: Kualitas Dompet Pembeli (Anti Burner/Sybil Cluster via RPC untuk SEMUA < $250K!) ---
    if (Array.isArray(holderSolBalances) && holderSolBalances.length >= 4) {
      const nBal = holderSolBalances.length;
      const dustWallets = holderSolBalances.filter((b) => b < 0.15).length;
      const healthyWallets = holderSolBalances.filter((b) => b >= 0.25).length;
      freshWalletClusterPctVal = Number(((dustWallets / nBal) * 100).toFixed(1));
      healthyWalletsCountVal = healthyWallets;

      let maxSameSolCluster = 1;
      for (let i = 0; i < nBal; i++) {
        let same = 1;
        for (let j = i + 1; j < nBal; j++) {
          if (Math.abs(holderSolBalances[j] - holderSolBalances[i]) <= 0.02) same += 1;
        }
        if (same > maxSameSolCluster) maxSameSolCluster = same;
      }
      const cookieCutterSybil = maxSameSolCluster >= 4 && freshWalletClusterPctVal >= 40;
      const walletQualityOk = freshWalletClusterPctVal < 60 && !cookieCutterSybil;

      checks.push({
        id: 'fresh_grad_wallet_quality',
        layer: 'SECURITY',
        label: '[v8.0 Anti-Sindikat] Kualitas Dompet Top-Holder (Anti Burner/Sybil RPC)',
        passed: walletQualityOk,
        severity: 'HARD_VETO',
        actual: `Dompet Sehat ${healthyWallets}/${nBal} (>=0.25 SOL) · Burner <0.15 SOL: ${freshWalletClusterPctVal.toFixed(0)}%`,
        threshold: 'Burner < 60% & bebas kluster funding SOL identik (>= 4 dompet)',
        detail: walletQualityOk
          ? `Pembeli teratas didominasi dompet aktif ber-saldo SOL nyata (${healthyWallets}/${nBal} sehat).`
          : `DITOLAK (Anti-Sindikat RPC): Kluster Fresh-Wallet/Burner Sybil (${freshWalletClusterPctVal.toFixed(0)}% < 0.15 SOL, ${maxSameSolCluster} saldo identik).`,
      });
      if (!walletQualityOk) {
        vetoReasons.push(`[Anti-Sindikat RPC] Kluster Burner/Fresh-Wallet Sybil (${freshWalletClusterPctVal.toFixed(0)}% < 0.15 SOL)`);
      }
    }

    // --- FAKTOR 6: Identitas Sosial & Profil Aktif (Jalur 3 & Jalur 4) ---
    if (isFreshGrad || isMicroScalp) {
      checks.push({
        id: 'fresh_grad_social_dna',
        layer: 'SECURITY',
        label: '[Faktor 6] Identitas Sosial & Profil Aktif (Anti Koin Kosongan)',
        passed: socialDnaVerified,
        severity: 'HARD_VETO',
        actual: socialDnaVerified
          ? `Aktif (${pair.info?.socials?.length ?? 0} sosial${hasDexWeb ? ', Web' : ''}${jupHasSocials ? ', JupMeta' : ''})`
          : 'KOSONG (0 Sosial & 0 Website)',
        threshold: 'Wajib memiliki minimal 1 tautan Sosial (X/TG) atau Website aktif',
        detail: socialDnaVerified
          ? 'Identitas komunitas/sosial terverifikasi (bukan koin kosongan sekali buang).'
          : 'DITOLAK (Faktor 6): Koin kosongan tanpa X/Telegram/Website — rawan hit-and-run dump.',
      });
      if (!socialDnaVerified) {
        vetoReasons.push('[Faktor 6] Koin kosongan tanpa Sosial/Website (hit-and-run)');
      }
    }

    const shieldChecks = checks.filter((c) => c.id.startsWith('fresh_grad_'));
    syndicateShieldVerified = shieldChecks.length > 0 && shieldChecks.every((c) => c.passed);
    if (isFreshGrad) {
      freshGrad6FactorPassed = syndicateShieldVerified;
    }
  }

  return {
    passed: vetoReasons.length === 0,
    source: 'RUGCHECK_LIVE',
    vetoReasons,
    checks,
    metrics: {
      mintAuthorityRevoked,
      freezeAuthorityRevoked,
      hasDangerousToken2022Ext,
      transferFeePct,
      creatorBalancePct: Number(creatorBalancePct.toFixed(2)),
      totalHolders,
      top10PurePct: Number(top10PurePct.toFixed(2)),
      maxSinglePurePct: Number(maxSinglePurePct.toFixed(2)),
      rank5PurePct: Number(rank5PurePct.toFixed(2)),
      outsidePoolPct: Number(outsidePoolPct.toFixed(2)),
      lpLockedPct: lpLockedPct !== null ? Number(lpLockedPct.toFixed(1)) : null,
      hardQuoteVerified,
      hardQuoteSymbol: hardQuoteSymbol || String(pair.quoteToken?.symbol ?? 'UNKNOWN'),
      hardQuoteReserveRatioPct:
        hardQuoteReserveRatioPct !== null ? Number(hardQuoteReserveRatioPct.toFixed(1)) : null,
      rugScore: rugScoreVal,
      holdersPerMin,
      cleanViralPareto,
      mcPerHolderUsd,
      bundleInsiderPct,
      devMints: devMintsVal,
      devMigrations: devMigrationsVal,
      organicScore: organicScoreVal,
      numOrganicBuyers5m: numOrganicBuyers5mVal,
      numNetBuyers5m: numNetBuyers5mVal,
      numTraders5m: numTraders5mVal,
      freshWalletClusterPct: freshWalletClusterPctVal,
      healthyWalletsCount: healthyWalletsCountVal,
      socialDnaVerified,
      freshGrad6FactorPassed,
      netDollarInflow5mUsd: netDollarInflow5mVal,
      buyVolShare5mPct: buyVolShare5mVal,
      holderChange1hPct: holderChange1hVal,
      holderChange5mPct: holderChange5mVal,
      sellToBuyTicketRatio5m: sellToBuyTicketRatio5mVal,
      syndicateShieldVerified,
    },
  };
}
