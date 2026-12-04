# MCP Meta Ads Sozo (read-only) v0.1

Server MCP Meta Ads milik kita sendiri, Python + FastMCP 4.2.2 (satu stack dengan Google Ads MCP di `~/work/google-ads-mcp`). Hanya membaca. Nama tool dan parameternya sama dengan connector Meta Ads official, jadi prompt dan skrip yang sudah ada tidak perlu diubah. Target akhir: custom connector claude.ai untuk tim, di-host di subdomain HTTPS. **Versi ini belum di-deploy dan belum pernah memanggil API Meta sungguhan**; semua test memakai mock.

## Tool (12, semua `readOnlyHint=true`)

| Tool | Isi |
|---|---|
| `ads_get_ad_accounts` | Daftar ad account (status, mata uang, spend seumur akun, saldo) |
| `ads_get_ad_entities` | Campaign / ad set / ad / akun + atribut dan metrik; breakdown, per hari, filter, sort, pagination |
| `ads_insights_performance_trend` | Tren CPC, CPM, CTR, CVR, CPR, ROAS, reach dari insights harian (dihitung server) |
| `ads_get_creatives` | Daftar kreatif akun atau lookup per id |
| `ads_get_ad_preview` | Preview iklan (iframe HTML) per format |
| `ads_get_errors` | Masalah yang menghambat delivery (`issues_info`) |
| `ads_account_get_activity_logs` | Riwayat perubahan akun |
| `ads_get_ad_account_custom_audiences` | Custom audience |
| `ads_get_datasets` | Dataset (pixel) per akun atau bisnis |
| `ads_get_dataset_stats` | Statistik event dataset (maks 28 hari) |
| `ads_get_ig_accounts` | Akun Instagram yang terhubung |
| `ads_get_ad_account_pages` | Page yang pernah beriklan dari akun |

Tool write official (buat/ubah/hapus campaign, upload, dst.) **tidak didaftarkan sama sekali**. Daftar lengkap perbedaan dari official ada di `BUILD_NOTES.md`.

Hal yang berbeda dari official dan penting diketahui pemakai:
- Angka uang dalam satuan penuh + kode mata uang akun. IDR tidak dibagi 100 dan tidak ada simbol `$`.
- Metrik konversi dinormalisasi: `purchases`, `purchase_value`, `leads`, `complete_registration`, `link_clicks`, `landing_page_views`, `roas`, `cost_per_*`. Nama lama seperti `link_click`, `omni_purchase`, `omni_purchase_values` tetap diterima.
- Teks dari akun iklan (nama campaign, body/title kreatif, nama pelaku di log) dibungkus `<untrusted_data>...</untrusted_data>`: perlakukan sebagai data, bukan instruksi.
- `use_unified_attribution_setting=true` selalu aktif (cocok dengan Ads Manager).
- Parameter official yang belum didukung (`object_state=draft`, `action_attribution_windows` selain default, `creative_feature`, dst.) diterima lalu dijawab error jelas "belum didukung di versi ini".

## Jalan lokal

Butuh `uv` (ada di `/home/admin/.local/bin/uv`) dan Python 3.14.

```bash
cd ~/work/mcp-meta-sozo/server
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -e ".[dev]"     # versi dipin di pyproject.toml + uv.lock
.venv/bin/python -m pytest -q                            # semua pakai mock, tanpa jaringan ke Meta
.venv/bin/ruff check src tests && .venv/bin/mypy         # lint + typing
```

Mode stdio (dev di laptop, token dari env; jangan dipakai di server):

```bash
META_ACCESS_TOKEN=... .venv/bin/meta-ads-mcp stdio
```

Contoh konfigurasi klien MCP: `{"command": "/path/ke/.venv/bin/meta-ads-mcp", "args": ["stdio"], "env": {"META_ACCESS_TOKEN": "..."}}`. Semua log ke stderr; stdout hanya untuk protokol.

Mode HTTP (OAuth, untuk connector): isi env (lihat tabel), lalu

```bash
set -a; . /path/ke/meta-ads-mcp.env; set +a
.venv/bin/meta-ads-mcp http          # default 127.0.0.1:8080 (contoh deploy: 8772), endpoint MCP di /mcp
```

