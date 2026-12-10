# 04 — Tracking Riwayat Call, Dashboard Analisis, Limit Probe & Snapshot

Dokumen ini mengekspor alur lengkap observabilitas dari `app/llm_proxy/services/monitor.py`, `app/llm_proxy/views/monitor.py`, `app/llm_proxy/services/limit_probe.py`, dan `app/llm_proxy/tasks/`.

---

## 1. Tracking Riwayat Call (`llm_proxy_call`) `[Existing]`

### 1.1. Penulisan Audit Async (Hot Path)
Setiap panggilan ke `POST /api/v1/messages` (sukses maupun error setelah auth) mencatat 1 baris audit (`views.py:428-471`, `tasks/audit.py`):
1. Sebelum enqueue, `served_token` dikonversi ke `token_fingerprint` (`sha256[:16]`) dan `token_label` (`head…tail`) — **token mentah tidak pernah lewat message broker**.
2. Payload dikirim ke worker async (`record_llm_proxy_call_task.delay(**payload)`).
3. Jika broker down → **fallback tulis sinkron** ke DB agar audit tidak hilang.
4. Di dalam `record_call()`, kegagalan DB ditangkap dan di-log warning (best-effort, tidak pernah crash request).

### 1.2. Data yang Direkam per Call
- **Identitas pemanggil**: `client_key_id` (FK ke `gateway_api_key`), `client_name` / `user_email` (snapshot string agar riwayat tidak hilang walau key/user dihapus).
- **Identitas akun upstream**: `token_fingerprint`, `token_label`, *(opsional `[Rancangan Baru]`: `account_id` FK `SET_NULL` ke `claude_account`)*.
- **Konteks request**: `endpoint` (`messages`), `stream` (bool), `model` (string, mis. `claude-sonnet-4-6`), `effort` (string lowercase max 16 char, mis. `high`, `max`, atau `""`).
- **Metrik hasil**: `input_tokens`, `output_tokens`, `status_code` (HTTP status upstream atau gateway), `duration_ms`, `error` (string ringkas max 255 char, mis. `"HTTP 429 (semua 3 token gagal)"`), `created_at`.
- **TIDAK disimpan**: `request_body`, `response_text`, `response_tool_uses` (mencegah tabel membengkak puluhan GB).

### 1.3. Halaman UI Riwayat Call (`monitor.py:448-518`, `views/monitor.py:89-131`)
- **Pagination**: 25 baris per halaman, urut terbaru (`-created_at`).
- **Filter yang tersedia**:
  - `client` / `dev` (dropdown client/user)
  - `model` (dropdown / icontains)
  - `effort` (`[Rancangan Baru]` dropdown `low`, `medium`, `high`, `xhigh`, `max`, atau kosong/default)
  - `token` / `account` (dropdown berdasarkan `token_fingerprint`, menampilkan nama akun / label)
  - `status` (`ok` = `200..299`, `error` = selain `2xx`)
  - `q` (pencarian teks di kolom `error`, mis. `HTTP 429`)
  - `date_from` & `date_to` (rentang tanggal inklusif)
- **Kolom tabel**: Waktu, Client/User, Model, Effort, Akun/Token, Stream, In Tokens, Out Tokens, Status (badge hijau/merah), Durasi (ms).
- **Detail Modal**: klik baris membuka detail lengkap 1 call (metadata, timestamp, client key prefix, akun upstream, durasi, token in/out/total, pesan error lengkap).

---

## 2. Dashboard Analisis (`monitor.py:521-847`, `views/monitor.py:134-271`) `[Existing]`

### 2.1. Filter Global & Resolusi Periode
- **Rentang hari (`days`)**: opsi tetap `1`, `7`, `14`, `30` (default), `90` hari.
- **Tanggal acuan (`date_end`)**: default hari ini; rentang dihitung inklusif dari awal hari `date_end - (days - 1)` sampai eksklusif awal hari `date_end + 1`.
- **Filter opsional**: `client/dev`, `model`, `effort` (`[Rancangan Baru]`), `token/account`.
- **Lazy-loading section chart**: halaman utama (shell) hanya memuat stat tiles + tabel agregat utama agar render cepat; 4 chart berat di-load terpisah secara paralel (`?section=trend_daily|trend_hourly|token_timeline|limit_trend`).

### 2.2. Stat Tiles (Ringkasan Periode)
1. **Total Call** (`Count("id")`)
2. **Client / User Aktif** (`Count(distinct)`)
3. **Total Input Tokens** (`Sum("input_tokens")`)
4. **Total Output Tokens** (`Sum("output_tokens")`)
5. **Total Akun Aktif di Pool**

### 2.3. Tabel Agregat
1. **Per Akun / Token (Pool Gateway)** — mencakup akun aktif yang **0 call (idle)** agar admin tetap melihat status kesehatannya:
   - Kolom: Nama Akun + `token_label`, Calls, Input/Output Tokens, Error Count & Error Rate (`%`), Last Used, **Status Limit & Cooldown**, **Limit 5 Jam** (`usage_pct`, `remaining_pct`, waktu reset), **Limit Mingguan** (`usage_pct`, `remaining_pct`, waktu reset), **Switch Terakhir** (`switched_at`).
   - **Sumber data limit**: baca live dari Redis (`llm_proxy:ratelimit:<fp>`). Jika Redis kosong (mis. pasca flush/restart), fallback *display-only* ke baris terbaru `token_snapshot` di DB (ditandai `stale: true`) supaya tabel tidak blank. Status cooldown selalu live dari Redis.
   - **Derivasi badge Status (`_derive_limit_status`, `monitor.py:201-248`)** — mengabaikan window yang `reset <= now` (sudah rollover):
     1. `limit` (merah) — jika salah satu window aktif berstatus `rejected` atau `usage_pct >= 100`.
     2. `hampir limit` (kuning) — jika salah satu window aktif berstatus `allowed_warning` atau `usage_pct >= 90`.
     3. `sehat` (hijau) — selain itu.
     4. *(kosong / `—`)* — jika akun API-key biasa tanpa header unified.
   - **Tombol "Cek Limit Sekarang"**: `POST /analysis/probe-limits/` → memicu active probe force-refresh semua akun (`only_missing=False`, timeout 15s) lalu langsung snapshot ke DB dan render ulang tabel.
