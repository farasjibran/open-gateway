# Claude Gateway — Full Flow & Standalone Specification

Dokumen ini mengekspor seluruh alur kerja **Claude Code Gateway** dari codebase **acuan** (`app/llm_proxy/` & `app/api/v1/llm_proxy/`), sekaligus melengkapinya dengan **rancangan baru** untuk kebutuhan implementasi fitur standalone (manajemen multiple akun Claude di DB/UI dan strategi pembagian kuota seperti Round Robin & Least-Utilization).

> **Konvensi pelabelan di seluruh dokumen:**
> - **`[Existing]`** — Perilaku yang sudah terverifikasi ada di codebase acuan (disertai referensi file sumber).
> - **`[Rancangan Baru]`** — Perluasan desain untuk versi standalone yang belum ada di acuan.

---

## Daftar Isi

| # | Dokumen | Cakupan |
|---|---|---|
| 1 | [01-arsitektur.md](./01-arsitektur.md) | Diagram arsitektur, komponen utama, prinsip desain (*fail-open*, *secret hygiene*, *best-effort audit*), dan daftar konfigurasi |
| 2 | [02-proxy-flow.md](./02-proxy-flow.md) | Flow lengkap `POST /v1/messages` (streaming SSE & non-streaming), Auth Klien (API Key/PAT), header upstream (`sk-ant-api` vs `sk-ant-oat`), SSE parsing, failover & format error Anthropic |
| 3 | [03-account-pool-routing.md](./03-account-pool-routing.md) | Manajemen multiple akun Claude (ENV existing vs DB/UI CRUD + enkripsi), health cooldown, unified rate-limit tracking (`5h` & `7d`), dan strategi routing (**Priority Failover**, **Round Robin**, **Least-Utilization**) |
| 4 | [04-audit-analisis.md](./04-audit-analisis.md) | Tracking Riwayat Call (termasuk `model` & `effort`), dashboard Analisis, Active Limit Probe (`max_tokens: 1` Haiku), dan Token Snapshot time-series |
| 5 | [05-schema-api-tasks.md](./05-schema-api-tasks.md) | Skema tabel database, struktur key Redis + TTL, kontrak API endpoint, dan jadwal Background Tasks |

---

## Ringkasan Ruang Lingkup (Scope)

### Masuk Scope (In-Scope)

| Modul | Status di acuan | Target di Standalone |
|---|---|---|
| **Anthropic-Compatible Proxy** (`/v1/messages` & `/v1/messages/health`) | Ada (`app/api/v1/llm_proxy/views.py`) | Dipertahankan penuh (async, streaming SSE + non-streaming) |
| **Auth Klien Gateway (API Key / PAT)** | Ada (`app/api/services/pat.py`, `anthropic_proxy.resolve_dev`) | Disederhanakan jadi manajemen API Key / PAT per client/user + Redis cache + tombstone |
| **Multiple Akun Claude** | Ada via ENV statis (`LLM_PROXY_ANTHROPIC_KEYS`) | Diperluas jadi **CRUD DB + UI** (OAuth `sk-ant-oat` & API Key `sk-ant-api`, terenkripsi at-rest) |
| **Routing & Pembagian Kuota** | Hanya **Priority Failover + Cooldown** | Diperluas dengan **Round Robin** & **Least-Utilization** (dapat dipilih via konfigurasi) |
| **Unified Rate-Limit Tracking** (`5h` & `7d`) | Ada (`anthropic_proxy.parse_unified_rate_limit`) | Dipertahankan penuh (passive capture dari header + active probe) |
| **Active Limit Probe & Token Snapshot** | Ada (`limit_probe.py`, `tasks/probe.py`, `tasks/snapshot.py`, `tasks/purge.py`) | Dipertahankan penuh (worker terjadwal + tombol trigger manual) |
| **Tracking Riwayat Call (`model` & `effort`)** | Ada (`LLMProxyCall`, `monitor.get_calls`) | Dipertahankan penuh — metadata only (tanpa menyimpan prompt/response body) |
| **Dashboard Analisis** | Ada (`monitor.get_analysis`, trends, timeline) | Dipertahankan penuh (tambah breakdown `effort`) |

### Di Luar Scope (Out-of-Scope Tahap Awal)

Modul-modul berikut **ada di acuan**, namun sengaja **tidak dimasukkan** ke spesifikasi tahap awal ini agar arsitektur tetap ringkas:

1. **Akses & Kuota per Posisi Karyawan** (`ClaudeCodeAccessRule`, `access_control.py`, `quota_window.py`, `billing.py`, `karyawan_limit.py`).
2. **Gate Blokir & Bobot Model/Effort** (`ClaudeCodeGatewayPolicy`, `gateway_policy.py`, `gateway_admin.py`) — yang diambil tahap awal hanyalah ekstraksi & pencatatan kolom `model` dan `effort` di Riwayat Call & Analisis.
3. **Last-Token Weekly Cap** (`filter_capped_keys`, `LLM_PROXY_LAST_TOKEN_CAP_PCT`) — reservasi kuota mingguan khusus token cadangan terakhir.
4. **Installs, Distribusi Binary CLI, & Self-Service Karyawan** (`ClaudeCodeInstall`, `CliRelease`, `own_usage.py`, `own_devices.py`, `own_token_status.py`).