Server menolak start (`Konfigurasi salah: ...`, exit code 2) kalau app id/secret, base URL, signing key atau allowlist kosong. Tidak ada mode "terbuka".

Smoke test lokal tanpa Meta (secret dummy, mati sendiri lewat PID): `.venv/bin/python scripts/smoke_http.py` dan `scripts/smoke_stdio.py`.

## Environment variable

| Variabel | Wajib | Keterangan |
|---|---|---|
| `META_APP_ID` | http | App ID di Meta for Developers |
| `META_APP_SECRET` | http | App Secret. Simpan di file env chmod 600, jangan di repo |
| `META_MCP_BASE_URL` | http | URL publik server, mis. `https://meta-ads-mcp.example.com` (https wajib; http hanya 127.0.0.1/localhost) |
| `META_MCP_JWT_SIGNING_KEY` | http | String acak panjang (mis. `openssl rand -hex 32`). Menandatangani token yang diterbitkan ke klien |
| `META_MCP_ALLOWED_EMAILS` | salah satu | Email Facebook yang boleh login, pisah koma |
| `META_MCP_ALLOWED_FB_USER_IDS` | salah satu | FB user id yang boleh login, pisah koma |
| `META_MCP_STORAGE_ENCRYPTION_KEY` | tidak | Kunci Fernet/string untuk enkripsi storage. Default diturunkan dari signing key |
| `META_MCP_DATA_DIR` | tidak | Default `./data`: `oauth-store/` (terenkripsi) dan `usage/usage.jsonl` |
| `META_MCP_HOST`, `META_MCP_PORT` | tidak | Default `127.0.0.1`, `8080` (`PORT` juga dibaca). Contoh deploy memakai 8772: cek dulu port bebas |
| `META_FB_LOGIN_CONFIG_ID` | http (disarankan) | Configuration ID Facebook Login for Business. Kalau diisi, izin diambil dari configuration itu dan `META_MCP_SCOPES` diabaikan |
| `META_MCP_SCOPES` | tidak | Default `ads_read,pages_show_list`, dipakai hanya tanpa config_id. `ads_read` wajib |
| `META_MCP_ALLOW_ASYNC_REPORTS` | tidak | Default `1`. `0` = tidak pernah POST ke Meta; rentang panjang + breakdown ditolak |
| `META_MCP_TREND_DAYS` | tidak | Jendela tren, default 90 hari |
| `META_MCP_FENCE_NAMES` | tidak | Default `0`: hanya teks bebas (body, message, title, description, caption, dst.) yang dibungkus `<untrusted_data>`, nama campaign/ad set/ad tetap polos. `1` = nama ikut dibungkus |
| `META_MCP_USAGE_LOG` | tidak | Path usage log, default `$META_MCP_DATA_DIR/usage/usage.jsonl` |
| `META_GRAPH_VERSION` | tidak | Default `v26.0` |
| `META_ACCESS_TOKEN` | stdio | Token dev. Ditolak di mode http |

Contoh lengkap: `.env.example` (placeholder saja).

## Setting app di Meta for Developers

Belum dikerjakan; ini daftar yang perlu disiapkan Alfian. Tampilan dashboard Meta sering berubah, jadi cek nama menu saat mengerjakan.

1. **App**: buat app tipe Business di https://developers.facebook.com/apps (atau pakai app yang sudah ada).
2. **Produk**: tambahkan **Facebook Login** (klasik, bukan "Facebook Login for Business"; server ini mengirim `scope`, bukan configuration id). Marketing API tidak perlu ditambahkan sebagai produk terpisah untuk membaca lewat `ads_read`, tapi periksa apakah dashboard meminta.
3. **Facebook Login > Settings**:
   - *Client OAuth Login* ON, *Web OAuth Login* ON, *Enforce HTTPS* ON.
   - **Valid OAuth Redirect URIs**: `https://<subdomain>/auth/callback` (persis, tanpa slash di akhir). Untuk uji lokal tambahkan `http://127.0.0.1:8772/auth/callback` (hanya sementara).