2. **Per Model**: `model`, Calls, Input Tokens, Output Tokens (urut `-calls`).
3. **Per Effort** `[Rancangan Baru]`: `effort` (atau `"default"` jika kosong), Calls, Input Tokens, Output Tokens — melengkapi tracking model & effort yang diminta.
4. **Per Client / User**: top 15 pemanggil berdasarkan Calls, Input Tokens, Output Tokens.

### 2.4. Empat Chart Analisis (Lazy-Loaded)
1. **Tren Harian (`trend_daily`)**:
   - Bucket per tanggal (`TruncDate`), gap-fill tanggal kosong dengan `0`.
   - Series: jumlah `calls` dan `output_tokens`.
2. **Tren Per Jam (`trend_hourly`)**:
   - Hanya dijalankan jika `days <= 7` (`MAX_HOURLY_DAYS = 7`, maks 168 titik); jika `> 7` hari, balas notice `"too_wide"` tanpa query DB.
   - Bucket per jam (`TruncHour`), gap-fill jam kosong dengan `0`.
3. **Timeline Switch Akun/Token (`token_timeline`)**:
   - Scatter/lane plot: sumbu X = waktu call, sumbu Y = lane per akun (warna HSL deterministik: `hue = (idx * 137) % 360`).
   - Dibatasi 500 call terakhir (`TIMELINE_CAP = 500`) diurutkan kronologis lama → baru. Perpindahan lane memperlihatkan pola failover / round-robin secara visual.
4. **Tren Utilisasi Limit (`limit_trend`)**:
   - Sumber: tabel `token_snapshot` (bukan `llm_proxy_call`).
   - Bucket adaptif: per jam jika `days <= 7`, per hari jika `> 7`, mengambil nilai puncak (`Max`) dari `limit_5h_usage_pct` dan `limit_weekly_usage_pct` per akun.

---

## 3. Active Limit Probe (`limit_probe.py` & `tasks/probe.py`) `[Existing]`

Akun cadangan yang sedang idle tidak menerima traffic, sehingga snapshot limit `5h`/`7d` di Redis-nya bisa kosong atau kedaluwarsa (melewati waktu `reset`).

### Cara Kerja `probe_pool_limits(only_missing, timeout)`
1. Payload minimal (hemat kuota):
   ```json
   {
     "model": "claude-haiku-4-5",
     "max_tokens": 1,
     "messages": [{"role": "user", "content": "."}]
   }
   ```
2. **Kenapa wajib Haiku (`limit_probe.py:30-40`)**:
   - Token OAuth subscription (`sk-ant-oat...`) yang dipanggil di luar Claude Code CLI memakai Opus/Sonnet dapat dibalas `429 rate_limit_error` **tanpa** header `anthropic-ratelimit-unified-*`.
   - Memakai Haiku (`claude-haiku-4-5`) mengembalikan `200 OK` lengkap dengan header limit, dan karena limit `5h`/`7d` berlaku per akun (bukan per model), angkanya akurat untuk seluruh model.
3. **Dua Mode**:
   - **Periodik (tiap 15 menit via worker)**: `only_missing=True` → hanya mem-probe akun yang snapshot Redis-nya **kosong** ATAU memiliki window dengan `reset <= now` (sudah kedaluwarsa). Akun yang masih segar di-skip untuk menghemat kuota.
   - **Manual (tombol "Cek Limit Sekarang")**: `only_missing=False` → force-refresh semua akun aktif.
4. Best-effort per akun: kegagalan 1 akun dihitung `failed` dan tidak menghentikan probe akun lainnya.

---

## 4. Token Snapshot Time-Series & Purge (`tasks/snapshot.py` & `tasks/purge.py`) `[Existing]`

- **Snapshot Periodik (`snapshot_tokens`, tiap 5 menit + saat load halaman Analisis)**:
  - Mengagregasi beban all-time per `token_fingerprint` dari `llm_proxy_call`, menggabungkannya dengan akun aktif yang 0-call, lalu me-materialize status live Redis (`is_cooling`, `cooldown_until`, `switched_at`, `limit_5h_*`, `limit_weekly_*`) ke tabel `token_snapshot` dalam 1 `bulk_create` dengan timestamp `captured_at` yang sama.
  - Tidak pernah memakai fallback DB saat membuat snapshot agar data time-series tidak menjadi garis datar palsu.
- **Purge Harian (`purge`, pukul 01:30 setiap hari)**:
  - Menghapus baris `token_snapshot` yang lebih tua dari `LLM_PROXY_SNAPSHOT_RETENTION_DAYS` (default **14 hari**).
  - Tabel `llm_proxy_call` **tidak di-purge** karena hanya berisi metadata ringan dan menjadi sumber utama laporan & analisis jangka panjang.
