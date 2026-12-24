# Pengambil data terjadwal untuk chart-app (Fase 9F sesi F2). Repo ini PUBLIK: hanya script, tanpa data, tanpa rahasia.
#
# Python 3.7 (ForexConnect FXCM hanya ada untuk Python 3.5-3.7). Dijalankan GitHub Actions tiap 10 menit
# (.github/workflows/ambil.yml): dipicu Cron Trigger aplikasi, jadwal GitHub sebagai cadangan. Setiap run:
#   1. Tanya aplikasi (GET /api/ingest/state) sampai mana candle tersimpan dan potongan mana yang berisi cadangan.
#   2. FXCM: ambil m1, H1, D1 mulai 3 hari sebelum candle terakhir (koreksi ikut masuk) + seluruh potongan
#      bercadangan -> dikirim dengan "buang cadangan", jadi FXCM selalu menggantikan cadangan.
#   3. FXCM gagal -> cadangan Bitget perp: candle 1 menit, HANYA di menit yang biasanya buka di FXCM (pola 4 minggu
#      terakhir data FXCM), harga tidak diubah, volume 0 (volume Bitget bukan satuan yang sama dengan FXCM).
#      H1 & D1 yang berisi menit cadangan disusun ulang dari candle 1 menit dan ditandai cadangan.
#   4. Status per sumber dikirim ke aplikasi; GitHub Issue dibuka/ditutup otomatis (gagal 3x, login ditolak,
#      pengingat akun demo hari ke-25).
#   5. Candle Bitget 1 jam & harian untuk simbol crypto yang disimpan aplikasi (bitget_candles.py). Gagal di sini tidak
#      memengaruhi FXCM.
#
# Rahasia hanya dari environment (GitHub Secrets): FXCM_USER, FXCM_PASSWORD, INGEST_URL, INGEST_TOKEN.
# Script ini TIDAK PERNAH mencetak rahasia atau alamat aplikasi.
#
# Pilihan uji (environment): KERING=1 -> tidak menulis apa pun (aplikasi & Issue), hanya laporan;
#   UJI_PASSWORD_SALAH=1 -> login FXCM dengan password salah (menguji cadangan + Issue login);
#   PAKSA_CADANGAN=1 -> FXCM dilewati seolah gangguan server (menguji cadangan tanpa Issue login).

import os, sys, json, time, datetime as dt, urllib.request, urllib.error, urllib.parse

import bitget_candles

# instrumen FXCM, kunci simbol aplikasi (tidak boleh berubah), simbol Bitget perp (cadangan; None = tidak ada cadangan,
# Bitget hanya punya ETF Dow / Russell yang skala harganya beda)
SYMBOLS = [
    ("XAU/USD", "fxcm:cfd:XAUUSD", "XAUUSDT"),
    ("XAG/USD", "fxcm:cfd:XAGUSD", "XAGUSDT"),
    ("SPX500", "fxcm:cfd:SPX500", "SP500USDT"),
    ("NAS100", "fxcm:cfd:NAS100", "NDX100USDT"),
    ("US30", "fxcm:cfd:US30", None),
    ("US2000", "fxcm:cfd:US2000", None),
]
FXCM_URL = "http://www.fxcorporate.com/Hosts.jsp"
DAY = 86400
OVERLAP = 3 * DAY          # ambil ulang 3 hari terakhir setiap run
M1_KEEP = 183 * DAY        # 1 menit disimpan 6 bulan
NEW_DEFAULT = 30 * DAY     # kalau belum ada data sama sekali (seharusnya tidak terjadi setelah impor F1)
BACKUP_MAX = 31 * DAY      # cadangan paling jauh per run; sisanya dilanjutkan run berikutnya
MASK_DAYS = 28             # pola jam pasar FXCM dari 4 minggu terakhir
MAX_BODY = 250000          # byte per kiriman (CPU Worker paket gratis kecil)
FAILS_ISSUE = 3            # gagal berturut-turut sebelum Issue dibuka
DEMO_REMIND_DAY = 25
TOKEN_REMIND_DAYS = 14     # pengingat sebelum token pemicu Cloudflare habis
MIN_GAP = 7 * 60           # detik; run otomatis yang lebih dekat dari ini dilewati