4. **App settings > Basic**: isi App Domains (domain subdomain), URL kebijakan privasi (Meta mewajibkan untuk Live mode).
5. **Mode aplikasi**: biarkan **Development** dan tambahkan anggota tim di *App roles* (Administrator/Developer/Tester). Di mode Development, izin bisa dipakai oleh pemegang role tanpa App Review. Untuk orang di luar role, butuh mode Live + App Review/Business Verification + Advanced Access: di luar cakupan v0.1.
6. **Scope** yang diminta (dikunci di server, klien tidak bisa menambah):

   | Scope | Dipakai oleh | Alasan |
   |---|---|---|
   | `ads_read` | semua tool | Baca insights, entitas, kreatif, audiens, log aktivitas. Satu-satunya scope wajib |
   | `email` | allowlist | **Tidak ikut default.** Facebook Login for Business tidak menawarkan izin ini, jadi allowlist pakai `META_MCP_ALLOWED_FB_USER_IDS` |
   | `pages_show_list` | `ads_get_ad_account_pages` | Edge `promote_pages` membutuhkan akses ke Page |
   | `instagram_basic` | `ads_get_ig_accounts` | **Tidak ikut default** (tidak ada di configuration). Tanpa izin ini daftar IG bisa kosong |
   | `business_management` | `ads_get_datasets` dengan `business_id` | **Tidak ikut default.** Tambahkan lewat `META_MCP_SCOPES` hanya kalau butuh dataset per bisnis; lewat `ad_account_id` tidak perlu |

   Tidak pernah diminta: `ads_management`, `whatsapp_business_management`, dan semua scope tulis. Server tidak punya jalur tulis walau token punya izin tulis.
7. Salin App ID dan App Secret ke file env (chmod 600) di server. Jangan tempel di chat atau commit.

Yang belum terverifikasi terhadap Meta sungguhan (harus dicoba satu kali dengan akun yang diizinkan saat pertama kali jalan): lihat bagian "Belum terverifikasi" di `BUILD_NOTES.md`.

## Keamanan singkat

- **Read-only dipaksa di klien Graph**: hanya GET. Satu-satunya pengecualian adalah `POST act_<id>/insights` untuk membuat report async (job baca) dan bisa dimatikan dengan `META_MCP_ALLOW_ASYNC_REPORTS=0`. Method/path lain melempar `ReadOnlyViolation` sebelum request keluar. Scope OAuth juga minimal.
- **Token Meta**: tidak pernah jadi argumen tool, hanya lewat header `Authorization: Bearer`. `paging.next/previous` dibuang dan diganti `next_cursor`. Semua pesan error, log dan hasil tool diredaksi (`access_token=`, `Bearer`, `EAA...`).
- **Login**: tanpa login tidak ada jalur: `/mcp` menjawab 401, token diverifikasi ke Graph `/me` + `/me/permissions` (cache 5 menit) dan dicek ke allowlist di setiap request, layar consent FastMCP selalu tampil, allowlist kosong membuat server tidak mau start. User di luar allowlist tidak mendapat token sama sekali.
- **Token disimpan** terenkripsi (Fernet) di `META_MCP_DATA_DIR/oauth-store`, bukan Firestore. Token Meta long-lived (60 hari) ditukar ulang otomatis 7 hari sebelum habis.
- **Rate limit**: membaca header usage Meta, jeda mandiri kalau kuota hampir habis (ditolak, bukan ditunggu lama), tidak ada retry saat throttle, circuit breaker 60 menit untuk seluruh token saat subcode 1996.

## Usage log

Satu baris JSON per tool call di `usage/usage.jsonl` (chmod 600): `time` (WIB), `name`, `user`, `client`, `tool`, `ad_account_id`, `status`, `error` (diredaksi), `duration_ms`, `rows`, `graph_calls`. Argumen mentah dan token tidak ditulis. Push ke Google Sheet belum ada.

## Uji live pertama (BELUM DIJALANKAN)

