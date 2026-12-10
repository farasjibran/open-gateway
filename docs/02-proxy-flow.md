# 02 — Proxy Flow & Client Authentication

Dokumen ini memetakan alur lengkap request `POST /api/v1/messages` dan `GET /api/v1/messages/health` berdasarkan `app/api/v1/llm_proxy/views.py`, `app/llm_proxy/services/anthropic_proxy.py`, dan `app/api/services/pat.py`.

---

## 1. Endpoint Proxy

| Method | Path | Auth | Fungsi |
|---|---|---|---|
| `POST` | `/api/v1/messages` | Gateway API Key / PAT | Proxy utama ke `https://api.anthropic.com/v1/messages` (JSON & SSE) |
| `GET` | `/api/v1/messages/health` | Publik (tanpa auth) | Health check ringan (`ok`, `configured`, jumlah akun aktif, timestamp) |

Konfigurasi di sisi klien (contoh Claude Code CLI):
```bash
export ANTHROPIC_BASE_URL="https://<gateway-host>/api"
export ANTHROPIC_API_KEY="<gateway-client-key>"
# atau ANTHROPIC_AUTH_TOKEN="<gateway-client-key>"
```

---

## 2. Alur Lengkap `POST /api/v1/messages`

```mermaid
sequenceDiagram
    autonumber
    participant CLI as Client (CLI / SDK)
    participant GW as Messages Proxy
    participant Redis as Redis
    participant DB as Database
    participant Ant as api.anthropic.com
    participant Q as Async Worker

    CLI->>GW: POST /api/v1/messages (Bearer / x-api-key)
    GW->>Redis: Lookup sha256(client_key)
    alt Cache Miss
        GW->>DB: Query gateway_api_key (active, not expired/revoked)
        GW->>Redis: Cache key (TTL 60s, cek tombstone)
    end
    alt Auth Gagal
        GW-->>CLI: 401 authentication_error (format Anthropic)
    end

    GW->>GW: Parse JSON body → ambil stream, model, effort
    GW->>DB: Ambil daftar akun Claude aktif (cached)
    GW->>Redis: Baca cooldown & rate-limit snapshot + pilih urutan via Router

    loop Untuk tiap akun kandidat (idx = 0 .. N-1)
        GW->>GW: Build upstream headers (sk-ant-oat vs sk-ant-api)
        GW->>Ant: POST /v1/messages (stream atau non-stream)
        Ant-->>GW: HTTP status + headers (+ SSE stream / JSON body)
        GW->>Redis: record_rate_limit(account, headers) [best-effort]

        alt HTTP 2xx (Sukses)
            GW->>Redis: clear_token_cooldown(account)
            GW-->>CLI: Relay body / SSE chunk byte-for-byte (+ AuditAccumulator)
            Note over GW,CLI: Commit — keluar dari loop
        else Error Non-Failover (mis. 400 invalid_request, 500, 529)
            GW-->>CLI: Relay error upstream apa adanya
            Note over GW,CLI: Commit — keluar dari loop
        else Failover Error (429, 401, 403, 400 billing/credit)
            GW->>Redis: mark_token_cooldown(account, headers) + catat switched_at
            alt Masih ada akun berikutnya
                Note over GW: Lanjut ke akun kandidat berikutnya
            else Akun terakhir gagal
                GW-->>CLI: Error jelas + header retry-after (dari reset_info)
            end
        end
    end

    GW->>Q: Enqueue record_call (tanpa token mentah & tanpa prompt/resp body)
    Note over GW,DB: Jika queue gagal → fallback tulis sinkron ke DB
```

---

## 3. Auth Klien Gateway (API Key / PAT) `[Existing + Rancangan Baru]`

### 3.1. Ekstraksi Kredensial (`anthropic_proxy.py:226-256`)
Klien Anthropic/Claude Code mengirim token melalui salah satu header:
1. `Authorization: Bearer <raw_key>` (prioritas pertama; jika tanpa prefix `Bearer `, ambil raw string-nya).
2. `x-api-key: <raw_key>` (fallback jika `Authorization` kosong).

Jika keduanya kosong → tolak `401` dengan format error Anthropic:
```json
{
  "type": "error",
  "error": {
    "type": "authentication_error",
    "message": "API key tidak valid atau kadaluarsa."
  }
}
```