ENV = os.environ
KERING = ENV.get("KERING") == "1"
LOG = []


def log(*a):
    s = " ".join(str(x) for x in a)
    LOG.append(s)
    print(s, flush=True)


def now_s():
    return int(time.time())


def iso(t):
    return (dt.datetime(1970, 1, 1) + dt.timedelta(seconds=int(t))).strftime("%Y-%m-%d %H:%M")


def utc_dt(t):
    return dt.datetime(1970, 1, 1) + dt.timedelta(seconds=int(t))


def ts(d):
    return int((d - dt.datetime(1970, 1, 1)).total_seconds())


# ---------- potongan (SAMA dengan worker/src/candles.ts periodStart) ----------
def period_start(tf, t):
    d = utc_dt(t)
    if tf == "m1":
        return t - t % DAY
    if tf == "H1":
        return ts(dt.datetime(d.year, d.month, 1))
    return ts(dt.datetime(d.year, 1, 1))


def to_chunks(key, tf, rows, mode, drop_from=None, extra_starts=()):
    """rows urut waktu -> potongan. extra_starts = potongan yang harus ikut walau kosong (bekas cadangan)."""
    by = {}
    for r in rows:
        by.setdefault(period_start(tf, r[0]), []).append(r)
    for s in extra_starts:
        by.setdefault(s, [])
    out = []
    for s in sorted(by):
        ch = {"key": key, "tf": tf, "start": s, "mode": mode, "candles": by[s]}
        if drop_from is not None:
            ch["dropBackupFrom"] = drop_from
        out.append(ch)
    return out


# ---------- aplikasi (Worker) ----------
def api_base():
    b = ENV.get("INGEST_URL", "").rstrip("/")
    if not b.endswith("/api"):
        b += "/api"
    return b


def api(method, path, body=None, tries=4):
    url = api_base() + path
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
    err = ""
    for i in range(tries):
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + ENV.get("INGEST_TOKEN", ""),
            "User-Agent": "chart-data-fetch/1"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace")[:200]
            if e.code in (400, 401, 403, 404, 409, 413):
                raise SystemExit("Aplikasi menolak %s %s (HTTP %d): %s" % (method, path.split("?")[0], e.code, txt))
            err = "HTTP %d" % e.code
        except Exception as e:
            err = type(e).__name__
        log("  aplikasi: ulang %d (%s)" % (i + 1, err))
        time.sleep(3 * (i + 1))
    raise SystemExit("Aplikasi tidak bisa dihubungi (%s %s): %s" % (method, path.split("?")[0], err))


def send(chunks, status=None, prune=None):
    """Kirim potongan dalam beberapa kiriman kecil; status & prune ikut kiriman terakhir."""
    if KERING:
        n = sum(len(c["candles"]) for c in chunks)
        log("  [KERING] tidak dikirim: %d potongan, %d candle%s" % (len(chunks), n, ", status" if status else ""))
        return
    batch, size = [], 0
    groups = []
    for ch in chunks:
        n = len(json.dumps(ch["candles"], separators=(",", ":"))) + 120
        if batch and (size + n > MAX_BODY or len(batch) >= 40):
            groups.append(batch)
            batch, size = [], 0
        batch.append(ch)
        size += n
    groups.append(batch)
    for i, g in enumerate(groups):
        body = {"chunks": g}
        if i == len(groups) - 1:
            if status:
                body["status"] = status
            if prune:
                body["pruneM1Before"] = prune
        res = api("POST", "/ingest", body)
        if res.get("status") != "ok":
            raise SystemExit("Jawaban aplikasi tidak ok")
        if res.get("removed"):
            log("  aplikasi: %d potongan lama dibuang" % res["removed"])


def stored(key, tf, a, b):
    q = urllib.parse.urlencode({"key": key, "tf": tf, "from": a, "to": b})
    return api("GET", "/ingest/candles?" + q).get("candles", [])


# ---------- FXCM ----------
class FxcmError(Exception):
    def __init__(self, kind, msg):
        Exception.__init__(self, msg)
        self.kind = kind  # 'login' | 'server'


def is_login_rejected(msg):
    m = msg.lower()
    return ("password" in m or "user name" in m or "username" in m or "login" in m and "incorrect" in m)