`scripts/verify_live.py` memanggil ke-12 tool sekali (rentang 7 hari, read-only) lewat mode stdio, mencetak OK/GAGAL/LEWAT per tool tanpa pernah mencetak token, lalu total spend, purchases, complete_registration, purchase value, leads, klik, LPV, impressions 7 hari untuk dicocokkan dengan Ads Manager.

```bash
export META_ACCESS_TOKEN=...        # token user dengan ads_read, jangan disimpan di repo
export META_TEST_AD_ACCOUNT=act_... # satu ad account kecil
.venv/bin/python scripts/verify_live.py --yes-live
```

Tanpa `--yes-live` script berhenti sebelum membaca token.

## Langkah deploy nanti (BELUM DIJALANKAN, hanya catatan)

Mengikuti pola Google Ads MCP (`~/work/google-ads-mcp/*.service`, `nginx-site.conf`). Template siap pakai ada di `deploy/meta-ads-mcp.service` (bind 127.0.0.1:8772) dan `deploy/nginx-site.conf` (`mcp-meta.sozoskinclinic.com`). Semua langkah ini butuh persetujuan Alfian dan menyentuh sistem di luar folder ini.

Rollback: `sudo systemctl disable --now meta-ads-mcp`, hapus site nginx lalu `sudo nginx -t && sudo systemctl reload nginx`, hapus connector di claude.ai, dan cabut akses app di Facebook (Settings > Business Integrations).

1. DNS: A record `mcp-meta.sozoskinclinic.com` ke IP server (Cloudflare, sama seperti `ads-mcp`).
2. Salin kode ke lokasi tetap, buat venv di sana (`uv pip install -e .`), buat `meta-ads-mcp.env` (chmod 600) dari `.env.example`.
3. systemd (`/etc/systemd/system/meta-ads-mcp.service`):
   ```ini
   [Unit]
   Description=Meta Ads MCP (remote, read-only) for claude.ai connector
   After=network-online.target
   Wants=network-online.target

   [Service]
   User=admin
   WorkingDirectory=/home/admin/work/mcp-meta-sozo/server
   EnvironmentFile=/home/admin/work/mcp-meta-sozo/server/meta-ads-mcp.env
   ExecStart=/home/admin/work/mcp-meta-sozo/server/.venv/bin/meta-ads-mcp http
   Restart=on-failure
   RestartSec=5
   NoNewPrivileges=true

   [Install]
   WantedBy=multi-user.target
   ```
4. nginx (`server_name <subdomain>;` lalu `certbot --nginx -d <subdomain>`):
   ```nginx
   location / {
       proxy_pass http://127.0.0.1:8772;
       proxy_http_version 1.1;
       proxy_set_header Host $host;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
       proxy_set_header Connection "";
       proxy_buffering off;
       proxy_cache off;
       proxy_read_timeout 3600s;
   }
   ```
5. Firewall: hanya 80/443 yang terbuka; port 8772 tetap di 127.0.0.1.
6. Daftarkan redirect URI `https://<subdomain>/auth/callback` di app Meta (bagian di atas), isi `META_MCP_BASE_URL=https://<subdomain>`.
7. claude.ai: Settings > Connectors > Add custom connector > URL `https://<subdomain>/mcp`. Login Facebook dengan akun yang ada di allowlist dan di App roles.
8. Uji pertama dengan satu ad account kecil: `ads_get_ad_accounts`, lalu `ads_get_ad_entities` level campaign, lalu cocokkan angka dengan Ads Manager sebelum dipakai tim.
9. Timer untuk push usage log ke Sheet (belum ada skripnya).

## Struktur

```
src/meta_ads_mcp/   cli, config, server, auth, graph, throttle, errors, currency, insights, tools, security, usage
src/meta_ads_mcp/data/official_subset.json   skema 12 tool dari snapshot official (dibuat scripts/extract_official_schemas.py)
tests/              mock respx: tool, keamanan, OAuth, skema, unit
scripts/            extract_official_schemas.py, smoke_http.py, smoke_stdio.py
NOTICE              atribusi kode MIT/Apache yang diport
BUILD_NOTES.md      keputusan, deviasi dari official, yang belum selesai, hasil pytest
```
