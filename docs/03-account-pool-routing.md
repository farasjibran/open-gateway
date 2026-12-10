# 03 — Manajemen Multiple Akun Claude & Strategi Pembagian Kuota (Routing)

Dokumen ini mencakup:
1. Cara pengelolaan multiple akun Claude (**Existing via ENV** vs **Rancangan Baru via DB + UI CRUD**).
2. Mekanisme **Health Cooldown** & **Unified Rate-Limit Tracking (`5h` & `7d`)** dari acuan.
3. Strategi pembagian kuota / routing (**Priority Failover**, **Round Robin**, **Least-Utilization**) serta interaksi antar strategi dengan cooldown.

---

## 1. Manajemen Multiple Akun Claude

### 1.1. Kondisi Saat Ini di Acuan `[Existing]`
Di acuan (`anthropic_proxy.py:161-224`), pool akun disimpan statis di environment variable:
- `LLM_PROXY_ANTHROPIC_KEYS`: daftar token dipisah koma atau newline; urutan kiri → kanan = prioritas. Boleh campur `sk-ant-api...` (API Key) dan `sk-ant-oat...` (OAuth subscription). Deduplikasi otomatis dengan menjaga urutan.
- `LLM_PROXY_ANTHROPIC_KEY_EMAILS`: label email/nama akun yang sejajar secara posisional dengan `LLM_PROXY_ANTHROPIC_KEYS`.
- Kelemahan untuk standalone: menambah/mengganti/menonaktifkan akun butuh ubah ENV dan restart service.

### 1.2. Rancangan Baru: Manajemen Akun di Database + UI `[Rancangan Baru]`

Untuk fitur standalone, akun Claude dikelola di tabel `claude_account` (detail skema di [05-schema-api-tasks.md](./05-schema-api-tasks.md)):

#### Jenis Akun & Cara Penambahan
Admin dapat menambahkan 1 atau banyak akun Claude melalui UI/API:
1. **OAuth Subscription Token** (`sk-ant-oat...`) — diperoleh dari `claude setup-token` di mesin lokal/server, lalu di-paste ke form tambah akun.
2. **Anthropic API Key** (`sk-ant-api...`) — diperoleh dari Anthropic Console.

> **Deteksi Otomatis:** Jenis kredensial (`auth_type`) dideteksi otomatis dari prefix (`sk-ant-oat` → `oauth`, lainnya → `api_key`).

#### Alur Tambah Akun (Create Account Flow)
1. Admin mengisi form:
   - `name` / `email` (label manusia, mis. `akun-pro-1@company.com`).
   - `raw_token` (input password/masked).
   - `priority` (integer, default urut paling akhir; dipakai pada strategi Priority Failover).
   - `weight` (integer `>= 1`, default `1`; opsional untuk Weighted Round Robin).
   - `is_active` (boolean, default `true`).
   - `notes` (catatan opsional, mis. "Claude Max 20x, billing tgl 1").
2. Server memvalidasi format dasar token (tidak kosong, tidak duplikat berdasarkan `token_fingerprint`).
3. Server menghitung:
   - `token_fingerprint = sha256(raw_token)[:16]` (unik, index).
   - `token_label = "<12 char awal>…<4 char akhir>"`.
   - `encrypted_token = encrypt(raw_token, GATEWAY_ENCRYPTION_KEY)`.
4. *(Opsional tombol "Test & Simpan")* Server langsung menjalankan **1x active probe** (`max_tokens: 1` via Haiku) untuk:
   - Memverifikasi token valid (`200 OK` vs `401/403`).
   - Langsung mengisi snapshot awal limit `5h` & `7d` di Redis jika token OAuth.
5. Simpan ke DB dan invalidasi cache daftar akun aktif (`gw:accounts:active`).
6. **Token mentah tidak pernah dikembalikan lagi** di API GET/list maupun UI — hanya `token_label` dan `token_fingerprint`.

#### Operasi Lain di UI Manajemen Akun
- **Enable / Disable (`is_active`)**: menonaktifkan sementara tanpa menghapus riwayat audit (`llm_proxy_call` tetap terhubung via `token_fingerprint`).
- **Rotasi Token**: mengganti `raw_token` pada akun yang sama (update `encrypted_token`, `token_fingerprint`, `token_label`; hapus cache pool).
- **Ubah Urutan Prioritas / Bobot**: drag-and-drop atau edit angka `priority` / `weight`.
- **Reset Cooldown Manual**: menghapus key Redis `llm_proxy:cooldown:<fp>` jika admin yakin akun sudah pulih.
- **Test / Probe Akun**: trigger probe 1 akun secara on-demand.
- **Hapus Akun**: soft-delete atau delete baris `claude_account` (riwayat call & snapshot tetap utuh karena merujuk ke `token_fingerprint`, bukan FK wajib).