def fxcm_login():
    from forexconnect import ForexConnect
    user, pw = ENV.get("FXCM_USER", ""), ENV.get("FXCM_PASSWORD", "")
    if not user or not pw:
        raise FxcmError("login", "FXCM_USER / FXCM_PASSWORD belum diisi di GitHub Secrets")
    if ENV.get("UJI_PASSWORD_SALAH") == "1":
        pw = pw + "-salah-uji"
    fx = ForexConnect()
    try:
        fx.login(user, pw, FXCM_URL, ENV.get("FXCM_CONNECTION", "Demo"))
    except Exception as e:
        msg = str(e).replace(user, "<user>")[:300]
        raise FxcmError("login" if is_login_rejected(msg) else "server", msg)
    return fx


def fxcm_rows(fx, inst, tf, a, b, tries=3):
    for i in range(tries):
        try:
            arr = fx.get_history(inst, tf, utc_dt(a), utc_dt(b))
            out = []
            for r in arr:
                t = int(r["Date"].astype("datetime64[s]").astype(int))
                if a <= t < b:
                    out.append([t, round(float(r["BidOpen"]), 6), round(float(r["BidHigh"]), 6),
                                round(float(r["BidLow"]), 6), round(float(r["BidClose"]), 6), int(r["Volume"]), 0])
            out.sort(key=lambda x: x[0])
            return out
        except Exception as e:
            if i == tries - 1:
                raise FxcmError("server", "%s %s: %s" % (inst, tf, str(e)[:200]))
            time.sleep(3 * (i + 1))


def fxcm_symbol(fx, inst, key, state, now):
    """Ambil ulang FXCM satu simbol; kembalikan daftar potongan (mode merge + buang cadangan)."""
    chunks, info = [], []
    for tf in ("m1", "H1", "D1"):
        last = state["last"].get("%s|%s" % (key, tf))
        backups = [s for (k, t, s) in state["backup"] if k == key and t == tf]
        a = (last - OVERLAP) if last else (now - NEW_DEFAULT)
        if backups:
            a = min(a, min(backups))
        if tf == "m1":
            a = max(a, period_start("m1", now - M1_KEEP))
            backups = [s for s in backups if s >= a]
        b = now + DAY
        rows = fxcm_rows(fx, inst, tf, a, b)
        chunks += to_chunks(key, tf, rows, "merge", drop_from=a, extra_starts=backups)
        info.append("%s %d%s" % (tf, len(rows), (" (+%d cadangan diganti)" % len(backups)) if backups else ""))
        if tf == "m1" and rows:
            info.append("terakhir %s UTC" % iso(rows[-1][0]))
    return chunks, ", ".join(info)


# ---------- cadangan Bitget ----------
def ny_tz():
    import pytz
    return pytz.timezone("America/New_York")


def ny_minute_of_week(t, tz):
    d = utc_dt(t).replace(tzinfo=dt.timezone.utc).astimezone(tz)
    return d.weekday() * 1440 + d.hour * 60 + d.minute


def session_start(t, tz):
    """Awal hari dagang FXCM (17:00 New York) untuk menit t, dalam UTC detik."""
    import pytz
    d = utc_dt(t).replace(tzinfo=pytz.utc).astimezone(tz)
    day = d.date() if d.hour >= 17 else d.date() - dt.timedelta(days=1)
    s = tz.localize(dt.datetime(day.year, day.month, day.day, 17, 0))
    return int(s.timestamp())


def bitget_1m(sym, a, b):
    """Candle 1 menit Bitget perp [a, b), urut waktu. history-candles: maks 200 per permintaan, endTime eksklusif."""
    out = {}
    end = b
    while end > a:
        q = urllib.parse.urlencode({"symbol": sym, "productType": "USDT-FUTURES", "granularity": "1m",
                                    "endTime": end * 1000, "startTime": max(a, end - 200 * 60) * 1000, "limit": 200})
        req = urllib.request.Request("https://api.bitget.com/api/v2/mix/market/history-candles?" + q,
                                     headers={"User-Agent": "chart-data-fetch/1"})
        data = None
        for i in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8")).get("data") or []
                break
            except Exception as e:
                if i == 2:
                    raise RuntimeError("Bitget %s: %s" % (sym, str(e)[:150]))
                time.sleep(2 * (i + 1))
        for c in data:
            t = int(c[0]) // 1000
            if a <= t < b:
                out[t] = [t, float(c[1]), float(c[2]), float(c[3]), float(c[4]), 0, 1]
        end = max(a, end - 200 * 60)
        time.sleep(0.1)
    return [out[t] for t in sorted(out)]


