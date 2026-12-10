# 01 — Arsitektur & Prinsip Desain

## 1. Gambaran Umum

**Claude Gateway** adalah reverse proxy Anthropic-compatible (`POST /v1/messages`) yang duduk di antara klien (misalnya Claude Code CLI, SDK, atau aplikasi internal) dan `https://api.anthropic.com`.

Tujuan utamanya:
1. **Sentralisasi kredensial** — Klien hanya memegang API Key/PAT gateway; token Anthropic asli (API key `sk-ant-api...` maupun OAuth subscription `sk-ant-oat...`) tidak pernah keluar dari server.
2. **Multi-account pooling & routing** — Mendistribusikan beban ke beberapa akun Claude sesuai strategi pembagian kuota (Priority Failover, Round Robin, Least-Utilization) dan otomatis failover saat satu akun kena limit/error.
3. **Observabilitas** — Mencatat riwayat panggilan (metadata, token input/output, `model`, `effort`, status, durasi), memantau sisa kuota window `5h` & `7d` tiap akun, serta menyajikan dashboard analisis & tren.

---

## 2. Diagram Arsitektur

```mermaid
flowchart LR
    subgraph Clients["Klien (Claude Code CLI / SDK)"]
        C1["Client A\nANTHROPIC_BASE_URL=https://gw/api"]
        C2["Client B\nAuthorization: Bearer gw_..."]
    end

    subgraph Gateway["Claude Gateway (Async HTTP Server)"]
        Auth["Client Auth\n(API Key / PAT + Cache)"]
        Router["Account Pool & Router\n(Priority / Round-Robin / Least-Util)"]
        Proxy["Messages Proxy\n(Async Relay: SSE & JSON)"]
        Admin["Admin Web / API\n(Accounts, Keys, Calls, Analisis)"]
    end

    subgraph State["Storage & Queue"]
        Redis[("Redis\n• Auth Cache + Tombstone\n• Cooldown per Akun\n• Unified Rate-Limit (5h/7d)\n• Round-Robin Counter")]
        DB[("Database (SQL)\n• gateway_api_key\n• claude_account (encrypted)\n• gateway_routing_config\n• llm_proxy_call\n• token_snapshot")]
        Queue["Task Queue / Worker\n• record_call (async)\n• probe_tokens (15m)\n• snapshot_tokens (5m)\n• purge_snapshots (daily)"]
    end

    Upstream["Anthropic API\nhttps://api.anthropic.com/v1/messages"]

    C1 & C2 -->|"POST /api/v1/messages"| Auth
    Auth -->|"valid"| Router
    Router --> Proxy
    Proxy -->|"x-api-key atau Bearer+oauth-beta"| Upstream
    Upstream -->|"SSE / JSON + ratelimit headers"| Proxy
    Proxy -.->|"best-effort enqueue"| Queue
    Proxy <--> Redis
    Auth <--> Redis
    Auth <--> DB
    Router <--> Redis
    Router <--> DB
    Queue --> DB
    Queue <--> Redis
    Queue -->|"Haiku ping max_tokens:1"| Upstream
    Admin <--> DB
    Admin <--> Redis
```

---

## 3. Prinsip Desain Inti `[Existing]`

Prinsip-prinsip ini terbukti krusial di implementasi acuan (`app/llm_proxy/services/anthropic_proxy.py` & `app/api/v1/llm_proxy/views.py`) dan wajib dipertahankan di versi standalone:

### 3.1. Fail-Open untuk Semua Layer Non-Kritis
- **Redis/Cache down tidak boleh mematikan proxy**:
  - Gagal baca cooldown → anggap akun sehat (`0.0`).
  - Gagal baca cache PAT → fallback langsung ke query DB.
  - Gagal simpan snapshot rate-limit → log debug, relay tetap jalan.
- **Broker Queue down tidak boleh menghilangkan audit**:
  - Jika enqueue async `record_call` gagal, fallback ke penulisan sinkron ke DB (`views.py:428-438`).

