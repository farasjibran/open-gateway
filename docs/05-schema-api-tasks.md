# 05 — Skema Database, Redis Keys, API Contract & Background Tasks

Dokumen ini merangkum seluruh kontrak teknis yang siap diimplementasikan ke stack apa pun (Django, FastAPI, Go, Node/TypeScript, dll).

---

## 1. Skema Database (SQL / ORM-Agnostic)

### 1.1. `gateway_api_key` `[Rancangan Baru — adaptasi PersonalAccessToken]`
Kredensial klien untuk memanggil `POST /api/v1/messages`.

| Kolom | Tipe | Constraint / Index | Keterangan |
|---|---|---|---|
| `id` | `UUID` | PK | |
| `name` | `VARCHAR(120)` | NOT NULL | Nama deskriptif (mis. `"Laptop Jibran"`, `"CI Bot"`) |
| `owner_email` | `VARCHAR(254)` | DEFAULT `""`, INDEX | Email/identitas pemilik key (untuk audit & analisis) |
| `token_prefix` | `VARCHAR(16)` | NOT NULL | Prefix aman untuk display (mis. `"gw_a1b2c3..."`) |
| `token_hash` | `CHAR(64)` | UNIQUE, NOT NULL | `sha256(raw_key)` — raw key tidak pernah disimpan |
| `is_active` | `BOOLEAN` | DEFAULT `true`, INDEX | Status aktif |
| `expires_at` | `TIMESTAMPTZ` | NULL | Opsional masa berlaku |
| `revoked_at` | `TIMESTAMPTZ` | NULL | Waktu dicabut |
| `last_used_at` | `TIMESTAMPTZ` | NULL | Diperbarui throttled (maks 1x per 5 menit) |
| `created_at` | `TIMESTAMPTZ` | NOT NULL | |

---

### 1.2. `claude_account` `[Rancangan Baru — menggantikan ENV statis acuan]`
Pool akun Claude upstream (mendukung multiple account: OAuth subscription & API Key).

| Kolom | Tipe | Constraint / Index | Keterangan |
|---|---|---|---|
| `id` | `UUID` | PK | |
| `name` | `VARCHAR(150)` | NOT NULL | Label akun / email langganan (mis. `"pro-1@company.com"`) |
| `auth_type` | `VARCHAR(16)` | NOT NULL | `"oauth"` (`sk-ant-oat...`) atau `"api_key"` (`sk-ant-api...`) |
| `encrypted_token` | `TEXT` | NOT NULL | Token mentah terenkripsi (AES-256-GCM / Fernet) |
| `token_fingerprint` | `CHAR(16)` | UNIQUE, NOT NULL | `sha256(raw_token)[:16]` — kunci korelasi Redis & audit |
| `token_label` | `VARCHAR(32)` | NOT NULL | `<12 char awal>…<4 char akhir>` — aman ditampilkan |
| `priority` | `INTEGER` | DEFAULT `100`, INDEX | Urutan prioritas (lebih kecil = lebih dulu pada `priority_failover`) |
| `weight` | `INTEGER` | DEFAULT `1`, CHECK `>= 1` | Bobot distribusi (untuk varian weighted round robin) |
| `is_active` | `BOOLEAN` | DEFAULT `true`, INDEX | False = dikecualikan dari routing pool |
| `notes` | `TEXT` | DEFAULT `""` | Catatan opsional (plan tier, tanggal billing, dll) |
| `created_at` | `TIMESTAMPTZ` | NOT NULL | |
| `updated_at` | `TIMESTAMPTZ` | NOT NULL | |

---

### 1.3. `gateway_routing_config` `[Rancangan Baru]`
Konfigurasi singleton strategi pembagian kuota yang sedang aktif.

| Kolom | Tipe | Constraint / Index | Keterangan |
|---|---|---|---|
| `id` | `SMALLINT` | PK, DEFAULT `1` | Singleton row (`id = 1`) |
| `strategy` | `VARCHAR(32)` | DEFAULT `"priority_failover"` | Pilihan: `"priority_failover"`, `"round_robin"`, `"weighted_round_robin"`, `"least_utilization"` |
| `updated_at` | `TIMESTAMPTZ` | NOT NULL | |

---

### 1.4. `llm_proxy_call` `[Existing — disederhanakan tanpa kolom billing/payload]`
Audit metadata 1 baris per panggilan `/api/v1/messages`.