def aggregate(rows, bucket):
    """rows 1 menit urut -> candle per ember; src = 1 kalau ada menit cadangan di dalamnya."""
    res = {}
    for r in rows:
        k = bucket(r[0])
        c = res.get(k)
        if c is None:
            res[k] = [k, r[1], r[2], r[3], r[4], r[5], r[6]]
        else:
            c[2] = max(c[2], r[2])
            c[3] = min(c[3], r[3])
            c[4] = r[4]
            c[5] += r[5]
            c[6] = c[6] or r[6]
    return [res[k] for k in sorted(res)]


def backup_symbol(key, bsym, state, now):
    """Isi candle yang belum ada dengan Bitget. Kembalikan (potongan, keterangan)."""
    tz = ny_tz()
    fx_m1 = [r for r in stored(key, "m1", now - MASK_DAYS * DAY, now + DAY) if r[6] == 0]
    if len(fx_m1) < 2000:
        raise RuntimeError("pola jam pasar FXCM tidak cukup (%d menit), cadangan tidak diisi" % len(fx_m1))
    mask = set(ny_minute_of_week(r[0], tz) for r in fx_m1)
    last_fx = fx_m1[-1][0]
    last_any = state["last"].get("%s|m1" % key) or last_fx
    # mulai sedikit sebelum candle terakhir yang tersimpan (candle cadangan terakhir bisa saja belum selesai)
    a = max(min(last_any, now) - 2 * 3600, last_fx + 60, now - M1_KEEP)
    b = min(now + 60, a + BACKUP_MAX)
    rows = [r for r in bitget_1m(bsym, a, b) if ny_minute_of_week(r[0], tz) in mask]
    if not rows:
        return [], "Bitget: tidak ada menit baru di jam pasar"
    chunks = to_chunks(key, "m1", rows, "fill")
    # H1 & D1: susun ulang dari 1 menit (FXCM + cadangan) untuk jam/hari yang berisi menit cadangan
    s0 = session_start(rows[0][0], tz)
    have = {r[0]: r for r in stored(key, "m1", s0, now + DAY)}
    for r in rows:
        if r[0] not in have or have[r[0]][6] != 0:
            have[r[0]] = r  # FXCM (src 0) yang sudah ada tidak ditimpa
    m1 = [have[t] for t in sorted(have) if t >= s0]
    h1 = [c for c in aggregate(m1, lambda t: t - t % 3600) if c[6] != 0]
    d1 = [c for c in aggregate(m1, lambda t: session_start(t, tz)) if c[6] != 0]
    chunks += to_chunks(key, "H1", h1, "merge") + to_chunks(key, "D1", d1, "merge")
    return chunks, "Bitget: %d menit (%s .. %s UTC), H1 %d, D1 %d" % (len(rows), iso(rows[0][0]), iso(rows[-1][0]), len(h1), len(d1))


