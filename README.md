# chart-data-fetch

Pengambil data terjadwal untuk aplikasi chart pribadi. Repo ini hanya berisi script; tidak ada data, kode aplikasi,
atau rahasia. Semua rahasia disimpan di GitHub Secrets.

- `fetch.py`: tiap ±10 menit mengambil candle FXCM (XAU/USD, XAG/USD, SPX500, NAS100, US30, US2000, harga Bid) dan mengirimnya ke
  aplikasi. Kalau FXCM gagal, candle diisi sementara dari Bitget perp (bertanda "cadangan") dan otomatis diganti
  FXCM begitu FXCM jalan lagi. Harga tidak pernah diubah.
- `bitget_candles.py`: di run yang sama, candle Bitget 1 jam & harian untuk simbol yang diminta aplikasi (paling banyak
  30 permintaan per run). Bitget menolak = berhenti sendiri + Issue.
- `.github/workflows/ambil.yml`: jadwal (Senin–Jumat tiap 10 menit, akhir pekan tiap jam) + tombol uji.
- `.github/workflows/keepalive.yml`: commit kecil bulanan supaya GitHub tidak mematikan jadwal.

Peringatan dikirim sebagai GitHub Issue: FXCM gagal 3× berturut-turut, login FXCM ditolak, dan pengingat akun
demo (hari ke-25 sejak `FXCM_DEMO_DIBUAT`). Issue tertutup sendiri saat pulih.
