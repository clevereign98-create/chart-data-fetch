// Pencocokan logo koin: kode aset di exchange → id koin CoinGecko → logo (docs/DATA-NOTES.md 14).
// Prinsip: TIDAK ADA LOGO LEBIH BAIK DARIPADA LOGO SALAH. Ticker yang sama saja tidak pernah cukup.
//   node scripts/logo/logo.mjs ambil               → unduh data publik + cocokkan → data-logo/ (tidak menulis ke server)
//   node scripts/logo/logo.mjs cek                 → laporan dari hasil terakhir
//   node scripts/logo/logo.mjs kirim uji|lokal|online
//   node scripts/logo/logo.mjs otomatis            → GitHub Actions (INGEST_URL & INGEST_TOKEN dari environment)
// File ini berdiri sendiri (tanpa paket): salinannya ada di repo chart-data-fetch. Token tidak pernah dicetak.
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const CG = 'https://api.coingecko.com/api/v3';
const CG_GAP_MS = 12_000; // CoinGecko tanpa kunci: pelan
const NEAR = 0.05; // harga exchange vs CoinGecko
const STALE_S = 6 * 3600; // harga CoinGecko yang lebih tua tidak dipakai sebagai bukti
const EXCHANGES = ['binance', 'bitget', 'bitunix'];
const QUOTES = /^(USDT|USDC|USD1|FDUSD|USD)$/;
/** Entri CoinGecko untuk kontrak ×1000 = koin yang sama → satu logo. */
const ALIAS = { '1000bonk': 'bonk', '1000shib': 'shiba-inu', '1000cat': 'simon-s-cat', '1mbabydoge': 'baby-doge-coin', '1000rats': 'rats', '1000sats-ordinals': 'sats-ordinals' };
const real = (id) => ALIAS[id] ?? id;
const nap = (ms) => new Promise((r) => setTimeout(r, ms));
const norm = (s) => String(s ?? '').toLowerCase().replace(/[^a-z0-9]/g, '');

/** Pengali kontrak: 1000PEPE → [1000, 'PEPE']. */
export function splitBase(base) {
  const m = base.match(/^(1000000|100000|10000|1000|1M)(?=[A-Z])/);
  return m ? [m[1] === '1M' ? 1e6 : Number(m[1]), base.slice(m[1].length)] : [1, base];
}

/** Token saham di CoinGecko (xStocks, bStocks, Reality, …): bukan koin tersendiri, logonya logo sahamnya. */
export const TOKEN_STOCK = /-rstock(-\d+)?$|-xstock$|bstocks?(-|$)|prestocks|ondo-tokenized|dinari/;
/** Kode saham yang ditulis berbeda di bursa US. */
const US_CODE = { BRKB: 'BRK.B', BRKA: 'BRK.A', BFB: 'BF.B' };
/** Kontrak komoditas / logam: CL = minyak, bukan saham Colgate. */
const NOT_STOCK = /-futures$|^(gold|silver|platinum|palladium)$/;

/**
 * Saham US mana yang dimaksud aset ini ("us:META"), atau null. Bukti:
 *   Bitget menyebutnya sendiri (daftar resmi: wilayah US + ISIN), atau
 *   exchange lain menandainya saham / kode yang sama adalah perp saham di Bitget, DAN harganya sama dengan saham itu.
 */
export function stockOf(a, coins, stocks) {
  if (a.us) return `us:${a.us}`;
  if (!stocks || a.ex === 'bitget' || NOT_STOCK.test(a.rwa ?? '')) return null;
  const own = a.bstock ? a.base.replace(/B$/, '') : a.base;
  // Kode yang di Bitget adalah komoditas / saham bursa lain (BYD Hong Kong ≠ Boyd Gaming) tidak pernah dianggap saham US.
  if (!a.bstock && stocks.other.includes(own)) return null;
  const code = (!a.bstock && stocks.perp[own]) || US_CODE[own] || own;
  const price = coins[`us:${code}`]?.price;
  if (!price || !a.px.length || !(a.stock || stocks.perp[own])) return null;
  return a.px.every((v) => Math.abs(v / price - 1) < NEAR) ? `us:${code}` : null;
}

