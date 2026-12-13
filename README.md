# open-gateway

Gateway multi-akun untuk dua provider sekaligus: **Anthropic (Claude)** dan
**OpenAI (ChatGPT)**. Klien tetap memakai SDK aslinya, yang berubah hanya base URL dan
API key-nya. Kredensial upstream (token subscription maupun API key) tidak pernah keluar
dari server.

<p align="center">
  <img src="docs/screenshots/console-overview.png" alt="Konsol open-gateway: overview pool, kuota per akun, dan call terbaru" width="900">
  <br>
  <img src="docs/screenshots/console-client-keys.png" alt="Konsol open-gateway: daftar client key dengan paginasi dan filter status" width="900">
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-amber.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.13-3776AB.svg" alt="Python 3.13">
  <img src="https://img.shields.io/badge/django-5.2-092E20.svg" alt="Django 5.2">
  <img src="https://img.shields.io/badge/relay-Anthropic_%20%2B%20OpenAI-D4A574.svg" alt="Anthropic and OpenAI">
</p>

Implementasinya mengikuti spesifikasi di `docs/` (arsitektur, proxy flow, routing pool,
audit/analisis, skema & kontrak API) dan menambahkan permukaan OpenAI yang belum ada di
dokumen tersebut.

```
Klien (Claude Code / SDK / OpenAI SDK)
        |  Bearer <gateway key> atau x-api-key
        v
+-----------------------------------------------------------------+
|  open-gateway                                                   |
|    Client auth  ->  Router pool  ->  Relay (SSE / JSON)  ->  Audit
+-----------------------------------------------------------------+
        |                                    ^
        |  x-api-key / Bearer + beta header  |  Redis: cache auth, cooldown,
        v                                    |  unified rate limit, cursor RR
   api.anthropic.com                         |
   api.openai.com / chatgpt.com              +--- token_snapshot, proxy_call
```

## Yang dilayani

| Endpoint | Dialek | Pool |
|---|---|---|
| `POST /api/v1/messages` | Anthropic Messages (SSE + JSON) | Claude |
| `POST /api/v1/messages/count_tokens` | Anthropic | Claude |
| `GET /api/v1/messages/health` | publik | - |
| `GET /health`, `GET /healthz` | publik, JSON yang sama | - |
| `GET /api/v1/models` | publik, bentuk OpenAI + field paginasi Anthropic | kedua pool |
| `POST /api/v1/chat/completions` | OpenAI Chat Completions (SSE + JSON) | ChatGPT |
| `POST /api/v1/responses` | OpenAI Responses | ChatGPT |
| `/admin/api/*` | JSON management API | - |
| `/` | konsol operator (server-rendered) | - |

`GET /api/v1/models` melaporkan model yang memang bisa diminta ke gateway ini: id dari katalog
tiap akun (hasil `GET /v1/models` provider, sudah di-cache probe), ditambah model yang pernah
dilayani akun itu dan model default yang dikonfigurasi. Satu URL melayani dua dialect, karena
klien Anthropic menempelkan `/v1/models` ke base `.../api` dan klien OpenAI menempelkan
`/models` ke base `.../api/v1`. Client key divalidasi kalau dikirim (401 kalau tidak dikenal),
tapi daftarnya publik seperti endpoint health, karena ini menyebut model, bukan kredensial.

Jenis akun yang didukung per provider:

| Provider | `auth_type` | Header ke upstream |
|---|---|---|
| anthropic | `oauth` (`sk-ant-oat...`) | `Authorization: Bearer` + inject `anthropic-beta: oauth-2025-04-20` |
| anthropic | `api_key` (`sk-ant-api...`) | `x-api-key` |
| openai | `api_key` (`sk-...`) | `Authorization: Bearer` ke `api.openai.com/v1` |
| openai | `chatgpt_oauth` (token subscription) | `Authorization: Bearer` + `OpenAI-Beta` ke `chatgpt.com/backend-api/codex` |

Akun `chatgpt_oauth` hanya berbicara Responses API. Kalau klien memanggil
`/chat/completions` dan router memilih akun jenis itu, request-nya diterjemahkan ke
Responses API dan responsnya (termasuk stream SSE) diterjemahkan balik ke bentuk
`chat.completion.chunk`. Jadi satu pool bisa berisi campuran API key dan token
subscription tanpa klien perlu tahu.

## Menjalankan

Butuh Python 3.13, Node 20+ (hanya untuk build CSS), dan Redis (opsional di lokal).

```bash
uv sync                       # virtualenv + dependency
npm install && npm run build:css
uv run python manage.py migrate
uv run python manage.py createsuperuser

# WAJIB di produksi: kunci enkripsi token akun
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
export GATEWAY_ENCRYPTION_KEY="<hasil di atas>"

uv run uvicorn config.asgi:application --reload
```

Buka `http://127.0.0.1:8000/`, login, lalu:

1. **Accounts** - tambah akun Claude dan/atau ChatGPT (token dienkripsi at-rest). Provider
   ditentukan oleh tab yang aktif, jenis kredensial yang ditawarkan ikut provider, dan
   panel "How to get a token" memuat langkah per jenis kredensial (`claude setup-token`,
   API key console, `codex login`).
   Untuk langganan ChatGPT, tempel **seluruh file `auth.json`** dari Codex (bukan cuma
   `access_token`): file itu membawa `refresh_token` juga, sehingga akun tetap hidup
   setelah access token kedaluwarsa. Lihat {:#chatgpt-multi-account}.
2. **Client keys** - buat key untuk klien. Nilai mentah hanya ditampilkan sekali. Form-nya
   menanyakan untuk apa key itu dipakai, karena dua permukaannya berbeda {#client-key-purpose}:
   - **Claude Code (installer)**: panel menampilkan perintah `install.sh` / `install.ps1`.
     Claude Code membaca endpoint dari `~/.claude/settings.json`, dan file itu menang atas
     environment variable, jadi installer menulis profil terpisah + wrapper `claude-gw`.
   - **OpenAI-compatible agent (Hermes, pi, opencode)**: panel menampilkan blok env saja
     (`OPENAI_BASE_URL`, `OPENAI_API_KEY`). Klien ini baca env, jadi tidak perlu apa-apa lagi.
   - **Both**: dua-duanya.

   Daftar key dipaginasi (10 baris per halaman) dengan filter Active / Revoked / All, dan
   key yang sudah dicabut lebih dari 3 hari bisa dihapus permanen (baris `Delete`); key
   yang baru dicabut masih disimpan karena barisnya satu-satunya jejak bahwa kredensial
   itu pernah ada.
3. **Routing** - pilih strategi pembagian kuota.

Harus lewat ASGI (`uvicorn`/`daphne`), bukan WSGI: relay SSE akan ter-buffer kalau tidak.

### Sisi klien

Satu base URL untuk dua dialect: **host gateway itu sendiri**. Tiap SDK menempelkan
suffix-nya sendiri (`/v1/messages` untuk Anthropic, `/chat/completions` untuk OpenAI), dan
gateway menormalkan path sebelum routing, jadi tidak ada lagi tebak-tebakan `/api` atau `/v1`.

```bash
# Claude Code / Anthropic SDK
export ANTHROPIC_BASE_URL="http://127.0.0.1:8000"
export ANTHROPIC_AUTH_TOKEN="gw_..."        # atau ANTHROPIC_API_KEY

# OpenAI SDK
export OPENAI_BASE_URL="http://127.0.0.1:8000"
export OPENAI_API_KEY="gw_..."
```

Bentuk base URL lain tetap sampai ke endpoint yang sama, karena `RelayPathAliases`
menormalkan path: `/api`, `/api/v1`, `/v1`, sampai `/api/v1/v1` (kasus nyata: Hermes memilih
base yang lolos probe lalu menempelkan `/v1/messages` sendiri). Base URL yang aneh tidak lagi
berujung 404 karena salah tempel.

Probe `GET /models` dijawab walau key yang dikirim belum benar (daftar model memang publik),
supaya klien bisa mendeteksi provider sebelum operator menempel key asli. Request relay tetap
`401` dengan pesan yang menyebut format key (`gw_...`), jadi key salah kelihatan jelas di
request pertama, bukan menghilang sebagai "provider not detected".

## Install on a client machine

Supaya pemakai Claude Code tidak perlu tahu soal environment variable, gateway menyajikan
installer satu baris. Perintah lengkapnya muncul di halaman **Client keys** tepat setelah key
dibuat (nilai mentahnya ikut tertulis), dan bentuk generiknya:

```bash
# Linux / macOS
curl -fsSL https://gw.example.com/install.sh | bash -s -- --token gw_xxx

# Windows (PowerShell)
$env:OPEN_GATEWAY_TOKEN = "gw_xxx"; irm https://gw.example.com/install.ps1 | iex
```

Yang dikerjakan installer, dan alasannya:

1. **Memverifikasi token ke gateway ini dulu** (`GET /api/v1/models?provider=anthropic` dengan
   token itu; query-nya perlu karena daftar model dipersempit dari header pemanggil, dan Claude
   Code itu klien dialect Anthropic). Token salah gagal di sini dengan pesan jelas, bukan di
   dalam Claude Code.
2. Memasang Claude Code lewat `npm install -g @anthropic-ai/claude-code` kalau belum ada
   (`--no-install` mematikan ini).
3. Menulis dua file: profil `~/.config/open-gateway/claude-code.json` (base URL, token, dan
   alias model yang diambil dari katalog tadi) dan wrapper `~/.local/bin/claude-gw` yang
   memuat profil itu lewat `--settings`. **`~/.claude/settings.json` tidak disentuh.**

Kenapa profil terpisah, bukan blok `env` di `~/.claude/settings.json`: file itu **menang atas
environment variable** yang di-export (sudah diuji: `ANTHROPIC_BASE_URL=... claude -p` tetap
memakai nilai di file), sedangkan `claude --settings <file>` menang atas file itu. Jadi mesin
yang `claude`-nya sudah menunjuk proxy lain (mis. loopback internal, dengan alias model sendiri)
tetap seperti semula, dan hanya `claude-gw` yang lewat gateway. Profil di-`chmod 600` karena
berisi key, dan `--print` tidak menulis apa pun.

```bash
claude-gw status   # gateway, prefix token, jumlah model, lokasi claude
claude-gw --model sonnet   # alias lain diambil dari katalog, bukan dari mapping mesin
```

Membatalkannya: hapus `~/.local/bin/claude-gw` dan `~/.config/open-gateway/claude-code.json`.
Di belakang proxy TLS, set `GATEWAY_PUBLIC_URL=https://gw.example.com` supaya URL yang
ditulis ke script bukan host internal.

Flag lain: `--model <id>` (pin ke satu model), `--url <url>`, `--no-configure` (hanya wrapper),
`--yes` (tanpa tanya), `--print` (lihat rencana, tidak menulis apa pun).

## Routing

Semua strategi memakai satu kontrak: `daftar akun sehat (terurut strategi) + akun cooling
(urut sisa cooldown)`. Failover berjalan pada loop yang sama, jadi akun berikutnya dicoba
otomatis saat upstream membalas 429/401/403 atau 400 billing/quota.

Satu pengecualian yang penting, karena ini yang bikin akun sehat ikut terlihat limit: `429`
yang datang **tanpa satu pun header kuota** bukan verdict akun. Anthropic menjawab begitu
untuk model yang tidak termasuk paket token langganan (`claude-opus-4-6` dijawab
`429 {"error":{"type":"rate_limit_error","message":"Error"}}` dengan hanya `request-id`,
sementara kuota yang dilaporkannya `5h-status: allowed, 5h-utilization: 0.0` dan model lain
dijawab `200` sedetik kemudian). Untuk kasus itu gateway **tidak** memarkir akun, **tidak**
mengirim `retry-after` karangan, dan membalas dengan pesan yang menyebut nama modelnya
("soal model, bukan limit akun"). Efek sampingnya penting: akun yang sama tetap melayani model
lain pada request berikutnya, dan model yang ditolak itu berhenti diiklankan ke pool tersebut.

Bentuk kedua dari penolakan yang sama adalah `400 invalid_request_error` berisi
`Third-party apps now draw from your extra usage, not your plan limits. Add more at
claude.ai/settings/usage and keep going.` Itu bukan request body yang salah, jadi gateway
menerjemahkannya utuh (bukan melepas 400 polos) dan menyebutkan status extra usage akun itu,
yang dibaca dari `anthropic-ratelimit-unified-overage-*` dan disimpan di snapshot. Pada akun di
mesin ini nilainya `rejected (org_level_disabled)`.

Batasnya **kelas klien, bukan model**. Diuji di mesin ini dengan token `sk-ant-oat01...` yang
sama, model `claude-sonnet-5-5`:

| Pemanggil | Upstream | Bukti |
|---|---|---|
| Claude Code 2.1.311 -> `api.anthropic.com` langsung | `200` | `claude -p ... --setting-sources ""` |
| Claude Code 2.1.311 -> gateway ini | `200` | audit row `200 claude-sonnet-5-5 stream=1 tok=2/4` |
| Agen pihak ketiga (Hermes, curl minim) -> gateway ini | `400` kebijakan / `429` polos | audit row 16:38 dan 16:41 |

Sebabnya bukan header yang kita buang. Diuji langsung ke Anthropic dengan token yang sama:
header lengkap Claude Code, header gateway kita apa adanya, dan tiap tambahan satu per satu
(`x-app: cli`, `anthropic-dangerous-direct-browser-access`, `x-stainless-*`,
`x-claude-code-session-id`) **semuanya `200`** selama body-nya body Claude Code. Header meta
(`metadata`, `tools`) tanpa deklarasi klien juga tidak menolong. Yang menentukan satu hal saja,
di body:

```
system: [{"type": "text", "text": "You are a Claude agent, built on Anthropic's Claude Agent SDK."}]
```

- Body minimal + satu blok `system` itu: `200` untuk `claude-sonnet-5-5`, bahkan dengan
  `anthropic-beta: oauth-2025-04-20` saja (jadi daftar beta Claude Code tidak wajib).
- Body minimal tanpa blok itu: `429` polos.
- Blok `x-anthropic-billing-header: cc_version=...` milik Claude Code **bukan** penentunya:
  dihapus, hasilnya tetap `200`.
- Body minimal + `system` itu lewat gateway ini dengan `user-agent` agen pihak ketiga: `200`
  juga, jadi gateway memang meneruskan `system` apa adanya.

Artinya keputusan itu milik klien: request yang tidak mendeklarasikan diri sebagai Claude
Agent SDK diperlakukan sebagai aplikasi pihak ketiga (extra usage), dan yang mendeklarasikan
diri dilayani plan limit. Gateway **tidak** menambahkan deklarasi itu untuk klien lain: itu
atribusi pemakaian ke Anthropic, dan menambahkannya berarti melaporkan trafik agen pihak
ketiga sebagai trafik Claude Code.

| Strategi | Perilaku |
|---|---|
| `priority_failover` (default) | `priority` ASC, akun utama melayani sampai kena limit |
| `round_robin` | rotasi titik awal per request (counter atomik Redis) |
| `weighted_round_robin` | rotasi dengan slot sesuai `weight` (maks 20), slot diinterleave supaya akun berbobot kecil tidak menumpuk di akhir siklus |
| `least_utilization` | urut dari utilisasi kuota terendah (`max(5h, 7d)` per akun) |
| `sticky_session` | percakapan dipaku ke akun yang melayani turn pertamanya, supaya prompt cache upstream tetap kena |

`sticky_session` memakai prefix yang memang di-cache upstream: system prompt + pesan user
pertama, atau header `x-gateway-session` kalau klien mengirimnya. Pin berlaku
`GATEWAY_STICKY_TTL_SECONDS` (default 30 menit) dan **hanya ditulis setelah relay sukses**, jadi
akun yang gagal tidak pernah menangkap percakapan. Saat failover, pin pindah ke akun yang
benar-benar menjawab.

Cooldown diambil dari header `retry-after`, kalau tidak ada dari window yang berstatus
`rejected`, kalau tidak ada durasi acak 5-15 menit, di-clamp ke 10 detik sampai 24 jam.
Request sukses (`2xx`) langsung menghapus cooldown akun tersebut.

## Observabilitas

- `proxy_call` menyimpan metadata saja: client, akun (`token_fingerprint`, `token_label`),
  model, effort, stream, token in/out, status, durasi, ringkasan error. Isi prompt dan
  respons **tidak** disimpan.
- `token_snapshot` menyimpan time-series kuota tiap akun untuk grafik tren. Tabel ini juga
diisi **setiap kali kuota terukur**: setiap request relay yang menjawab `2xx` dan setiap
probe/health check menulis satu baris, dibatasi satu baris per akun per
`snapshots.CAPTURE_INTERVAL_SECONDS` (5 menit) supaya pool yang sibuk tidak menulis per
request. Alasannya praktis: snapshot live tinggal di cache, dan tanpa Redis cache itu per
proses, jadi setiap reload `--reload` menghapusnya dan kartu akun balik ke "no unified
rate-limit data" sampai ada yang menekan Probe quota lagi. Dengan capture tersimpan, kartu
selalu menampilkan angka terakhir (ditandai badge `stale`) tanpa perlu probe manual.
- Kuota dibaca dari dialect header milik masing-masing kredensial: `anthropic-ratelimit-unified-*`
  untuk akun Claude (window 5 jam dan 7 hari), `x-ratelimit-*` untuk API key OpenAI, dan
  `x-codex-*` untuk token langganan ChatGPT. Yang terakhir itu bukan budget per menit:
  akun ChatGPT gratis melaporkan satu window `x-codex-primary-window-minutes: 43200`
  (30 hari) plus `x-codex-primary-reset-at`, dan konsol memberi label meter sesuai panjang
  window aslinya ("30d"), bukan sesuai kolom tempat angkanya disimpan. Window kedua
  (`x-codex-secondary-*`) hanya muncul kalau paketnya memang punya, yaitu panjangnya lebih
  dari 0, jadi akun gratis tidak diberi meter "burst" kosong.
- Halaman Analysis memuat 4 chart yang digambar sebagai SVG di server (tanpa library
  chart pihak ketiga), masing-masing dengan tabel angka di baliknya.

## Tugas terjadwal

Tidak ada broker. Semuanya management command, dijalankan cron/systemd timer atau
service `cron` di docker-compose:

```bash
uv run python manage.py snapshot_tokens    # tiap 5 menit
uv run python manage.py probe_tokens       # tiap 15 menit (hanya yang kosong/kedaluwarsa)
uv run python manage.py check_health       # tiap 10 menit (verifikasi kredensial sungguhan)
uv run python manage.py refresh_chatgpt_tokens  # tiap 30 menit (perpanjang token ChatGPT)
uv run python manage.py purge_snapshots    # harian 01:30
uv run python manage.py seed_accounts      # sekali, impor LLM_PROXY_ANTHROPIC_KEYS
```

`probe_tokens --all` memaksa refresh seluruh akun (dipakai tombol "Check limits now").
Probe memakai request sekecil mungkin supaya hemat kuota: `max_tokens: 1` di Anthropic dan
`/chat/completions`, dan `max_output_tokens` minimum 16 di endpoint Codex milik akun
ChatGPT yang menolak request non-stream.

### Model probe tidak pernah ditebak

Endpoint Codex menolak id yang tidak dimiliki akun dengan
`The 'gpt-5-codex' model is not supported when using Codex with a ChatGPT account`, dan
akun Claude tanpa Haiku melakukan hal serupa. Jadi sebelum menembak, probe membaca katalog
model milik provider untuk akun itu (`GET /v1/models` di Anthropic, `GET /models` di OpenAI
dan di backend Codex) dan menyusun urutan kandidat berdasarkan bukti:

1. model yang sudah pernah dilayani akun ini (dari riwayat `proxy_call`),
2. model di katalog akun, dengan yang bertanda `visibility: list` (boleh dipilih orang)
   lebih dulu daripada yang `hide` (orchestration internal), dan keluarga murah
   (`haiku`, `mini`, `nano`) lebih dulu daripada yang mahal,
3. `GATEWAY_PROBE_MODEL_*` sebagai jaring terakhir kalau katalog tidak terbaca.

Katalog disimpan di cache per akun selama `GATEWAY_MODEL_CATALOG_TTL_SECONDS`, dan model
yang berhasil menjawab juga diingat, jadi pemeriksaan berikutnya cukup satu request (di
produksi, karena cache dev LocMem hidup per proses). Kandidat dibatasi
`probe.MODEL_LIMIT` supaya pemeriksaan tidak pernah berubah jadi puluhan request.

Satu `429` yang datang **tanpa header kuota sama sekali** bukan verdict: pool Claude
menjawab begitu untuk model yang tokennya tidak boleh pakai. Contoh nyata, katalog menaruh
`claude-haiku-5-5` di depan dan model itu dijawab `429` polos, sementara
`claude-haiku-4-5-20251001` di posisi berikutnya menjawab `200` lengkap dengan 12 header
limit. Jadi probe lanjut ke kandidat berikutnya, dan akun sehat tidak pernah diparkir
karena kasus itu. Kalau semua kandidat dijawab begitu, statusnya `limited` dengan detail
"429 tanpa header kuota" dan **tanpa** cooldown, karena tidak ada window yang benar-benar
diketahui.

Kalau upstream tetap menolak model, statusnya `misconfigured` (kredensial diterima,
modelnya yang salah), bukan `unhealthy`, dan akun tidak diparkir cooldown karena itu bukan
kesalahan kredensial.

`check_health` menjawab pertanyaan yang berbeda dari probe: bukan "sisa kuota berapa",
tapi "kredensial ini masih diterima atau tidak". Request-nya sama minimalnya, hasilnya
disimpan di kolom `health_status` / `health_checked_at` / `health_latency_ms` /
`health_detail`, tampil sebagai badge di konsol, dan bisa dipicu manual per akun atau per
pool. Verdict lebih tua dari `GATEWAY_HEALTH_STALE_SECONDS` dianggap belum diperiksa.
Akun yang belum pernah diperiksa berstatus `unknown`, bukan `healthy`.

Empat verdict yang mungkin: `healthy`, `limited` (kuota), `unhealthy` (kredensial),
dan `misconfigured` (upstream menerima tokennya tapi menolak model probe; set
`GATEWAY_PROBE_MODEL_*` atau diamkan sampai akun ini melayani traffic nyata).

### Daftar model yang ditawarkan

`GET /api/v1/models` (juga `GET /v1/models` dan `GET /api/v1/models/{id}`) dijawab dari
katalog provider tiap akun, dibaca dengan token akun itu: `GET /v1/models` di Anthropic,
`GET /models` di OpenAI dan di backend Codex. Jadi id yang muncul adalah id yang kredensial
di pool memang boleh minta, bukan default dari settings, dan tiap entri membawa
`display_name` / `created` / `created_at` asli dari provider plus `source` (`catalog`,
`observed`, `default`). Gabungannya di-cache `GATEWAY_MODEL_INDEX_TTL_SECONDS` (300 detik);
`?refresh=1` melewatinya. Endpoint ini publik seperti `/health` (menyebut model, bukan
kredensial), tapi client key yang dikirim tetap divalidasi. **Refresh butuh client key**:
membaca ulang katalog berarti satu request upstream per akun, jadi tanpa key endpoint ini
bisa dipakai membuat gateway memanggil upstream secepat pemanggil mau, dengan kredensial
operator dan eats rate limit provider. Daftar biasa tetap publik.

Katalog Codex bergantung pada generasi klien: `client_version` wajib, dan versi yang terlalu
tua menyembunyikan model yang sekarang ada (dengan `0.0.0` id `gpt-6-luna` tidak muncul sama
sekali; dengan `0.175.0` muncul). Sumber versinya berurutan: **user agent
`codex_cli_rs/x.y.z` yang dilaporkan akun itu sendiri** (dipakai traffic nyata, jadi versi
generasi yang memang ditanyakan), lalu **rilis terbaru yang published** (dicari di npm
registry oleh `manage.py refresh_cli_versions`, tiap jam di `docker/cron.sh`), lalu
`GATEWAY_CHATGPT_CLIENT_VERSION` (default `1.0.0`) sebagai nilai akhir kalau gateway tidak
bisa menjangkau registry. Versi hardcode yang dipakai sebagai nilai awal saja akan diam-diam
kedaluwarsa, dan versi kedaluwarsa menyembunyikan model yang memang termasuk paket.

Entri dengan `visibility: "hide"` pada akun ChatGPT (`gpt-reserve`, `codex-auto-review`, dan
`gpt-5.6-terra` di plan gratis) tidak didaftarkan walaupun request eksplisit ke id itu masih
dilayani upstream: itu model internal, bukan pilihan untuk orang. Deprecation Anthropic dan
model non-chat (embedding) juga dibuang. Kalau semua katalog gagal dibaca, daftar jatuh ke
model yang pernah dilayani akun (`observed`) lalu model di settings (`default`), tanpa
timestamp karangan.

**Model yang ditolak semua akun berhenti diiklankan, per kelas klien.** Katalog provider bukan
pernyataan paket: token langganan Claude mendaftarkan `claude-opus-4-6` di `GET /v1/models`
lalu menolaknya saat dipanggil. Jadi tiap penolakan dicatat per akun **dan per kelas klien**
(`entitlement`, `GATEWAY_MODEL_REFUSAL_TTL_SECONDS` = 6 jam): `cli` (Claude Code sendiri)
atau `third_party` (agen lain seperti Hermes). Kelas klien ditentukan dari **deklarasi di
body**, bukan dari header: Anthropic sendiri membatasi akses model token langganan pada
`system: [{"type": "text", "text": "You are a Claude agent, built on Anthropic's Claude Agent
SDK."}]`, dan header tidak berpengaruh (setiap header yang ditambahkan satu per satu tetap
dijawab 200).
Header `claude-cli/...` atau `x-app: cli` tetap dibaca sebagai petunjuk, tapi **kelas yang
ditulis ke catatan penolakan hanya boleh `cli` kalau body-nya memuat deklarasi itu** atau
kalau provider sendiri yang menyebutanggil pihak ketiga. Kalau tidak, kelasnya `third_party`.

Alasannya: kelas yang tercatat itu menentukan **apa yang dilihat pemanggil lain**, jadi
kalau bisa dipilih sendiri lewat header, satu agen bisa menulis catatan penolakan terhadap
kelas `cli` dan menyembunyikan model dari Claude Code sungguhan, yang paketnya memang
menakup. Penolakan yang provider nyatakan sendiri ("Third-party apps now draw from your
extra usage") menang atas klaim klien, karena itu provider bicara tentang pemanggil yang
dia lihat.

`GET /api/v1/models` membuang sebuah id hanya kalau **semua** akun yang mendaftarkannya sudah
menolaknya **untuk kelas klien si pemanggil**. Itu penting karena penolakan "third-party apps"
memang tidak berlaku untuk Claude Code: di mesin ini klien `third_party` melihat 12 model
Claude sementara Claude Code tetap melihat 13. Daftar ini GET, jadi tidak ada body untuk
dibaca deklarasinya: pemanggil yang mengklaim kelas `cli` lewat header hanya dapat kelas itu
**jika membawa client key**, karena daftar ini yang menentukan apa yang boleh dilihat
pemanggil, jadi klaimnya harus ditopang kredensial. Satu akun terbatas tidak menyembunyikan
model yang akun lain bisa layani, dan begitu model itu menjawab `200` lagi, catatan
penolakannya langsung dihapus tanpa operator menyentuh apa pun.

**Daftar itu juga dipersempit ke pool yang bisa dipakai pemanggilnya.** Satu daftar berisi dua
pool membuat klien OpenAI-compatible (Hermes, SDK OpenAI) memilih id Claude lalu ditolak saat
relay, jadi pool ditentukan dari header: klien Anthropic selalu mengirim `anthropic-version`
(dan `x-api-key` kalau pakai key), klien OpenAI hanya `Authorization`. Hasilnya: klien OpenAI
hanya melihat model `owned_by=openai`, klien Anthropic hanya model Claude, dan pemanggil tanpa
header apa pun (mis. `curl` manual) melihat semuanya. Path tidak bisa dipakai untuk membedakan
karena base `.../api` (Anthropic) dan `.../api/v1` (OpenAI) sama-sama berakhir di
`/api/v1/models`. Override: `?provider=anthropic`, `?provider=openai`, atau `?provider=all`.

**Model menentukan pool, bukan cuma endpoint.** Kalau sebuah id tetap datang ke endpoint pool
lain (klien yang ngotot, atau daftar yang sudah di-cache sebelum akun berubah), request dijawab
`400` dengan pesan yang menyebut pool pemiliknya dan endpoint yang benar, bukan diteruskan ke
akun pool lain (yang dulu berujung `The 'claude-sonnet-5-5' model is not supported when using
Codex with a ChatGPT account`). Pemilik ditentukan dari peta `gw:models:owners` yang diisi
katalog, lalu dari prefix id (`claude-*` vs `gpt-*`/`codex-*`) sebagai cadangan. Karena pool
ditentukan dulu, strategi apa pun (termasuk `round_robin`) hanya memutar akun di dalam pool
model itu.

### Batasan backend Codex

Akun `chatgpt_oauth` hanya dilayani `chatgpt.com/backend-api/codex/responses`, dan endpoint itu
menolak tiga hal yang wajar dikirim klien biasa. Ketiganya sudah dinormalkan di
dialect OpenAI:

| Ditolak Codex | Jawaban upstream | Yang dikirim gateway |
|---|---|---|
| `store` tidak `false` | `{"detail":"Store must be set to false"}` | selalu `store: false` |
| `input` berupa string | `{"detail":"Input must be a list"}` | dibungkus jadi satu item `input_text` |
| request tanpa stream | `{"detail":"Stream must be set to true"}` | selalu `stream: true`, lalu SSE-nya dilipat kembali jadi satu dokumen JSON untuk klien non-stream |

Pelipatan itu memakai event `response.completed`, yang sudah membawa objek respons utuh, jadi
tidak ada akumulasi delta manual. Untuk `/chat/completions` hasilnya lalu diterjemahkan ke
bentuk `chat.completion` seperti biasa.

## Beberapa akun ChatGPT {#chatgpt-multi-account}

Dua hal berbeda bisa membuat akun ChatGPT berhenti jalan, dan keduanya berakar di luar
gateway.

**Login kedua mematikan akun pertama.** `codex login` mencabut grant yang sedang aktif
sebelum membuka browser (`codex-rs/cli/src/login.rs` memanggil `logout_with_revoke`, yang
menggirim `refresh_token` ke `https://auth.openai.com/oauth/revoke`). Jadi login akun kedua
di `~/.codex` yang sama akan membuat akun pertama menjawab `401`. Solusinya: satu
`CODEX_HOME` per akun.

```bash
# akun kedua: home sendiri, jadi tidak mencabut akun pertama
mkdir -p ~/.config/open-gateway/codex-homes/acc2
CODEX_HOME=~/.config/open-gateway/codex-homes/acc2 codex login

# file yang dipaste ke halaman Accounts
cat ~/.config/open-gateway/codex-homes/acc2/auth.json
```

**Access token hanya hidup 10 hari.** Claims `iat` dan `exp` pada token langganan
berjarak 10 hari. Kalau yang dipaste cuma `access_token`, akun itu mati sendiri setelah 10
hari. Karena itu halaman Accounts menerima **seluruh file `auth.json`**, yang juga
membawa `refresh_token`. Gateway menyimpannya terenkripsi (sama seperti access token) dan
memperbaruinya sendiri lewat `POST https://auth.openai.com/oauth/token`
(`grant_type=refresh_token`, `client_id=app_EMoamEEZ73f0CkXaXp7hrann`, body JSON).

Perpanjangan berjalan di tiga tempat:

| Kapan | Yang terjadi |
|---|---|
| `manage.py refresh_chatgpt_tokens` (tiap 30 menit) | access token yang akan kedaluwarsa diperpanjang sebelum kedaluwarsa |
| Request yang mendapat `401` | satu kali refresh lalu retry, sebelum akun itu diparkir |
| Tombol "Refresh token" di halaman akun | refresh manual untuk satu akun |

Kalau refresh ditolak issuer (`refresh_token_invalidated`), grant-nya memang habis: login
lagi di Codex lalu tempel ulang `auth.json`. Akun seperti itu diparkir seperti biasa, karena
retry tidak akan menolong.

Yang tidak bisa diperbaiki gateway: `codex logout` juga mencabut `refresh_token`, jadi akun
yang di-logout dari Codex harus di-login ulang.

## Json management API

Semua endpoint di bawah ini menerima session login **atau** header `X-Admin-Token`
sesuai `GATEWAY_ADMIN_API_TOKEN`.

```
GET/POST            /admin/api/accounts/
GET/PATCH/DELETE    /admin/api/accounts/{id}/
POST                /admin/api/accounts/{id}/probe/
POST                /admin/api/accounts/{id}/health/
GET/POST            /admin/api/health/                        + all=true untuk memeriksa semua akun
POST                /admin/api/accounts/{id}/clear-cooldown/
GET/PATCH           /admin/api/routing/
GET/POST            /admin/api/client-keys/
POST                /admin/api/client-keys/{id}/revoke/
GET                 /admin/api/calls/            + filter client, model, effort, token, status, q, date_from, date_to, page
GET                 /admin/api/calls/{id}/
GET                 /admin/api/analysis/
GET                 /admin/api/analysis/trend-daily/ | trend-hourly/ | token-timeline/ | limit-trend/
POST                /admin/api/analysis/probe-limits/
```

## Test

```bash
uv run pytest
```

434 test tanpa dependency eksternal: cache in-memory, upstream di-mock lewat
`httpx.MockTransport`. Cakupannya termasuk failover SSE, translasi
Chat-Completions/Responses, tombstone revoke key, strategi routing, snapshot/probe/purge,
JSON API, seluruh halaman konsol, jalur ASGI (regresi `sync_to_async` bertingkat), dan
CSRF-exempt untuk klien non-browser.

Development: jalankan `uv run uvicorn config.asgi:application --reload`. Tanpa `--reload`,
cache template Django membuat perubahan `.html` tidak terlihat sampai proses di-restart.

## Deployment

```bash
export DJANGO_SECRET_KEY="$(openssl rand -hex 32)"
export GATEWAY_ENCRYPTION_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
export GATEWAY_ADMIN_API_TOKEN="$(openssl rand -hex 24)"
docker compose up -d --build
```

`DJANGO_DEBUG=0` menyalakan secure cookie otomatis. `DJANGO_SECURE_SSL_REDIRECT` dan
`DJANGO_HSTS_SECONDS` sengaja opt-in karena TLS biasanya diterminasi di reverse proxy.

Service: `web` (uvicorn, ASGI) + `cron` (tugas terjadwal) + `db` (Postgres 17) + `redis`.

### Bentuk image

Dua stage: builder pakai `uv` untuk membuat virtualenv, runtime hanya berisi virtualenv itu
dan source. Tidak ada toolchain Node di dalam image (stylesheet-nya sudah di-commit), tidak
ada pip cache, dan proses berjalan sebagai user non-root (`gateway`, uid 1001) tanpa shell.
Healthcheck image memanggil `/healthz`.

### Beban dan biaya

- `WEB_CONCURRENCY` (default 2): jumlah worker. Tiap worker punya cache pool sendiri dan
  koneksi Redis sendiri, jadi ini mengikuti jumlah core, bukan jumlah request.
- `--limit-concurrency` (default 512): batas koneksi konkuren per worker. Lewat itu klien
  dapat 503 dan mencoba lagi, bukan menunggu sampai timeout-nya sendiri habis.
- `--limit-max-requests` (default 10000): worker di-restart setelah ribuan request, supaya
  memori dari stream yang panjang tidak menumpuk terus.
- `--backlog` 2048 dan keep-alive 75 detik: koneksi idle ditutup supaya tidak menahan
  slot untuk koneksi ke upstream yang sudah tidak aktif.
- Connection pool Postgres per worker (`DATABASE_POOL_MAX_SIZE`, default 8) dengan
  `CONN_HEALTH_CHECKS`, jadi koneksi yang ditutup server saat idle tidak jadi 500 acak.
- Redis tanpa persistensi, `--maxmemory 128mb allkeys-lru`: isinya cache dan counter,
  kehilangan Redis hanya kehilangan satu jendela cache.
- Batas resource per service (`WEB_CPUS`, `WEB_MEMORY`, `DB_CPUS`, `DB_MEMORY`, ...) sebagai
  plafon, bukan alokasi: gateway yang menganggur hanya memakai memori satu proses Python
  yang menganggur.

Setelan ini bisa dikecilkan kalau kotak kecil: `WEB_CONCURRENCY=1`,
`WEB_LIMIT_CONCURRENCY=128`, `DATABASE_POOL_MAX_SIZE=4`, `REDIS_MAXMEMORY=64mb`.

Naikkan `WEB_CONCURRENCY` sesuai beban; pool akun di-cache 30 detik per proses dengan
version counter di Redis, jadi perubahan CRUD langsung terlihat tanpa restart.

### Setelah restart

Migrasi jalan sekali di container `web` sebelum worker-nya start; `cron` menunggu skema
ada, jadi tidak ada dua container berlomba Apply migrasi yang sama. `DATABASE_URL` dan
`REDIS_URL` sudah diarahkan ke service internal compose. Di luar compose (VPS biasa),
isi keduanya manual:

```bash
DATABASE_URL=postgres://gateway:gateway@127.0.0.1:5432/gateway
REDIS_URL=redis://127.0.0.1:6379/0
```

## Keamanan

- Token akun upstream dienkripsi AES (Fernet) dengan `GATEWAY_ENCRYPTION_KEY`. Kalau ENV
  itu kosong, key diturunkan dari `DJANGO_SECRET_KEY` dan sebuah warning dicatat; jangan
  pakai mode itu untuk token nyata.
- API key klien hanya disimpan sebagai `sha256`. Yang tersisa untuk ditampilkan hanya
  prefix 12 karakter.
- Redis tidak pernah menyimpan token mentah: cache pool berisi objek terdekripsi di
  memori proses, sedangkan Redis hanya menyimpan version counter.
- Revoke key menulis tombstone lebih dulu baru menghapus cache, supaya key yang dicabut
  tidak sempat hidup lagi selama sisa TTL 60 detik.
- Log, Redis, tabel audit, dan UI hanya memakai `token_fingerprint` (sha256[:16]) dan
  `token_label` (`<12 awal>...<4 akhir>`).

## Penggunaan yang wajar

Gateway ini meneruskan permintaan ke akun milik Anda sendiri, jadi **Anda** yang
bertanggung jawab atas kepatuhan terhadap ketentuan layanan Anthropic dan OpenAI atas
token langganan atau API key yang Anda pakai. Repo ini tidak menyediakan kredensial, tidak
membypass kuota, dan tidak memalsukan identitas: memakai akun orang lain hanya untuk
mengurangi rate limit, atau memalsukan identitas klien untuk mendapat attribut biaya yang
bukan haknya, berarti Anda melanggar ketentuan layanan itu.

Dua hal yang secara sengaja tidak dikerjakan di sini, dan sebaiknya tetap begitu:

- **Gateway tidak memalsukan deklarasi klien.** Klien pihak ketiga yang mengirim blok
  `system` dengan gaya "You are a Claude agent, built on Anthropic's Claude Agent SDK"
  ditolak Anthropic dengan 429 atau 400 extra usage, dan gateway meneruskan jawaban itu
  apa adanya, bukan menirukan blok itu untuk lolos. Menirunya berarti membebankan pemakaian
  ke langganan yang memang tidak mencakup.
- **Token langganan dipakai apa adanya.** Akun yang dianggap tidak entitled oleh penyedia
  akan ditolak oleh penyedia, bukan oleh gateway.

Kalau Anda hanya memakai akun dan API key milik Anda sendiri, dengan penggunaan yang
wajar, repo ini adalah alatnya.

## Catatan penyimpangan dari `docs/`

- Skema docs memakai tabel `claude_account`. Karena routing, cooldown, rate-limit, dan
  audit identik untuk kedua provider, akun disimpan di satu tabel `UpstreamAccount`
  dengan kolom `provider`. Semua kolom lain dari dokumen tetap ada, ditambah `base_url`
  opsional.
- Tabel audit bernama `ProxyCall` (setara `llm_proxy_call`) dengan tambahan kolom
  `provider`.
- Kolom `limit_5h_*` / `limit_weekly_*` dipakai untuk dua window pertama tiap provider.
  Untuk OpenAI itu berarti `tokens` dan `requests`, labelnya diganti di UI
  (`tokens/min`, `req/min`).
- Belum masuk scope tahap ini (sengaja): policy akses per karyawan, gate blokir
  model/effort, last-token weekly cap, distribusi binary CLI, dan self-service karyawan.
- Payload klien tidak pernah diubah untuk Anthropic. Untuk akun ChatGPT, request
  `/chat/completions` memang harus diterjemahkan karena backend Codex hanya menerima
  bentuk Responses API.

## Lisensi

MIT, lihat [`LICENSE`](LICENSE). Kode di repo ini boleh dipakai, dimodifikasi, dan
didistribusikan ulang dengan tetap menyebut asalnya.