# ---------- GitHub Issue ----------
def gh(method, path, body=None):
    token, repo = ENV.get("GITHUB_TOKEN"), ENV.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return None
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request("https://api.github.com/repos/%s%s" % (repo, path), data=data, method=method, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "User-Agent": "chart-data-fetch/1"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8") or "null")


def issue_sync(marker, want, title, body):
    """want=True: pastikan ada Issue terbuka bertanda `marker`; want=False: tutup semua yang terbuka."""
    tag = "<!-- chart-data-fetch:%s -->" % marker
    if KERING or not ENV.get("GITHUB_TOKEN"):
        if want:
            log("  [tanpa Issue] akan membuka: %s" % title)
        return
    try:
        open_ = [i for i in (gh("GET", "/issues?state=open&per_page=100") or [])
                 if "pull_request" not in i and tag.split(":")[0] in (i.get("body") or "")]
        mine = [i for i in open_ if tag in (i.get("body") or "")]
        if want and not mine:
            gh("POST", "/issues", {"title": title, "body": body + "\n\n" + tag})
            log("  Issue dibuka: %s" % title)
        if not want:
            for i in mine:
                gh("POST", "/issues/%d/comments" % i["number"], {"body": "Pulih otomatis %s UTC. Issue ditutup." % iso(now_s())})
                gh("PATCH", "/issues/%d" % i["number"], {"state": "closed"})
                log("  Issue ditutup: #%d" % i["number"])
    except Exception as e:
        log("  (Issue gagal diproses: %s)" % str(e)[:150])


def issue_close_prefix(prefix, keep_marker):
    """Tutup Issue terbuka yang bertanda prefix tapi bukan keep_marker (mis. pengingat demo tanggal lama)."""
    if KERING or not ENV.get("GITHUB_TOKEN"):
        return
    try:
        for i in gh("GET", "/issues?state=open&per_page=100") or []:
            b = i.get("body") or ""
            if "<!-- chart-data-fetch:%s" % prefix in b and "<!-- chart-data-fetch:%s -->" % keep_marker not in b:
                gh("PATCH", "/issues/%d" % i["number"], {"state": "closed"})
    except Exception as e:
        log("  (Issue gagal diproses: %s)" % str(e)[:150])


def run_url():
    if ENV.get("GITHUB_RUN_ID") and ENV.get("GITHUB_REPOSITORY"):
        return "https://github.com/%s/actions/runs/%s" % (ENV["GITHUB_REPOSITORY"], ENV["GITHUB_RUN_ID"])
    return "(dijalankan di luar GitHub)"


def demo_reminder():
    v = (ENV.get("FXCM_DEMO_DIBUAT") or "").strip()
    if not v:
        return
    try:
        made = dt.datetime.strptime(v, "%Y-%m-%d").date()
    except ValueError:
        log("  FXCM_DEMO_DIBUAT bukan format YYYY-MM-DD, pengingat dilewati")
        return
    days = (dt.datetime.utcnow().date() - made).days
    marker = "demo-%s" % v
    issue_close_prefix("demo-", marker)
    if days >= DEMO_REMIND_DAY:
        issue_sync(marker, True, "Pengingat: akun demo FXCM dibuat %s (%d hari lalu)" % (v, days),
                   "Akun demo FXCM biasanya kedaluwarsa sekitar 30 hari setelah dibuat.\n\n"
                   "Langkah (±3 menit):\n1. Daftar akun demo baru di situs FXCM.\n"
                   "2. Repo ini → Settings → Secrets and variables → Actions → ganti `FXCM_USER` dan `FXCM_PASSWORD`.\n"
                   "3. Tab **Variables** → ubah `FXCM_DEMO_DIBUAT` ke tanggal hari ini (YYYY-MM-DD).\n\n"
                   "Issue ini tertutup sendiri setelah tanggal diubah. Selama akun mati, chart tetap terisi cadangan Bitget.")


def token_reminder():
    """Tanggal habis token pemicu Cloudflare dikirim pemicunya sendiri (input token_habis); kosong = tidak diketahui."""
    v = (ENV.get("PEMICU_TOKEN_HABIS") or "").strip()
    if not v:
        return
    try:
        end = dt.datetime.strptime(v, "%Y-%m-%d").date()
    except ValueError:
        return
    left = (end - dt.datetime.utcnow().date()).days
    marker = "pemicu-%s" % v
    issue_close_prefix("pemicu-", marker)  # token sudah diperbarui -> pengingat lama ditutup
    if left <= TOKEN_REMIND_DAYS:
        issue_sync(marker, True, "Pengingat: token pemicu Cloudflare habis %s" % v,
                   "Token GitHub yang dipakai Cloudflare untuk menjalankan pengambil data tiap 10 menit habis **%s**.\n\n"
                   "Perbarui (±3 menit), login sebagai pemilik repo:\n"
                   "1. Buka https://github.com/settings/personal-access-tokens\n"
                   "2. Klik token `chart-app-pemicu` → **Regenerate token** → Expiration: tanggal 1 tahun ke depan → "
                   "**Regenerate token** → salin.\n"
                   "3. Di PowerShell, di folder proyek chart-app:\n"
                   "   `npx wrangler secret put GITHUB_DISPATCH_TOKEN --env production`\n"
                   "4. Tempel token saat diminta, tekan Enter. Jangan kirim token ke chat atau menyimpannya di file.\n\n"
                   "Issue ini tertutup sendiri paling lama 10 menit kemudian. Kalau terlanjur habis, jadwal GitHub tetap "
                   "jadi cadangan (bisa terlambat), data tidak hilang." % v)


def baru_saja_diambil(state, mine, now):
    """Run otomatis (pemicu Cloudflare atau jadwal GitHub) dilewati kalau FXCM baru dicoba: tidak menulis dua kali."""
    if ENV.get("PEMICU") != "cloudflare" and ENV.get("GITHUB_EVENT_NAME") != "schedule":
        return False  # run manual selalu jalan
    last = max([f.get("last_try") or 0 for f in state.get("feed", [])
                if f.get("source") == "fxcm" and f.get("symbol_key") in mine] or [0])
    return now - last / 1000.0 < MIN_GAP


def bitget_alerts():
    """Didahulukan sebelum FXCM (alert harga ditunggu). Gagal di sini tidak mengganggu yang lain."""
    try:
        bitget_candles.run_alerts(api, log, dry=KERING)
    except (Exception, SystemExit) as e:
        log("Alert Bitget dilewati: %s" % (str(e)[:150] if isinstance(e, SystemExit) else type(e).__name__))


def pasar_tutup(state, mine, now):
    """Akhir pekan aplikasi memicu run tiap 10 menit hanya untuk alert Bitget; FXCM tetap cukup sekali sejam."""
    if ENV.get("PEMICU") != "cloudflare":
        return False
    d = dt.datetime.utcfromtimestamp(now)
    if not (d.weekday() == 5 or (d.weekday() == 6 and d.hour < 21)):
        return False
    last = max([f.get("last_try") or 0 for f in state.get("feed", [])
                if f.get("source") == "fxcm" and f.get("symbol_key") in mine] or [0])
    return now - last / 1000.0 < 50 * 60


def bitget_crypto():
    """Terpisah dari FXCM: apa pun yang gagal di sini hanya dicatat; penolakan Bitget membuka Issue."""
    try:
        blocked = bitget_candles.run(api, log, dry=KERING)
    except (Exception, SystemExit) as e:
        log("Bitget dilewati: %s" % (str(e)[:150] if isinstance(e, SystemExit) else type(e).__name__))
        return
    if blocked is not None:
        issue_sync("bitget-ditolak", bool(blocked), "Bitget menolak pengambil data" + (" (%s)" % blocked if blocked else ""),
                   "Pengambilan candle Bitget berhenti sendiri dan dicoba lagi sesudah 1, 6, lalu 24 jam. Candle yang "
                   "tersimpan tidak hilang, FXCM tidak terpengaruh. Issue ini tertutup sendiri saat Bitget menjawab lagi.\n\nRun: %s" % run_url())


# ---------- utama ----------
def main():
    t0 = time.time()
    if not ENV.get("INGEST_URL") or len(ENV.get("INGEST_TOKEN", "")) < 32:
        raise SystemExit("INGEST_URL / INGEST_TOKEN belum diisi di GitHub Secrets")
    now = now_s()
    keys = ",".join(k for _, k, _ in SYMBOLS)
    state = api("GET", "/ingest/state?keys=" + urllib.parse.quote(keys, safe=","))
    state["backup"] = [tuple(x) for x in state.get("backup", [])]
    log("mulai %s UTC%s; potongan bercadangan: %d" % (iso(now), " [KERING]" if KERING else "", len(state["backup"])))
    mine = set(k for _, k, _ in SYMBOLS)
    token_reminder()
    bitget_alerts()  # sebelum pemeriksaan "baru saja diambil": aplikasi bisa memicu run tambahan saat harga dekat level alert
    if baru_saja_diambil(state, mine, now):
        log("dilewati: data baru saja diambil run lain")
        return
    if pasar_tutup(state, mine, now):
        log("pasar FXCM tutup: hanya alert Bitget")
        return
    prev_fails = max([f.get("fails") or 0 for f in state.get("feed", [])
                      if f.get("source") == "fxcm" and f.get("symbol_key") in mine] or [0])

    chunks, status = [], []
    fx, fx_err = None, None
    if ENV.get("PAKSA_CADANGAN") == "1":
        fx_err = FxcmError("server", "uji: FXCM dilewati (PAKSA_CADANGAN)")
    else:
        try:
            t1 = time.time()
            fx = fxcm_login()
            log("login FXCM ok (%.1f s)" % (time.time() - t1))
        except FxcmError as e:
            fx_err = e
            log("LOGIN FXCM GAGAL (%s): %s" % (e.kind, e))

    failed = []
    try:
        for inst, key, bsym in SYMBOLS:
            name = key.split(":")[-1]
            err = fx_err
            if fx is not None:
                try:
                    ch, info = fxcm_symbol(fx, inst, key, state, now)
                    chunks += ch
                    status.append({"key": key, "source": "fxcm", "ok": True, "message": None})
                    log("%s FXCM: %s" % (name, info))
                    continue
                except FxcmError as e:
                    err = e
                    log("%s FXCM gagal: %s" % (name, e))
            failed.append((name, err))
            status.append({"key": key, "source": "fxcm", "ok": False, "message": ("%s: %s" % (err.kind, err))[:280]})
            if bsym is None:
                log("%s: tidak ada cadangan, menunggu FXCM pulih" % name)
                continue
            try:
                ch, info = backup_symbol(key, bsym, state, now)
                chunks += ch
                status.append({"key": key, "source": "bitget", "ok": True, "message": info[:280]})
                log("%s cadangan %s" % (name, info))
            except Exception as e:
                status.append({"key": key, "source": "bitget", "ok": False, "message": str(e)[:280]})
                log("%s cadangan GAGAL: %s" % (name, e))
    finally:
        if fx is not None:
            try:
                fx.logout()
            except Exception:
                pass

    # buang 1 menit > 6 bulan: cukup di jam pertama tiap hari UTC (hemat baris dibaca D1)
    prune = period_start("m1", now - M1_KEEP) if now % DAY < 3600 else None
    send(chunks, status, prune)
    log("terkirim: %d potongan (%.0f s)" % (len(chunks), time.time() - t0))

    # ---------- peringatan ----------
    login_bad = fx_err is not None and fx_err.kind == "login"
    fails_now = prev_fails + 1 if failed else 0
    uji = " [UJI]" if ENV.get("UJI_PASSWORD_SALAH") == "1" or ENV.get("PAKSA_CADANGAN") == "1" else ""
    issue_sync("fxcm-login", login_bad, "Akun FXCM kedaluwarsa / password salah" + uji,
               "Login FXCM ditolak: `%s`\n\nSelama ini chart diisi cadangan Bitget (bertanda), tidak ada candle hilang.\n\n"
               "Perbaikan (±3 menit):\n1. Daftar akun demo FXCM baru (atau cek password).\n"
               "2. Repo ini → Settings → Secrets and variables → Actions → ganti `FXCM_USER` dan `FXCM_PASSWORD`.\n"
               "3. Variables → `FXCM_DEMO_DIBUAT` = tanggal hari ini.\n\n"
               "Run berikutnya mengambil ulang semua yang tertinggal dan mengganti cadangan. Issue ini tertutup sendiri.\n\nRun: %s"
               % (str(fx_err)[:200] if login_bad else "", run_url()))
    server_bad = bool(failed) and not login_bad and fails_now >= FAILS_ISSUE
    issue_sync("fxcm-gagal", server_bad, "FXCM gagal %d kali berturut-turut%s" % (fails_now, uji),
               "Pengambilan FXCM gagal (bukan masalah password):\n\n%s\n\nChart diisi cadangan Bitget. "
               "Biasanya gangguan server FXCM dan pulih sendiri; Issue ini tertutup sendiri setelah FXCM jalan lagi.\n\nRun: %s"
               % ("\n".join("- %s: %s" % (n, str(e)[:200]) for n, e in failed), run_url()))
    demo_reminder()
    bitget_crypto()
    # Run tetap "berhasil" walau FXCM gagal: peringatan lewat Issue (satu email), bukan email setiap 10 menit.
    log("selesai (%.0f s)" % (time.time() - t0))


if __name__ == "__main__":
    main()