// ---------- unduh ----------

async function getJson(url, tries = 3) {
  for (let i = 1; ; i++) {
    try {
      const res = await fetch(url, { headers: { accept: 'application/json', 'user-agent': 'chart-data-fetch/1' }, signal: AbortSignal.timeout(60_000) });
      if (res.ok) return await res.json();
      if (i >= tries || (res.status !== 429 && res.status < 500)) throw Object.assign(new Error(`HTTP ${res.status}`), { final: true });
      await nap(res.status === 429 ? 65_000 : 5_000);
    } catch (err) {
      if (err.final || i >= tries) throw new Error(`${new URL(url).host}${new URL(url).pathname}: ${err.message}`);
      await nap(5_000);
    }
  }
}

export async function download(overrideIds = [], log = console.log) {
  const bg = 'https://api.bitget.com/api/v2', bn = 'https://data-api.binance.vision/api/v3';
  let last = 0;
  const cg = async (path) => {
    await nap(Math.max(0, last + CG_GAP_MS - Date.now()));
    try {
      return await getJson(CG + path, 4);
    } finally {
      last = Date.now();
    }
  };
  /** Pasangan spot satu exchange (100 per halaman): [{ base, coin_id, converted_last }]. */
  const spotList = async (ex) => {
    const all = [];
    for (let page = 1; page <= 25; page++) {
      const t = (await cg(`/exchanges/${ex}/tickers?page=${page}`)).tickers;
      all.push(...t);
      if (t.length < 100) break;
    }
    log(`daftar spot ${ex}: ${all.length}`);
    return all;
  };
  const optional = (p) => p.catch((err) => (log(`(tidak wajib) ${err.message}`), null));
  const [bgStockSpot, bgStockPerp, bgSpot, bgPerp, bgCoins, bgSpotPx, bgPerpPx, bnSpot, bnSpotPx, bnAssets, bxPerp, bxSpot, bxPx, lists] = await Promise.all([
    // Jenis instrumen, wilayah bursa, ISIN & nama perusahaan hanya ada di API v3.
    getJson('https://api.bitget.com/api/v3/market/instruments?category=SPOT'), getJson('https://api.bitget.com/api/v3/market/instruments?category=USDT-FUTURES'),
    getJson(`${bg}/spot/public/symbols`), getJson(`${bg}/mix/market/contracts?productType=USDT-FUTURES`), getJson(`${bg}/spot/public/coins`),
    getJson(`${bg}/spot/market/tickers`), getJson(`${bg}/mix/market/tickers?productType=USDT-FUTURES`),
    getJson(`${bn}/exchangeInfo?permissions=SPOT&symbolStatus=TRADING&showPermissionSets=false`), getJson(`${bn}/ticker/price`),
    // Nama lengkap aset Binance: alamat yang dipakai situsnya sendiri, tidak terdokumentasi → tidak wajib.
    optional(getJson('https://www.binance.com/bapi/asset/v2/public/asset/asset/get-all-asset')),
    getJson('https://fapi.bitunix.com/api/v1/futures/market/trading_pairs'), getJson('https://openapi.bitunix.com/api/spot/v1/common/coin_pair/list'),
    getJson('https://fapi.bitunix.com/api/v1/futures/market/tickers'),
    (async () => ({
      coins: await cg('/coins/list?include_platform=true'),
      binance: await cg('/derivatives/exchanges/binance_futures?include_tickers=unexpired'),
      bitget: await cg('/derivatives/exchanges/bitget_futures?include_tickers=unexpired'),
      bitunix: await cg('/derivatives/exchanges/bitunix_futures?include_tickers=unexpired'),
      spot: { binance: await optional(spotList('binance')), bitunix: await optional(spotList('bitunix')) },
    }))(),
  ]);

  const assets = new Map();
  const add = (ex, base, market, price) => {
    const b = String(base ?? '').toUpperCase();
    if (!/^[A-Z0-9]{1,30}$/.test(b)) return;
    const k = `${ex}:${b}`;
    if (!assets.has(k)) assets.set(k, { ex, base: b, markets: [], px: [], list: [], addr: [], name: null, stock: false });
    const a = assets.get(k);
    if (!a.markets.includes(market)) a.markets.push(market);
    if (Number(price) > 0) a.px.push(Number(price));
  };
  const priceMap = (rows, key, val) => new Map(rows.map((r) => [String(r[key]).toUpperCase(), Number(r[val])]));
  const from = (ex, market, rows, base, quote, live, px) => {
    let n = 0;
    for (const s of rows) if (live(s)) add(ex, s[base], market, QUOTES.test(String(s[quote]).toUpperCase()) ? px?.get(String(s.symbol).toUpperCase()) : 0), n++;
    // Daftar yang mendadak kecil = jawaban rusak → berhenti, tabel lama tetap dipakai.
    if (n < 100) throw new Error(`daftar ${ex} ${market} terlalu pendek (${n})`);
  };
  from('bitget', 'spot', bgSpot.data, 'baseCoin', 'quoteCoin', (s) => s.status !== 'offline', priceMap(bgSpotPx.data, 'symbol', 'lastPr'));
  from('bitget', 'perp', bgPerp.data, 'baseCoin', 'quoteCoin', (s) => s.symbolStatus !== 'off', priceMap(bgPerpPx.data, 'symbol', 'lastPr'));
  from('binance', 'spot', bnSpot.symbols, 'baseAsset', 'quoteAsset', (s) => s.status === 'TRADING', priceMap(bnSpotPx, 'symbol', 'price'));
  from('bitunix', 'perp', bxPerp.data, 'base', 'quote', (s) => s.symbolStatus === 'OPEN', priceMap(bxPx.data, 'symbol', 'lastPrice'));
  from('bitunix', 'spot', bxSpot.data, 'base', 'quote', (s) => Number(s.isOpen) === 1 && Number(s.isShow) === 1, null);
  // Perp Binance menolak sebagian lokasi server → daftarnya dari CoinGecko (isi & harganya sama).
  for (const t of lists.binance.tickers) if (t.contract_type === 'perpetual') add('binance', t.base, 'perp', QUOTES.test(t.target) ? t.converted_last?.usd : 0); // `last` dibulatkan 3 desimal
  for (const ex of EXCHANGES)
    for (const t of lists[ex].tickers) {
      const a = assets.get(`${ex}:${String(t.base).toUpperCase()}`);
      if (!a) continue;
      if (t.coin_id && !a.list.includes(real(t.coin_id))) a.list.push(real(t.coin_id));
      if (t.rwa_id) (a.stock = true), (a.rwa = t.rwa_id);
    }
  for (const [ex, tickers] of Object.entries(lists.spot))
    for (const t of tickers ?? []) {
      const a = assets.get(`${ex}:${String(t.base).toUpperCase()}`);
      if (!a || !t.coin_id || t.is_stale) continue;
      if (!a.list.includes(real(t.coin_id))) a.list.push(real(t.coin_id));
      // Harga spot Bitunix hanya ada di sini.
      if (ex === 'bitunix' && !t.is_anomaly && Number(t.converted_last?.usd) > 0) a.px.push(Number(t.converted_last.usd));
    }

  const byAddr = new Map(), bySym = new Map(), coin = new Map();
  for (const c of lists.coins) {
    const sym = c.symbol.toUpperCase();
    coin.set(c.id, { name: c.name, sym });
    (bySym.get(sym) ?? bySym.set(sym, []).get(sym)).push(c.id);
    for (const adr of Object.values(c.platforms ?? {})) if (adr) (byAddr.get(adr.toLowerCase()) ?? byAddr.set(adr.toLowerCase(), new Set()).get(adr.toLowerCase())).add(c.id);
  }
  for (const c of bgCoins.data) {
    const a = assets.get(`bitget:${String(c.coin).toUpperCase()}`);
    if (!a) continue;
    const syms = [a.base, splitBase(a.base)[1]];
    for (const ch of c.chains ?? [])
      for (const id of byAddr.get(String(ch.contractAddress ?? '').toLowerCase()) ?? [])
        // Alamat token jembatan (mis. "Bridged Wrapped Ether (Starkgate)") bukan bukti untuk koin aslinya.
        if (syms.includes(coin.get(id).sym) && !/bridged/i.test(id + coin.get(id).name) && !a.addr.includes(id)) a.addr.push(id);
  }
  // Token saham Binance (TSLAB, NVDAB, …) bukan koin.
  for (const x of bnAssets?.data ?? []) if ((x.tags ?? []).some((g) => /stock/i.test(g))) { const a = assets.get(`binance:${x.assetCode}`); if (a) a.stock = a.bstock = true; }
  const names = [...(bnAssets?.data ?? []).map((x) => ['binance', x.assetCode, x.assetName]), ...bxSpot.data.map((x) => ['bitunix', x.base, x.fullName])];
  for (const [ex, code, full] of names) {
    const a = assets.get(`${ex}:${String(code).toUpperCase()}`);
    if (!a || !full || norm(full) === norm(a.base)) continue; // nama = ticker bukan bukti tambahan
    const hit = (bySym.get(splitBase(a.base)[1]) ?? []).filter((id) => norm(coin.get(id).name) === norm(full));
    if (hit.length === 1) a.name = hit[0];
  }

  // Saham US menurut Bitget. Token spot "rMETA" = saham META; perp dicocokkan lewat ISIN ("TSTOCK" = T, AT&T).
  const stocks = { perp: {}, other: [] }, us = {}, byIsin = new Map();
  const bgPx = (sym, m) => m.find((x) => x.symbol === sym)?.lastPr;
  for (const x of bgStockSpot.data) {
    if (x.marketRegion !== 'US' || !/^r[A-Z0-9]+$/.test(x.baseCoin)) continue;
    const code = US_CODE[x.baseCoin.slice(1)] ?? x.baseCoin.slice(1);
    us[code] = { name: x.fullName || code, sym: code, image: null, price: Number(bgPx(x.symbol, bgSpotPx.data)) || null };
    if (x.isin) byIsin.set(x.isin, code);
    const a = assets.get(`bitget:${x.baseCoin.toUpperCase()}`);
    if (a) a.us = code;
  }
  for (const x of bgStockPerp.data) {
    if (x.isRwa !== 'YES') continue;
    const px = Number(bgPx(x.symbol, bgPerpPx.data)), own = US_CODE[x.baseCoin] ?? x.baseCoin.replace(/(.)STOCK$/, '$1'); // "QNTSTOCK" = saham QNT (QNT = koin)
    // Tanpa ISIN: hanya kalau token spot berkode sama ada dan harganya sama (SKHY); selain itu bukan / belum tentu saham US.
    if (x.marketRegion !== 'US' || !(x.isin || Math.abs(px / us[own]?.price - 1) < NEAR)) {
      stocks.other.push(x.baseCoin);
      continue;
    }
    const code = byIsin.get(x.isin) ?? own;
    // Harga perp lebih ramai daripada token spotnya.
    us[code] = { name: (us[code]?.name !== code && us[code]?.name) || x.fullName || code, sym: code, image: null, price: px || us[code]?.price || null };
    stocks.perp[x.baseCoin] = code;
    const a = assets.get(`bitget:${x.baseCoin.toUpperCase()}`);
    if (a) a.us = code;
  }
  if (Object.keys(us).length < 200) throw new Error(`daftar saham bitget terlalu pendek (${Object.keys(us).length})`);

  const list = [...assets.values()];
  const ids = [...new Set([...overrideIds, ...list.flatMap((a) => [...a.list, ...a.addr, ...(a.name ? [a.name] : [])])])];
  const coins = {};
  for (let i = 0; i < ids.length; i += 250) {
    log(`harga & logo CoinGecko ${i}/${ids.length}`);
    for (const c of await cg(`/coins/markets?vs_currency=usd&per_page=250&ids=${ids.slice(i, i + 250).join(',')}`)) {
      const fresh = c.last_updated && Date.now() - Date.parse(c.last_updated) < STALE_S * 1000;
      coins[c.id] = { name: c.name, sym: c.symbol.toUpperCase(), image: imageOf(c.image), price: fresh && c.current_price > 0 ? c.current_price : null };
    }
  }
  for (const [code, x] of Object.entries(us)) coins[`us:${code}`] = x;
  // Cadangan gambar kalau logo.dev tidak punya: gambar token saham itu di CoinGecko.
  const rank = (id) => (/-xstock$/.test(id) ? 0 : /-bstocks-/.test(id) ? 1 : 2);
  for (const a of list) {
    const x = coins[stockOf(a, coins, stocks)];
    for (const id of x ? [...a.list, ...a.addr] : [])
      if (TOKEN_STOCK.test(id) && coins[id]?.image && (!x.from || rank(id) < rank(x.from))) (x.image = coins[id].image), (x.from = id);
  }
  return { at: Date.now(), stocks, complete: !!(bnAssets && lists.spot.binance && lists.spot.bitunix), assets: list, coins };
}

