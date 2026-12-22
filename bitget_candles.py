# Candle Bitget (1 jam & harian) untuk simbol crypto yang disimpan aplikasi. Dijalankan fetch.py sesudah FXCM.
#
# Daftar simbol dan posisi terakhir dipegang aplikasi (GET /api/ingest/crypto), jadi simbol baru ikut otomatis.
#   state 'live': sejarah lengkap -> hanya candle baru yang sudah tutup.
#   state 'fill': simbol baru -> sejarah diisi mundur, beberapa halaman per run.
# Pelan: paling banyak BUDGET permintaan per run, 1 per detik (batas Bitget 20 per detik). Bitget menolak
# (403/418/429/451) -> langsung berhenti; aplikasi menunda SEMUA simbol Bitget 1, 6, lalu 24 jam.
# Log repo ini publik: nama simbol tidak dicetak.

import json, time, urllib.request, urllib.error, urllib.parse

DAY = 86400
SEC = {"H1": 3600, "D1": DAY}
BUDGET = 30
PAUSE = 1.0
PAGES = 5            # halaman per kiriman (maks 1.000 candle)
ROWS = 200
BLOCKED = (403, 418, 429, 451)
EMPTY = "jawaban kosong"


class Blocked(Exception):
    pass


class Failed(Exception):
    pass


def iso_h(t):
    return time.strftime("%Y-%m-%dT%H", time.gmtime(t))


def fetch_page(key, tf, end):
    """Satu halaman (<= 200 candle) dengan waktu buka < end, urut waktu. Harga apa adanya."""
    _, market, symbol = key.split(":")
    q = {"symbol": symbol, "limit": ROWS, "endTime": end * 1000,
         "granularity": ("1h" if market == "spot" else "1H") if tf == "H1" else "1Dutc"}
    if market == "perp":
        q["productType"] = "USDT-FUTURES"
    url = "https://api.bitget.com/api/v2/%s/market/history-candles?%s" % (
        "spot" if market == "spot" else "mix", urllib.parse.urlencode(q))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "chart-data-fetch/1"}), timeout=20) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in BLOCKED:
            raise Blocked("HTTP %d" % e.code)
        raise Failed("HTTP %d" % e.code)
    except Exception as e:
        raise Failed(type(e).__name__)
    if body.get("code") != "00000":
        raise Failed("bitget %s" % str(body.get("code"))[:20])
    rows = {}
    for c in body.get("data") or []:
        r = [int(c[0]) // 1000] + [float(x) for x in c[1:6]]
        if r[0] < end and r[3] > 0 and r[2] >= r[3]:
            rows[r[0]] = r
    return [rows[t] for t in sorted(rows)]


def confirmed(job, odd=False):
    """Bitget kadang menjawab kosong di tengah sejarah -> baru dipercaya sesudah berulang di run terpisah."""
    return (job.get("message") or "").startswith(EMPTY) and job["fails"] >= (8 if odd else 3)


def step(job, now, page, pages):
    """Satu kiriman. Aturan SAMA dengan stepRest di worker/src/crypto.ts aplikasi."""
    sec, tf = SEC[job["tf"]], job["tf"]
    closed = (now - 120) // sec * sec
    tail = job["tail"] or closed
    cursor = job["cursor"] or tail
    state, rows = job["state"], []

    def out(wait):
        return {"rows": rows, "state": state, "cursor": cursor, "tail": tail, "wait": wait}

    for i in range(pages):
        if state == "fill":
            got = page(job["symbol_key"], tf, cursor)
            if not got:
                if i > 0:
                    break  # simpan kemajuan dulu; kosongnya dibuktikan di langkah berikutnya
                odd = tf == "H1" and job.get("d1") is not None and cursor > job["d1"] + DAY
                if cursor == tail or not confirmed(job, odd):
                    raise Failed("%s sebelum %s" % (EMPTY, iso_h(cursor)))
                state = "live"
                continue
            rows += got
            cursor = got[0][0]
        else:
            if tail >= closed:
                break
            end = min(closed, tail + ROWS * sec)
            got = [r for r in page(job["symbol_key"], tf, end) if r[0] >= tail]
            if not got:
                if i > 0:
                    break
                if not confirmed(job):
                    raise Failed("%s sejak %s" % (EMPTY, iso_h(tail)))
                tail = end  # Bitget memang tidak punya candle di rentang ini (celah)
                continue
            rows += got
            tail = got[-1][0] + sec
            if tail < end:
                return out(300)  # candle terbaru belum ada -> run berikutnya
    return out(max(60, closed + sec + 120 - now) if state == "live" and tail >= closed else 0)


def run(api, log, dry=False, page=fetch_page, clock=time.time, sleep=time.sleep):
    """api = fungsi api() dari fetch.py. Pesan kalau Bitget menolak, "" kalau Bitget menjawab, None kalau tidak ada permintaan."""
    jobs = api("GET", "/ingest/crypto").get("jobs", [])
    used, stat = [0], {"candle": 0, "gagal": 0, "selesai": 0}

    def counted(key, tf, end):
        if used[0]:
            sleep(PAUSE)
        used[0] += 1
        return page(key, tf, end)

    blocked = None
    for job in jobs:
        ref = {"key": job["symbol_key"], "tf": job["tf"]}
        try:
            while used[0] < BUDGET:
                was = job["state"]
                s = step(job, int(clock()), counted, min(PAGES, BUDGET - used[0]))
                prev = {k: job[k] for k in ("state", "cursor", "tail")}
                if not dry:
                    api("POST", "/ingest/crypto", dict(ref, prev=prev, **s))
                stat["candle"] += len(s["rows"])
                stat["selesai"] += was == "fill" and s["state"] == "live"
                if dry or s["wait"] or not s["rows"]:
                    break
                job.update(state=s["state"], cursor=s["cursor"], tail=s["tail"], fails=0, message=None)
        except Blocked as e:
            blocked = str(e)
            if not dry:
                api("POST", "/ingest/crypto", dict(ref, error=blocked, blocked=True))
            break
        except Failed as e:
            stat["gagal"] += 1
            if not dry:
                api("POST", "/ingest/crypto", dict(ref, error=str(e)))
        if used[0] >= BUDGET:
            break
    log("Bitget: %d pekerjaan, %d permintaan, %d candle, %d sejarah selesai, %d ditunda%s" % (
        len(jobs), used[0], stat["candle"], stat["selesai"], stat["gagal"], (", DITOLAK " + blocked) if blocked else ""))
    return blocked or ("" if stat["candle"] else None)