| Kolom | Tipe | Constraint / Index | Keterangan |
|---|---|---|---|
| `id` | `UUID` | PK | |
| `client_key_id` | `UUID` | FK → `gateway_api_key` (`SET NULL`), NULL | Key klien pemanggil |
| `client_label` | `VARCHAR(254)` | DEFAULT `""` | Snapshot `owner_email` / `name` saat call (anti-hilang) |
| `account_id` | `UUID` | FK → `claude_account` (`SET NULL`), NULL | `[Rancangan Baru]` Akun yang melayani |
| `token_fingerprint` | `CHAR(16)` | DEFAULT `""`, INDEX | `sha256(raw_token)[:16]` |
| `token_label` | `VARCHAR(32)` | DEFAULT `""` | Label aman `<head>…<tail>` |
| `endpoint` | `VARCHAR(20)` | DEFAULT `"messages"` | `"messages"` / `"count_tokens"` |
| `model` | `VARCHAR(100)` | DEFAULT `""`, INDEX | Model Anthropic yang diminta |
| `effort` | `VARCHAR(16)` | DEFAULT `""`, INDEX | Level reasoning effort (`low`/`medium`/`high`/`xhigh`/`max`/`""`) |
| `stream` | `BOOLEAN` | DEFAULT `false` | Apakah request streaming SSE |
| `input_tokens` | `INTEGER` | NULL | Token input dari response/SSE |
| `output_tokens` | `INTEGER` | NULL | Token output dari response/SSE |
| `status_code` | `INTEGER` | DEFAULT `0` | HTTP status upstream / gateway |
| `duration_ms` | `INTEGER` | DEFAULT `0` | Total durasi call (ms) |
| `error` | `VARCHAR(255)` | DEFAULT `""` | Ringkasan error jika non-2xx |
| `created_at` | `TIMESTAMPTZ` | NOT NULL, INDEX | Waktu call |

**Composite Indexes (disalin dari `app/llm_proxy/models/llm_proxy_call.py:160-165`):**
- `(-created_at)`
- `(client_key_id, -created_at)`
- `(model, -created_at)`
- `(effort, -created_at)` *(tambahan untuk filter/breakdown effort)*
- `(token_fingerprint, -created_at)`

---

### 1.5. `token_snapshot` `[Existing]`
Riwayat time-series kondisi tiap akun untuk grafik Tren Utilisasi Limit.

| Kolom | Tipe | Constraint / Index | Keterangan |
|---|---|---|---|
| `id` | `UUID` | PK | |
| `captured_at` | `TIMESTAMPTZ` | NOT NULL, INDEX | Timestamp batch snapshot |
| `token_fingerprint` | `CHAR(16)` | NOT NULL, INDEX | |
| `token_label` | `VARCHAR(32)` | DEFAULT `""` | |
| `token_email` | `VARCHAR(254)` | DEFAULT `""` | Nama/email akun |
| `calls` | `INTEGER` | DEFAULT `0` | Kumulatif all-time saat snapshot |
| `input_tokens` | `BIGINT` | DEFAULT `0` | Kumulatif all-time |
| `output_tokens` | `BIGINT` | DEFAULT `0` | Kumulatif all-time |
| `errors` | `INTEGER` | DEFAULT `0` | Kumulatif all-time |
| `last_used` | `TIMESTAMPTZ` | NULL | |
| `is_cooling` | `BOOLEAN` | DEFAULT `false` | Status cooldown live Redis saat snapshot |
| `cooldown_until` | `TIMESTAMPTZ` | NULL | |
| `switched_at` | `TIMESTAMPTZ` | NULL | |
| `limit_5h_usage_pct` | `DOUBLE PRECISION` | NULL | `0.0 .. 100.0` |
| `limit_5h_reset` | `TIMESTAMPTZ` | NULL | |
| `limit_5h_status` | `VARCHAR(32)` | DEFAULT `""` | |
| `limit_weekly_usage_pct` | `DOUBLE PRECISION` | NULL | `0.0 .. 100.0` |
| `limit_weekly_reset` | `TIMESTAMPTZ` | NULL | |
| `limit_weekly_status` | `VARCHAR(32)` | DEFAULT `""` | |

**Composite Indexes:** `(token_fingerprint, -captured_at)`, `(-captured_at)`.

---

## 2. Skema Redis Keys & TTL

| Key Pattern | Value | TTL | Status | Fungsi |
|---|---|---|---|---|
| `gw:key:<token_hash>` | Serialized `gateway_api_key` | `60s` | `[Existing]` | Cache auth klien di hot path |
| `gw:key_tomb:<token_hash>` | `1` | `60s` | `[Existing]` | Tombstone anti stale-write saat revoke key |
| `gw:key_touch:<token_hash>` | `1` | `300s` | `[Existing]` | Throttle update `last_used_at` (maks 1x/5m) |
| `llm_proxy:cooldown:<fp>` | Float epoch berakhir | `10s .. 24h` (hint) atau `300..900s` (acak) | `[Existing]` | Penanda akun sedang cooldown |
| `llm_proxy:switched_at:<fp>` | Float epoch switch terakhir | `8 hari` | `[Existing]` | Kolom "Switch Terakhir" di Analisis |
| `llm_proxy:ratelimit:<fp>` | JSON `{captured_at, 5h, weekly}` | `8 hari` | `[Existing]` | Snapshot live unified rate-limit |
| `gw:rr:cursor` | Integer counter (`INCR`) | *(no TTL)* | `[Baru]` | Cursor atomik untuk Round Robin |
| `gw:routing:config` | JSON `{strategy}` | `60s` | `[Baru]` | Cache strategi routing aktif |