### 3.2. Best-Effort Audit & Zero Payload Bloat
- **Kegagalan audit tidak pernah menggagalkan respons ke klien** (`anthropic_proxy.py:921-939`).
- **Isi prompt & respons TIDAK disimpan** (`anthropic_proxy.py:914-918`): Claude Code mengirim ulang seluruh riwayat percakapan di tiap giliran. Menyimpan `request_body`, `response_text`, dan `response_tool_uses` membuat tabel audit membengkak puluhan GB. Yang disimpan cukup metadata (`model`, `effort`, `input_tokens`, `output_tokens`, `status_code`, `duration_ms`, `error`, identitas akun).

### 3.3. Secret Hygiene (Token Mentah Tidak Pernah Bocor)
- **Kredensial upstream (token akun Claude)**:
  - Tidak pernah masuk log, Redis key, tabel audit, broker message, atau response UI.
  - Identitas di seluruh sistem monitoring/audit/Redis menggunakan:
    - `token_fingerprint = sha256(raw_token)[:16]` — stabil meski urutan pool atau nama akun berubah (`anthropic_proxy.py:320-330`).
    - `token_label = "<12 char awal>…<4 char akhir>"` — aman ditampilkan di UI (`anthropic_proxy.py:333-346`).
  - `[Rancangan Baru]` Saat disimpan di DB (`claude_account`), token mentah wajib dienkripsi at-rest (misalnya AES-256-GCM / Fernet dengan master key dari ENV).
- **Kredensial klien (Gateway API Key / PAT)**:
  - Token mentah hanya ditampilkan **sekali** saat dibuat.
  - Di DB hanya disimpan `token_hash = sha256(raw_key)` + `token_prefix` (untuk tampilan).

### 3.4. Async Streaming Tanpa Buffering
- Endpoint `POST /v1/messages` wajib berjalan di **async handler** (bukan framework sinkron yang mem-buffer respons), karena 1 turn Claude Code bisa berlangsung belasan menit.
- Timeout upstream di acuan (`views.py:36`): `connect=15s`, `read=1800s` (30 menit), `write=60s`, `pool=15s`.
- Header respons streaming wajib menyertakan `X-Accel-Buffering: no` dan `Cache-Control: no-cache` agar Nginx/Ingress tidak menahan chunk SSE (`views.py:394-398`).

---

## 4. Konfigurasi Environment

| Variabel | Status | Default | Fungsi |
|---|---|---|---|
| `GATEWAY_ENCRYPTION_KEY` | `[Rancangan Baru]` | *(wajib)* | Master key (32-byte base64) untuk enkripsi token akun Claude di DB |
| `LLM_PROXY_ANTHROPIC_KEYS` | `[Existing]` | `""` | Opsional fallback/seed: daftar token dipisah koma/newline jika belum pakai DB |
| `LLM_PROXY_ANTHROPIC_KEY_EMAILS` | `[Existing]` | `""` | Opsional fallback/seed: label email sejajar posisi dengan `LLM_PROXY_ANTHROPIC_KEYS` |
| `LLM_PROXY_SNAPSHOT_ENABLED` | `[Existing]` | `True` | Aktif/nonaktifkan task periodik snapshot token (tiap 5 menit) |
| `LLM_PROXY_PROBE_ENABLED` | `[Existing]` | `True` | Aktif/nonaktifkan task periodik active probe limit (tiap 15 menit) |
| `LLM_PROXY_PROBE_MODEL` | `[Existing]` | `claude-haiku-4-5` | Model yang dipakai untuk active probe (harus Haiku agar OAuth mengembalikan header limit) |
| `LLM_PROXY_SNAPSHOT_RETENTION_DAYS` | `[Existing]` | `14` | Retensi tabel `token_snapshot` sebelum di-purge harian (audit `llm_proxy_call` tidak di-purge) |
| `REDIS_URL` | `[Existing]` | — | Koneksi Redis untuk cache auth, cooldown, unified rate-limit, dan counter routing |