#### Caching Daftar Akun Aktif (Hot Path)
- Proxy tidak query DB & dekripsi ulang di tiap request:
  - Simpan daftar akun aktif terurut di memory/Redis cache dengan TTL singkat (mis. **30–60 detik**), dan invalidasi eksplisit setiap kali ada perubahan CRUD di UI/API.
  - Jika memakai Redis untuk cache pool, simpan dalam bentuk terenkripsi (atau cache di local process memory dengan versi counter di Redis) agar token mentah tidak pernah tersimpan plaintext di Redis.

---

## 2. Unified Rate-Limit Tracking (`5h` & `7d`) `[Existing]`

Untuk akun OAuth subscription (`sk-ant-oat...`), Anthropic menyertakan header unified rate-limit di setiap response (`200` maupun `429`).

### Header yang Diekstrak (`anthropic_proxy.py:584-637`)
| Window | Header Utilization (`0.0..1.0`) | Header Reset (Unix epoch / RFC 3339) | Header Status |
|---|---|---|---|
| **5 Jam (`5h`)** | `anthropic-ratelimit-unified-5h-utilization` | `anthropic-ratelimit-unified-5h-reset` | `anthropic-ratelimit-unified-5h-status` (`allowed`, `allowed_warning`, `rejected`) |
| **Mingguan (`weekly`)** | `anthropic-ratelimit-unified-7d-utilization` | `anthropic-ratelimit-unified-7d-reset` | `anthropic-ratelimit-unified-7d-status` (`allowed`, `allowed_warning`, `rejected`) |

### Penyimpanan di Redis
- Key: `llm_proxy:ratelimit:<token_fingerprint>`
- TTL: **8 hari** (`691200` detik — lebih panjang dari window 7 hari agar info reset tetap terlihat).
- Payload:
  ```json
  {
    "captured_at": 1733580000.0,
    "5h":     { "utilization": 0.42, "reset": 1733598000.0, "status": "allowed" },
    "weekly": { "utilization": 0.18, "reset": 1734100000.0, "status": "allowed" }
  }
  ```
- **Aturan penting**: jika response tidak memiliki satu pun header unified (mis. token API-key biasa), `parse_unified_rate_limit` mengembalikan `None` dan **tidak menimpa** snapshot lama.
- **Rollover otomatis**: saat membaca utilisasi untuk routing atau display, jika `now >= window.reset`, maka window tersebut dianggap **sudah reset** (utilisasi efektif = `0.0`).

---

## 3. Health Cooldown Mechanism `[Existing]`

Saat akun mengalami **Failover Error** (`429`, `401`, `403`, `400 billing/credit`), akun ditandai *cooling* di Redis agar request berikutnya tidak membuang waktu menabrak akun yang sama (`anthropic_proxy.py:403-528`):

1. **Penentuan Durasi Cooldown (`mark_token_cooldown`)**:
   - **Prioritas 1**: Header `retry-after` (format delta detik atau HTTP-date), di-clamp ke `[10 detik, 24 jam]`.
   - **Prioritas 2**: Waktu `reset` tercepat dari window unified (`5h` atau `weekly`) yang berstatus `rejected` dan `reset > now`, di-clamp ke `[10 detik, 24 jam]`.
   - **Fallback** (tanpa hint, mis. `401`/`403`/`400 billing`): durasi acak **5–15 menit** (`300–900` detik).
2. **Key Redis**:
   - `llm_proxy:cooldown:<fp>` → value = `now + ttl` (epoch berakhir), `timeout = ttl`.
   - `llm_proxy:switched_at:<fp>` → value = `now`, `timeout = 8 hari` (untuk kolom "Switch Terakhir" di Analisis).
3. **Auto-Heal (`clear_token_cooldown`)**:
   - Begitu satu request **sukses (`2xx`)** lewat akun tersebut, cooldown langsung dihapus (`DEL`). `switched_at` sengaja tidak dihapus karena itu riwayat insiden.
4. **Soft Cooldown (Jaring Terakhir)**:
   - Akun yang sedang cooldown **tidak dibuang total** dari daftar kandidat, melainkan ditaruh di **belakang** akun sehat.
   - Jika **SEMUA** akun sedang cooldown, gateway tetap mencoba mulai dari akun yang **sisa cooldown-nya paling pendek** (`sorted by cooldown_until ASC`), bukan langsung mengembalikan `503`.

---

## 4. Strategi Pembagian Kuota (Routing)

Semua strategi bekerja di atas **satu kontrak fungsi yang sama**:
```
select_candidates(active_accounts, strategy) -> ordered_list[ClaudeAccount]
```
Output-nya selalu berupa **daftar terurut seluruh akun aktif** (bukan hanya 1 akun), sehingga jika akun #1 gagal dengan failover error, loop proxy otomatis lanjut ke akun #2, #3, dst.

### Layer Pemisahan Sehat vs Cooldown (Berlaku di Semua Strategi)
Sebelum/sesudah pengurutan strategi, akun selalu dipisah menjadi dua grup:
- **`healthy`**: akun dengan `cooldown_until <= now`. Diurutkan sesuai **strategi routing yang dipilih**.
- **`cooling`**: akun dengan `cooldown_until > now`. Diurutkan menaik berdasarkan `cooldown_until ASC` dan ditaruh di **belakang** `healthy`.