---

## 3. Kontrak API Endpoints

### 3.1. Proxy Endpoints (Klien Claude Code / SDK)
| Method | Endpoint | Auth | Response |
|---|---|---|---|
| `POST` | `/api/v1/messages` | `Bearer` / `x-api-key` | JSON atau `text/event-stream` (Anthropic-compatible) |
| `GET` | `/api/v1/messages/health` | Publik | `{"ok": true, "service": "claude-gateway", "configured": bool, "accounts": int, "time": iso}` |

### 3.2. Admin API — Manajemen Akun Claude & Routing `[Rancangan Baru]`
| Method | Endpoint | Fungsi |
|---|---|---|
| `GET` | `/admin/api/accounts/` | Daftar semua akun (tanpa token mentah; sertakan status live Redis: cooldown, limit 5h/7d) |
| `POST` | `/admin/api/accounts/` | Tambah akun baru (`name`, `raw_token`, `priority`, `weight`, `is_active`, `notes`, opsional `test_on_save`) |
| `PATCH` | `/admin/api/accounts/{id}/` | Edit `name`, `priority`, `weight`, `is_active`, `notes`, atau rotasi `raw_token` |
| `DELETE` | `/admin/api/accounts/{id}/` | Hapus akun + invalidasi cache pool |
| `POST` | `/admin/api/accounts/{id}/probe/` | Test & refresh limit 1 akun on-demand (Haiku `max_tokens: 1`) |
| `POST` | `/admin/api/accounts/{id}/clear-cooldown/` | Reset cooldown manual untuk 1 akun |
| `GET` / `PATCH` | `/admin/api/routing/` | Lihat / ubah strategi pembagian kuota aktif (`priority_failover`, `round_robin`, `weighted_round_robin`, `least_utilization`) |

### 3.3. Admin API — Manajemen Client API Key `[Rancangan Baru]`
| Method | Endpoint | Fungsi |
|---|---|---|
| `GET` | `/admin/api/client-keys/` | Daftar API key klien (`id`, `name`, `owner_email`, `token_prefix`, `is_active`, `last_used_at`, `expires_at`) |
| `POST` | `/admin/api/client-keys/` | Buat key baru → kembalikan `raw_key` **hanya sekali** di response ini |
| `POST` | `/admin/api/client-keys/{id}/revoke/` | Cabut key → pasang tombstone + hapus cache Redis |

### 3.4. Admin API / Views — Riwayat Call & Analisis `[Existing]`
| Method | Endpoint | Fungsi |
|---|---|---|
| `GET` | `/admin/api/calls/` | Daftar paginated `llm_proxy_call` (filter: `client`, `model`, `effort`, `token`, `status`, `q`, `date_from`, `date_to`, `page`) |
| `GET` | `/admin/api/calls/{id}/` | Detail 1 call |
| `GET` | `/admin/api/analysis/` | Agregat dashboard (`totals`, `per_account`, `per_model`, `per_effort`, `per_client`; params: `days`, `date_end`, `client`, `model`, `effort`, `token`) |
| `GET` | `/admin/api/analysis/trend-daily/` | Tren harian (calls & output_tokens) |
| `GET` | `/admin/api/analysis/trend-hourly/` | Tren per jam (maks 7 hari) |
| `GET` | `/admin/api/analysis/token-timeline/` | Timeline switch akun (maks 500 titik terakhir) |
| `GET` | `/admin/api/analysis/limit-trend/` | Tren utilisasi limit 5h & 7d dari `token_snapshot` |
| `POST` | `/admin/api/analysis/probe-limits/` | Force active probe semua akun aktif + snapshot ke DB |

---

## 4. Jadwal Background Tasks `[Existing]`

| Task | Trigger / Jadwal | Deskripsi |
|---|---|---|
| `record_call` | Event-driven (setiap selesai proxy call) | Tulis 1 baris `llm_proxy_call` secara async; fallback sinkron jika broker down |
| `snapshot_tokens` | Cron `*/5 * * * *` (tiap 5 menit) | Materialisasi keadaan seluruh akun (beban + Redis cooldown/limit) ke `token_snapshot` |
| `probe_tokens` | Cron `*/15 * * * *` (tiap 15 menit) | Active probe (`only_missing=True`, Haiku `max_tokens: 1`) untuk akun yang snapshot Redis-nya kosong / sudah melewati waktu `reset` |
| `purge_snapshots` | Cron `30 1 * * *` (harian 01:30) | Hapus `token_snapshot` lebih tua dari `LLM_PROXY_SNAPSHOT_RETENTION_DAYS` (default 14 hari). `llm_proxy_call` tidak dihapus |