/** Hanya gambar dari server CoinGecko, ukuran "small" (50 px). */
function imageOf(url) {
  return /^https:\/\/(coin-images|assets)\.coingecko\.com\/coins\/images\/\d+\/[a-z]+\/[^\s"'<>]+$/.test(url ?? '') ? url.replace(/\/(large|thumb)\//, '/small/') : null;
}

// ---------- cocokkan ----------

/**
 * Hasil per aset: { ex, base, id | null, status, cand }.
 *   manual / cocok / lama / saham-us = berlogo; saham / ticker-saja / satu-bukti / bentrok / harga-beda / tak-dikenal = inisial.
 * `prev` = tabel di server ("ex:base" → id), `overrides` = shared/logoOverrides.ts.
 */
export function match({ assets, coins, stocks }, overrides = {}, prev = {}) {
  const near = (a, id) => {
    const p = coins[id]?.price;
    if (!p || !a.px.length) return null;
    // Bitunix menulis kontrak ×1000 tanpa awalan ("PEPE" seharga 1.000 PEPE).
    const scale = [1, splitBase(a.base)[0], a.ex === 'bitunix' ? 1000 : 1];
    return a.px.every((v) => scale.some((m) => Math.abs(v / m / p - 1) < NEAR));
  };
  const far = (a, id) => {
    const p = coins[id]?.price;
    return !!p && a.px.length > 0 && a.px.every((v) => [1, splitBase(a.base)[0], a.ex === 'bitunix' ? 1000 : 1].every((m) => v / m / p < 0.67 || v / m / p > 1.5));
  };
  const out = assets.map((a) => {
    const r = (id, status, cand = []) => ({ ex: a.ex, base: a.base, markets: a.markets, id, status, cand });
    const forced = overrides[`${a.ex}:${a.base}`] !== undefined ? overrides[`${a.ex}:${a.base}`] : overrides[`*:${a.base}`];
    if (forced !== undefined) return r(forced !== null && coins[forced] ? forced : null, 'manual', forced ? [forced] : []);
    const ev = [a.list, a.addr, a.name ? [a.name] : []].filter((s) => s.length);
    const cand = [...new Set(ev.flat())];
    const share = stockOf(a, coins, stocks);
    // Ada koin sungguhan bernama & seharga sama → tidak pasti.
    if (share) return cand.some((id) => !TOKEN_STOCK.test(id) && !a.us && near(a, id)) ? r(null, 'bentrok', [share, ...cand]) : r(share, 'saham-us', cand);
    if (a.stock && !cand.length) return r(null, 'saham');
    if (!ev.length) return r(null, 'ticker-saja');
    const both = ev.reduce((x, y) => x.filter((id) => y.includes(id)));
    if (both.length === 1) {
      const ok = near(a, both[0]);
      if (ok || (ok === null && ev.length > 1)) return r(both[0], 'cocok', cand);
      return r(null, ok === null ? 'satu-bukti' : 'harga-beda', cand);
    }
    // Bukti bertentangan: harga boleh memutuskan hanya kalau SEMUA kandidat lain terbukti berbeda harga.
    const yes = cand.filter((id) => near(a, id));
    if (yes.length === 1 && cand.every((id) => id === yes[0] || near(a, id) === false)) return r(yes[0], 'cocok', cand);
    return r(null, 'bentrok', cand);
  });

  // Kode yang ditulis lain ("STXX", "STXSTOCK" = Seagate): perusahaannya sama menurut CoinGecko (rwa_id) DAN harganya sama.
  const firm = new Map();
  out.forEach((x, i) => x.status === 'saham-us' && assets[i].rwa && (firm.get(assets[i].rwa) ?? firm.set(assets[i].rwa, new Set()).get(assets[i].rwa)).add(x.id));
  out.forEach((x, i) => {
    const f = firm.get(assets[i].rwa);
    if (x.status !== 'saham' || f?.size !== 1 || !near(assets[i], [...f][0])) return;
    x.id = [...f][0];
    x.status = 'saham-us';
  });

  // Harga sama di dua exchange tetapi id berbeda = salah satu daftar keliru → tidak ada yang dipercaya.
  const idx = Map.groupBy(out.map((x, i) => i), (i) => out[i].base);
  for (const group of idx.values()) {
    const got = group.filter((i) => out[i].id && out[i].status === 'cocok');
    const clash = got.filter((i) => got.some((j) => out[i].id !== out[j].id && (near(assets[i], out[j].id) || near(assets[j], out[i].id))));
    for (const i of clash) Object.assign(out[i], { cand: [...new Set(clash.map((j) => out[j].id))] });
    for (const i of clash) Object.assign(out[i], { id: null, status: 'bentrok' });
  }

  // Belum terbukti, tetapi kode yang sama sudah terbukti di exchange lain DAN harganya sama → koin yang sama.
  // Tidak berlaku untuk stablecoin (harga ±1 tidak membuktikan apa pun) dan tidak kalau dua exchange memakai koin berbeda.
  const proven = new Map();
  for (const x of out) if (x.id && x.status === 'cocok') (proven.get(x.base) ?? proven.set(x.base, new Set()).get(x.base)).add(x.id);
  out.forEach((x, i) => {
    const p = proven.get(x.base);
    // Kandidat sendiri yang harganya jauh (> 1,5×) = pasti bukan koin itu, jadi tidak menghalangi.
    const wrong = x.status === 'harga-beda' && x.cand.every((id) => far(assets[i], id));
    if (x.id || p?.size !== 1 || !(wrong || ['ticker-saja', 'satu-bukti'].includes(x.status))) return;
    const id = [...p][0], price = coins[id]?.price;
    if ((x.cand.length && !wrong && !x.cand.includes(id)) || !price || Math.abs(price - 1) < 0.1 || !near(assets[i], id)) return;
    x.id = id;
    x.status = 'cocok';
  });

  // Yang kemarin sudah terbukti tidak hilang karena harga bergejolak atau satu sumber sedang mati; hanya kalau dibantah.
  out.forEach((x, i) => {
    const was = prev[`${x.ex}:${x.base}`];
    if (x.id || !was || !coins[was] || x.status === 'manual') return;
    const share = was.startsWith('us:');
    if (share ? !assets[i].stock || x.status === 'bentrok' : x.status === 'saham') return;
    if (!share && x.cand.length && !x.cand.includes(was)) return;
    if (far(assets[i], was)) return;
    x.id = was;
    x.status = 'lama';
  });
  for (const x of out) if (x.id && !x.id.startsWith('us:') && !coins[x.id]?.image) x.status = 'tanpa-gambar';
  return out;
}

/** Isi kiriman ke server. */
export function payload({ at, coins }, rows) {
  const used = [...new Set(rows.filter((r) => r.id).map((r) => r.id))].sort();
  return {
    at,
    coins: used.map((id) => [id, coins[id].name.slice(0, 80), coins[id].image]),
    // Saham / aset tanpa bukti apa pun tidak dikirim: tidak ada di tabel = inisial.
    map: rows.filter((r) => r.id || ['bentrok', 'harga-beda', 'satu-bukti'].includes(r.status)).map((r) => [r.ex, r.base, r.id, r.status]),
  };
}

export function summary(rows) {
  const out = {};
  for (const r of rows) ((out[r.ex] ??= {})[r.status] = (out[r.ex][r.status] ?? 0) + 1);
  return out;
}

// ---------- server ----------

async function server(url, token) {
  const call = async (method, body) => {
    const res = await fetch(`${url.replace(/\/$/, '')}/ingest/logos`, {
      method, headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' }, body: body && JSON.stringify(body), signal: AbortSignal.timeout(60_000),
    });
    if (!res.ok) throw new Error(`server HTTP ${res.status}: ${(await res.text()).slice(0, 200)}`);
    return res.json();
  };
  return { state: () => call('GET'), send: (b) => call('POST', b) };
}

async function main([cmd, target]) {
  const root = new URL('../../', import.meta.url), dir = new URL('data-logo/', root), file = new URL('hasil.json', dir);
  if (cmd === 'otomatis') {
    const { INGEST_URL, INGEST_TOKEN, KERING } = process.env;
    if (!INGEST_URL || !INGEST_TOKEN) throw new Error('INGEST_URL / INGEST_TOKEN kosong');
    const api = await server(`${INGEST_URL.replace(/\/+$/, '').replace(/\/api$/, '')}/api`, INGEST_TOKEN); // sama dengan fetch.py
    const st = await api.state();
    const data = await download(Object.values(st.overrides).filter(Boolean), (m) => console.log(m));
    const rows = match(data, st.overrides, st.map);
    console.log(JSON.stringify(summary(rows)));
    if (KERING !== '1') console.log(JSON.stringify(await api.send(payload(data, rows))));
    return;
  }
  const { LOGO_OVERRIDES } = await import(new URL('shared/logoOverrides.ts', root).href);
  if (cmd === 'ambil') {
    const data = await download(Object.values(LOGO_OVERRIDES).filter(Boolean));
    mkdirSync(dir, { recursive: true });
    writeFileSync(file, JSON.stringify(data));
  }
  if (!existsSync(file)) throw new Error('jalankan `ambil` dulu');
  const data = JSON.parse(readFileSync(file, 'utf8'));
  if (cmd === 'kirim') {
    const where = { uji: ['http://127.0.0.1:8788/api', '.dev.vars'], lokal: ['http://127.0.0.1:8787/api', '.dev.vars'], online: [null, '.env.ingest'] }[target];
    if (!where) throw new Error('kirim uji | lokal | online');
    const env = Object.fromEntries(readFileSync(new URL(where[1], root), 'utf8').split(/\r?\n/).flatMap((l) => (/^([A-Z_]+)\s*=\s*"?([^"]*)"?\s*$/.exec(l) ? [[RegExp.$1, RegExp.$2]] : [])));
    const api = await server(where[0] ?? 'https://chart-app.tradingview-rebuild.workers.dev/api', env.INGEST_TOKEN);
    const st = await api.state();
    console.log(target, JSON.stringify(await api.send(payload(data, match(data, LOGO_OVERRIDES, st.map)))));
    return;
  }
  const { report } = await import('./laporan.mjs');
  await report(data, match(data, LOGO_OVERRIDES), root);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href)
  main(process.argv.slice(2)).catch((err) => {
    console.error(`[logo] GAGAL: ${err.message}`);
    process.exitCode = 1;
  });