```
final_candidates = sort_by_strategy(healthy) + sort_by_cooldown_asc(cooling)
```

---

### Strategi A: `priority_failover` (Default) `[Existing]`
- **Cara kerja**: Mengurutkan `healthy` berdasarkan `priority ASC` (urutan tetap). Akun #1 melayani seluruh traffic sampai kena limit/cooldown, baru berpindah ke akun #2, dst.
- **Kelebihan**: Paling sederhana, tidak butuh state counter, memaksimalkan *prompt cache hit rate* Anthropic (karena sesi percakapan yang sama cenderung mendarat di akun yang sama).
- **Kekurangan**: Kuota akun #2..N tidak terpakai sampai akun #1 penuh.

---

### Strategi B: `round_robin` `[Rancangan Baru]`
- **Cara kerja**: Merotasi titik awal daftar `healthy` pada setiap request menggunakan atomic counter di Redis.
- **Algoritma**:
  1. Urutkan `healthy` secara deterministik (mis. `priority ASC, id ASC`).
  2. Increment counter Redis: `idx = INCR("gw:rr:cursor") % len(healthy)`.
     - *(Fail-open jika Redis down: fallback ke in-process atomic counter atau `random.randrange(len(healthy))`.)*
  3. Rotasi list: `ordered_healthy = healthy[idx:] + healthy[:idx]`.
- **Varian Opsional — `weighted_round_robin`**:
  - Jika akun punya kapasitas berbeda (mis. Claude Max 20x `weight=4` vs Pro `weight=1`), bangun *expanded slot list* sesuai `weight` (dibatasi mis. max weight 20) atau gunakan *Smooth Weighted Round Robin* (Nginx algorithm) sehingga beban terdistribusi proporsional tanpa menumpuk berurutan di satu akun.
- **Kelebihan**: Beban request terbagi merata ke semua akun sehat.
- **Tradeoff**: Karena tiap turn percakapan bisa berpindah akun, *Anthropic prompt cache* bisa kurang optimal dibanding sticky/priority. Jika perlu, bisa tambahkan opsi `sticky_session` di fase berikutnya (tidak perlu di v1 kecuali diminta).

---

### Strategi C: `least_utilization` (Pembagian Berbasis Sisa Kuota) `[Rancangan Baru]`
- **Cara kerja**: Memilih akun sehat dengan **utilisasi limit terendah** berdasarkan snapshot unified rate-limit di Redis (`5h` & `7d`).
- **Algoritma Skor**:
  Untuk setiap akun di `healthy`:
  1. Baca snapshot Redis `llm_proxy:ratelimit:<fp>`.
  2. Hitung utilisasi efektif tiap window (0.0 jika snapshot absen atau `now >= window.reset`):
     - `u5 = effective_utilization(snap["5h"], now)` (rentang `0.0 .. 1.0`)
     - `u7 = effective_utilization(snap["weekly"], now)` (rentang `0.0 .. 1.0`)
  3. Hitung skor gabungan (pilih yang paling mengikat / mendekati limit):
     ```
     score = max(u5, u7)
     ```
     *(Tie-breaker jika skor sama atau keduanya `0.0` / akun API-key tanpa header unified: gunakan jumlah call dalam 5 menit terakhir atau `round_robin` cursor agar akun baru/API-key tetap terbagi rata.)*
  4. Urutkan `healthy` berdasarkan `(score ASC, tie_breaker ASC)`.
- **Kelebihan**: Secara otomatis menyeimbangkan sisa kuota nyata antar akun subscription (termasuk jika akun punya tier berbeda: Pro vs Max 5x vs Max 20x, karena persentase utilisasi dari Anthropic sudah merefleksikan kapasitas masing-masing akun!).
- **Catatan Penting**: Strategi ini sangat terbantu oleh **Active Limit Probe** (Bab 4) agar akun yang baru reset atau idle segera memiliki data utilisasi terbaru.

---

## 5. Ringkasan Perbandingan Strategi

| Strategi | State Redis Tambahan | Cocok Untuk | Catatan Prompt Cache |
|---|---|---|---|
| `priority_failover` `[Existing]` | Tidak ada (hanya cooldown) | 1 akun utama + cadangan, atau ingin cache hit tinggi | Sangat baik |
| `round_robin` `[Baru]` | `gw:rr:cursor` (INCR) | Beberapa akun setara, ingin distribusi request rata | Berpindah per request |
| `least_utilization` `[Baru]` | Memakai `llm_proxy:ratelimit:<fp>` yang sudah ada | Campuran akun subscription (Pro/Max) dengan sisa kuota berbeda | Berpindah mengikuti utilisasi |

> Konfigurasi strategi aktif disimpan di tabel `gateway_routing_config` (1 baris singleton, di-cache 30–60 detik di Redis) agar admin bisa mengganti strategi runtime lewat UI tanpa restart server.