### 3.2. Verifikasi, Caching, & Tombstone Anti Stale-Write (`app/api/services/pat.py:27-120`)
Karena endpoint proxy berada di *hot path*, lookup DB tidak dilakukan di setiap request:
1. Hitung `token_hash = sha256(raw_key).hexdigest()`.
2. Cek Redis `gw:key:<token_hash>` (TTL **60 detik**).
3. Jika cache miss → query DB `gateway_api_key` berdasarkan `token_hash`, validasi `is_active = True`, `revoked_at IS NULL`, dan `expires_at` belum lewat.
4. **Mekanisme Tombstone saat Revoke**:
   - Saat admin mencabut key, sistem memasang tombstone `gw:key_tomb:<token_hash> = 1` (TTL 60 detik) **lebih dulu**, baru menghapus `gw:key:<token_hash>`.
   - Saat request lain selesai query DB dan hendak menulis ke cache, ia mengecek tombstone sebelum dan sesudah `cache.set`. Jika tombstone ada, hasil bacaan yang basi dibuang. Ini mencegah key yang baru dicabut kembali aktif selama sisa TTL cache.
5. **Throttled `last_used_at`**:
   - Gunakan `cache.add("gw:key_touch:<token_hash>", 1, ttl=300)` secara atomik. Hanya request pertama dalam jendela 5 menit yang mengeksekusi `UPDATE last_used_at` ke DB.

---

## 4. Parsing Request Body: `model`, `effort`, & `stream` `[Existing]`

Sebelum meneruskan ke upstream, proxy mengekstrak 3 field ringan dari JSON body (`views.py:124-146` & `gateway_policy.py:74-109`):

- `stream`: `bool(body.get("stream", False))`
- `model`: `str(body.get("model", ""))`
- `effort`: diambil dari `body["output_config"]["effort"]` (Messages API Anthropic):
  - Mendukung 2 bentuk: string (`"high"`) maupun objek (`{"type": "high"}`).
  - Dinormalisasi ke lowercase + strip, lalu dipotong ke `max_length = 16` karakter agar tidak memicu `DataError` saat INSERT audit.
  - Jika absen → `""` (artinya klien memakai default model).
  - Level yang dikenal Anthropic: `low`, `medium`, `high`, `xhigh`, `max`.

> **Catatan:** Body JSON tetap diteruskan utuh ke Anthropic tanpa dimodifikasi.

---

## 5. Penyusunan Header Upstream (`sk-ant-api` vs `sk-ant-oat`) `[Existing]`

Fungsi `build_upstream_headers` (`anthropic_proxy.py:259-294`) mendukung dua jenis kredensial Anthropic secara otomatis berdasarkan prefix token:

| Jenis Akun | Prefix Token | Header Auth ke Anthropic | Header `anthropic-beta` |
|---|---|---|---|
| **API Key** | `sk-ant-api...` | `x-api-key: <token>` | Passthrough dari klien apa adanya |
| **OAuth Subscription** | `sk-ant-oat...` (hasil `claude setup-token`) | `Authorization: Bearer <token>` | Passthrough dari klien **+ wajib inject** `oauth-2025-04-20` (jika belum ada) |

Header lain yang diteruskan:
- `anthropic-version`: dari header klien, default `"2023-06-01"`.
- `content-type`: `"application/json"`.

> **Penting:** Jika token OAuth (`sk-ant-oat...`) dikirim via `x-api-key` atau tanpa `anthropic-beta: oauth-2025-04-20`, Anthropic akan menolak dengan `401`.

---

## 6. Klasifikasi Failover Error `[Existing]`

Fungsi `is_failover_error(status_code, body)` (`anthropic_proxy.py:297-317`) membedakan error yang melekat pada **akun tertentu** vs gangguan global / kesalahan request klien:

| Kondisi Upstream | Failover ke Akun Lain? | Aksi |
|---|---|---|
| `429` (Rate Limit) | **Ya** | Tandai akun cooldown (durasi dari header) → coba akun berikutnya |
| `401` (Invalid/Revoked Auth) | **Ya** | Tandai akun cooldown (acak 5–15 menit) → coba akun berikutnya |
| `403` (Permission / Billing Block) | **Ya** | Tandai akun cooldown (acak 5–15 menit) → coba akun berikutnya |
| `400` dengan `error.type == "billing_error"` atau pesan mengandung `"credit"` / `"billing"` | **Ya** | Tandai akun cooldown (acak 5–15 menit) → coba akun berikutnya |
| `400` invalid request lainnya (mis. prompt terlalu panjang, schema salah) | **Tidak** | Relay error apa adanya ke klien (ganti akun tidak akan memperbaiki request) |
| `5xx` / `529` (Anthropic overloaded/error) | **Tidak** | Relay error apa adanya ke klien (gangguan upstream global) |
| Network / `httpx.HTTPError` sebelum respons | **Tidak** *(di acuan langsung 502)* | `[Rancangan Baru Opsional]` Bisa langsung 502 atau retry 1x ke akun lain jika timeout koneksi |

---

## 7. Jalur Streaming (SSE) vs Non-Streaming `[Existing]`

### 7.1. Non-Streaming (`views.py:215-301`)
1. Loop kandidat akun dari router.
2. Kirim `POST` dengan `httpx.AsyncClient`.
3. Rekam header unified rate-limit via `record_rate_limit(key, resp.headers)` — dilakukan baik saat `200` maupun saat `429`.
4. Jika `2xx`: hapus cooldown (`clear_token_cooldown`), ekstrak `usage.input_tokens` & `usage.output_tokens` dari JSON respons, enqueue audit, lalu relay `up.content` + `status_code` + `content-type` apa adanya.
5. Jika failover error: tandai cooldown (`mark_token_cooldown`). Jika ini akun terakhir, balas pesan error jelas + header `retry-after`.

### 7.2. Streaming SSE (`views.py:304-398`)
1. **Failover hanya terjadi SEBELUM byte pertama dikirim ke klien**:
   - Buka `client.stream("POST", ...)` untuk akun kandidat.
   - Begitu header respons tiba, cek `up.status_code` dan panggil `record_rate_limit`.
   - Jika `status < 400`: commit ke akun ini, panggil `clear_token_cooldown`, lalu `async for chunk in up.aiter_bytes()` → `acc.feed(chunk)` dan `yield chunk` langsung ke klien.
   - Jika `status >= 400`: baca body error kecil (`await up.aread()`), cek `is_failover_error`. Jika failover, tandai cooldown dan lanjut ke akun berikutnya sebelum klien menerima byte apa pun.
   - Jika akun terakhir pun gagal: kirim 1 event SSE error (`event: error\ndata: {...}\n\n`).
2. **Error di tengah stream** setelah byte pertama terkirim tidak di-failover (klien sudah menerima potongan teks); tangkap `httpx.HTTPError`, kirim event error SSE, dan catat status di blok `finally`.
3. **Audit di blok `finally`**: memastikan meskipun klien memutus koneksi di tengah jalan, durasi dan token yang sempat terbaca tetap ter-audit.

### 7.3. `AuditAccumulator` untuk SSE (`anthropic_proxy.py:811-889`)
Parser SSE *fail-safe* (tidak pernah melempar exception) yang mengonsumsi chunk byte demi byte:
- Buffer per baris (`\n`), hanya proses baris berawalan `data:` (abaikan `[DONE]`).
- Dari event `message_start`: ambil `message.usage.input_tokens` dan `output_tokens`.
- Dari event `message_delta`: perbarui `usage.output_tokens` (nilai final kumulatif).
- *(Catatan: teks dan tool_uses tidak lagi disimpan ke DB untuk mencegah tabel membengkak, namun parser tetap ringan dan bisa dipakai jika suatu saat butuh debug.)*

---

## 8. Format Error & Header `retry-after` `[Existing]`

Semua error yang dihasilkan gateway wajib mengikuti format standar Anthropic agar Claude Code CLI dan SDK menanganinya dengan benar (`anthropic_proxy.py:82-84`, `views.py:50-88`):

```json
{
  "type": "error",
  "error": {
    "type": "rate_limit_error",
    "message": "Semua 3 akun gateway sedang limit/bermasalah. Limit langganan 5 jam penuh 100%; coba lagi setelah 07/12 19:00."
  }
}
```

- Jika seluruh pool gagal dan informasi `reset_epoch` dari unified rate-limit tersedia di Redis, gateway menambahkan HTTP header:
  ```
  retry-after: <max(1, int(reset_epoch - now))>
  ```
  agar CLI otomatis menunggu hingga reset daripada menembak ulang setiap detik.
