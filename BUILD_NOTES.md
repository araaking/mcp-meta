# BUILD_NOTES v0.1 (4 Des 2026)

Status: server jalan dan teruji dengan mock. **Belum pernah menyentuh API Meta sungguhan, belum deploy.** Spesifikasi: `../BUILD.md`. Analisa repo: `../analysis/00-ringkasan.md`.

## Hasil pengujian

`.venv/bin/python -m pytest -q` (respx, tanpa jaringan ke Meta):

```
........................................................................ [ 94%]
....                                                                     [100%]
76 passed in 12.75s
```

Rincian: `test_tools.py` 27 (12 tool masing-masing minimal satu test sukses + perilaku khusus), `test_safety.py` 18, `test_auth.py` 17, `test_schemas.py` 6, `test_units.py` 8. Lulus 76, gagal 0.

Yang diwajibkan BUILD.md dan test-nya:

| Wajib | Test |
|---|---|
| Tiap tool minimal 1 sukses | `test_tools.py` (12 tool) |
| Redaksi token | `test_token_redacted_in_graph_error_message`, `test_token_not_in_network_error`, `test_token_redacted_even_if_graph_echoes_it_in_data`, `test_token_never_in_usage_log`, `test_redact_patterns` |
| Token hanya di header Authorization | `test_token_only_in_authorization_header` |
| Paging dibuang, diganti cursor | `test_ad_accounts_success_idr_not_divided_and_paging_stripped`, `test_strip_paging_keeps_cursors_only` |
| IDR tidak dibagi 100 | `test_ad_accounts_success_idr...`, `test_ad_entities_budget_idr_whole_units_usd_hundredths`, `test_idr_never_divided_by_100` (USD tetap dibagi 100) |
| Throttle tidak di-retry | `test_throttle_is_not_retried` (retries=3, panggilan Graph tetap 1) |
| Circuit breaker 1996 | `test_circuit_breaker_opens_on_subcode_1996` (setelah itu 0 request baru ke Meta, untuk tool lain juga) |
| OAuth menolak tanpa login | `test_mcp_endpoint_rejects_without_login`, `test_authorize_without_registered_client_never_issues_code`, `test_authorize_registered_client_shows_consent_not_auto_approve`, `test_http_mode_refuses_to_start_without_login_config`, `test_verifier_denies_user_not_on_allowlist`, `test_token_not_issued_for_user_outside_allowlist` |
| Tool write tidak terdaftar | `test_exactly_the_twelve_read_tools_are_registered`, `test_write_tools_of_official_are_not_registered` (dibandingkan dengan 116 tool snapshot), `test_graph_client_is_get_only` |

Uji tambahan: skema tool identik dengan snapshot (nama parameter, tipe, enum, required), guardrail insights, normalisasi actions, report async dua langkah + cursor lanjutan, tren, fencing konten untrusted, enkripsi storage di disk, penerbitan token end-to-end (mock), akses dicabut saat email keluar dari allowlist.

Pemeriksaan mutasi manual (kode dirusak sementara, lalu dipulihkan): IDR dibagi 100, paging tidak dibuang, circuit breaker tidak dibuka, dan token bocor lewat header lain, semuanya membuat test gagal.

Lainnya: `ruff check src tests` bersih, `mypy` (disallow_untyped_defs) bersih untuk 13 file sumber, tidak ada `print(` di `src/`. Smoke test sungguhan di 127.0.0.1 (secret dummy, proses dimatikan lewat PID sendiri, port 18765): `POST /mcp` tanpa login 401 dengan `WWW-Authenticate`, discovery OAuth benar, `/authorize` klien tak terdaftar 400, klien terdaftar diarahkan ke halaman consent (bukan langsung ke Facebook), secret tidak muncul di log. Smoke stdio: 12 tool terdaftar, semua `readOnlyHint=true`, stdout bersih.

## Keputusan

1. **Satu stack dengan Google Ads MCP**: FastMCP 4.2.2, `OAuthProxy` (provider kustom `MetaProvider`), storage filetree + Fernet, middleware usage log JSONL, subscriptions/listen shim (semua dari pola `~/work/google-ads-mcp`).
2. **Skema dari official, bukan dari repo lain**: `data/official_subset.json` dibuat oleh `scripts/extract_official_schemas.py` dari `official_tools_20261204.json`. Nama, tipe, enum, required identik. Deskripsi tool ditulis ulang (isi official memuat `next_actions`, `ads_get_field_context`, scorecard yang tidak ada di sini). Deskripsi 5 parameter metadata (`advertiser_request` dst.) diperpendek.
3. **Read-only berlapis**: tool write tidak ada, klien Graph hanya GET (kecuali satu POST report async, lihat "Butuh keputusan"), scope OAuth `ads_read` + yang perlu saja.
4. **Facebook tidak punya refresh token.** Solusi: setelah login, token short-lived ditukar ke long-lived 60 hari (`fb_exchange_token`); "refresh token" internal berisi token itu + waktu habisnya; `token_expiry_threshold_seconds=7 hari` membuat FastMCP menukar ulang saat sisa kurang dari 7 hari (kalau masih lebih, tidak menyentuh Meta). Klien claude.ai hanya memegang JWT FastMCP, tidak pernah token Meta.
5. **Login ditutup di dua titik**: saat penerbitan token (`exchange_authorization_code`, user di luar allowlist ditolak dan kode dihanguskan) dan di setiap request (`verify_token` ke Graph `/me` + `/me/permissions`, cache 5 menit). Cabut akses = hapus dari env allowlist + restart; paling lambat efektif setelah cache 5 menit.
6. **Scope dikunci server** lewat `extra_authorize_params` (dipisah koma seperti byadsco), klien tidak bisa menambah. Default `ads_read,email,pages_show_list,instagram_basic`; `business_management` opsional.
7. **Guardrail rentang panjang**: rentang > 92 hari dengan breakdown/per hari otomatis lewat report async; kalau async dimatikan, ditolak dengan pesan jelas. Rentang > 37 bulan selalu ditolak.
8. **Fencing**: string pada kunci teks bebas (`name`, `campaign_name`, `body`, `title`, `description`, `message`, `text`, `actor_name`, `extra_data`, `username`, dst.) dibungkus `<untrusted_data>`; tag penutup palsu di dalam teks dinetralkan. Konsekuensi: skrip yang mencocokkan nama campaign harus membuang pembungkus.
9. **Uang**: angka dari Meta yang berformat minor unit (budget, bid, saldo akun, spend cap) dikonversi dengan tabel offset (IDR, JPY, KRW, VND, dst. satuan penuh); angka insights (spend, cpc, cpm) tidak disentuh. Mata uang tak dikenal: nilai mentah dengan catatan, tidak ditebak.
10. **Normalisasi actions**: ambil `action_type` pertama yang ada menurut prioritas, tidak dijumlah (hindari hitung ganda omni + pixel). Purchases: `omni_purchase` > `purchase` > `offsite_conversion.fb_pixel_purchase`. Leads: `lead` > `offsite_conversion.fb_pixel_lead` > `onsite_conversion.lead_grouped`. Registrasi: `omni_complete_registration` > ... Klik tautan: `link_click` (cadangan `inline_link_clicks`). Prioritas ini perlu dicocokkan dengan Ads Manager (lihat "Belum terverifikasi").

## Deviasi dari official (per tool)

| Tool | Perbedaan |
|---|---|
| semua | Parameter metadata (`advertiser_request`, `advertiser_job`, `client_conversation_id`, `scheduled_task_run`, `after_answer_offer_report`, `show_suggested_actions`, `hide_ui`, `conversation_intent`, `conversation_topic`, `reporting_purpose`, `include_additional_context`) diterima dan **diabaikan** (hanya hint untuk sistem official; tidak mengubah hasil). Tidak ada `next_actions`, `scorecard`, atau UI card. Hasil berupa JSON terstruktur + teks JSON. Error memakai bahasa Indonesia. |
| `ads_get_ad_accounts` | Tambah `currency`, uang sebagai `{amount, currency}`. Tidak ada `is_queryable`. `limit` maks 100. Output `ad_accounts` + `next_cursor`. |
| `ads_get_ad_entities` | Belum didukung (error jelas): `object_state=draft`, `action_attribution_windows` selain `default`. `ads_get_field_context` tidak ada; field di luar daftar yang didukung ditolak dengan daftar pilihan. `amount_spent` = spend periode dari insights di semua level. Budget/bid dalam satuan penuh. Mode daftar (tanpa breakdown/per hari/sort) memberi satu baris per entitas; mode baris (breakdown, `time_increment` selain `all_days`, `sort`, filter metrik) langsung dari insights. Level `ad_account` tanpa filter/sort dan tanpa `cost_per_result` (sama seperti official). Default `limit` 50. |
| `ads_insights_performance_trend` | Hitung sendiri dari insights harian **90 hari terakhir** (env `META_MCP_TREND_DAYS`), bukan seluruh riwayat. Tanpa `entity_ids`/`analysis_level` = tren akun; dengan `analysis_level` tanpa `entity_ids` = 10 entitas dengan spend terbesar. Tipe `entity_ids` ditebak lewat `?metadata=1` kalau `analysis_level` kosong. Perbandingan minggu penuh terakhir vs sebelumnya. CPR memakai konversi = purchases + leads + complete_registration. Reach mingguan = jumlah reach harian (bukan unik). |
| `ads_get_creatives` | Field `images`, `page_id`, `child_attachments`, `description`, `dynamic_identity`, `partnership_ad_format`, `advantage_plus_creative_enhancements`, `image_template_id` belum didukung (error jelas). `display_link` dipetakan ke `link_destination_display_url`. |
| `ads_get_ad_preview` | `creative_feature` belum didukung. Format default `MOBILE_FEED_STANDARD` (official menurunkannya dari ad set). Satu format per panggilan. |
| `ads_get_errors` | Memakai `issues_info`. Id ad account: daftar ad dan ad set berstatus `WITH_ISSUES`/`DISAPPROVED`. Penolakan iklan (`ad_review_feedback`) belum. |
| `ads_account_get_activity_logs` | `result` berupa array JSON asli (official: string JSON). Filter `user_id` dikerjakan di server (post-filter). Loop paging internal sampai `limit`. |
| `ads_get_ad_account_custom_audiences` | `approximate_size` {lower_bound, upper_bound}. |
| `ads_get_datasets` | Wajib tepat satu dari `business_id`/`ad_account_id` (official memperbolehkan keduanya kosong). Hanya pixel, bukan dataset aplikasi. |
| `ads_get_dataset_stats` | `granularity=day` dijumlahkan di server dari bucket per jam (UTC). |
| `ads_get_ig_accounts` | Tanpa `page_id` pasangan Page. |
| `ads_get_ad_account_pages` | `leadgen_tos_accepted` selalu `null`. |

## Belum terverifikasi terhadap Meta sungguhan

Semuanya mengikuti dokumentasi/ingatan, tidak dites ke API. Harus dicoba sekali dengan akun yang diizinkan sebelum dipakai tim:

1. Facebook Login: `scope` dipisah koma di URL authorize; token endpoint menerima **POST** form (`code`, `redirect_uri`, `client_id`, `client_secret`); `fb_exchange_token` lewat POST form; `forward_pkce=False` (Facebook tidak diberi PKCE).
2. Respons `/me/permissions` dipakai untuk memeriksa `ads_read` granted; `/me?fields=id,name,email` mengembalikan email hanya kalau scope `email` diberikan dan user punya email.
3. Edge dan field: `/me/adaccounts` (field akun), `/act_X/promote_pages`, `/act_X/instagram_accounts` (field `profile_pic`), `/act_X/adspixels`, `/{business}/owned_pixels`, `/{pixel}/stats` (param `event`, `event_source`, `aggregation`), `/act_X/activities` (param `oid`, `category` huruf besar, `since`/`until` unix; scope yang dibutuhkan), `customaudiences` (`approximate_count_lower_bound/upper_bound`), `adcreatives`, `issues_info`, `/{id}/previews`.
4. Insights: field `results` / `cost_per_result` (bentuk list `[{indicator, values}]`) ada di API; `?ids=&metadata=1` mengembalikan `metadata.type`; `filtering` dengan `campaign.id`/`adset.id`/`ad.id` IN; `sort` sebagai array JSON; async report: `POST act_X/insights` -> `report_run_id`, poll `async_status` ("Job Completed"/"Job Failed"/"Job Skipped"), baca `/{id}/insights`.
5. Prioritas action_type (keputusan nomor 10) dan kecocokan angka `purchases`/`leads` dengan Ads Manager serta `nk_update.py`.
6. Apakah akun sungguhan mengirim header usage (`X-Business-Use-Case-Usage` dst.) sehingga limiter bekerja; format `estimated_time_to_regain_access` (menit) mengikuti kode byadsco.
7. Mode Development + App roles memadai untuk `ads_read`, `pages_show_list`, `instagram_basic` pada akun iklan tim (tanpa App Review). Kalau Meta meminta Advanced Access, itu pekerjaan di luar kode.
8. Versi Graph `v26.0` (dari BUILD.md) harus ada dan stabil.

## Belum selesai

- Deploy (systemd, nginx, DNS, certbot, firewall): hanya didokumentasikan di README, tidak dijalankan.
- Push usage log ke Google Sheet (belum perlu per BUILD.md); hanya JSONL lokal.
- Tool lain dari 116 official (catalog, lead gen, library iklan, field context, dll.) dan semua tool write: sengaja di luar v0.1.
- `object_state=draft`, attribution window tambahan, `creative_feature`, field kreatif tertentu, `ad_review_feedback`, dataset aplikasi, `page_id` pasangan IG, `leadgen_tos_accepted`.
- Revoke token ke Meta saat logout (hanya lokal), allowlist hot-reload (perlu restart), rotasi `META_MCP_JWT_SIGNING_KEY` (membuat semua klien login ulang).
- Test terhadap Meta sungguhan (sengaja dilarang). Belum ada test beban atau uji multi-user paralel.
- Statistik pemakaian per kuota Meta (`ads_rate_status` seperti byadsco) belum diekspos sebagai tool.

## Butuh keputusan Alfian

1. **Satu POST ke Meta untuk report async.** BUILD.md meminta klien Graph hanya GET sekaligus report async dua langkah; keduanya bertabrakan karena Meta membuat report run lewat `POST act_X/insights`. Saya mengizinkan tepat satu pengecualian di klien (path `act_<id>/insights`, tidak ada method/path lain, dites) dan itu default aktif. Alternatif: `META_MCP_ALLOW_ASYNC_REPORTS=0` untuk GET murni, dengan konsekuensi rentang > 92 hari + breakdown/harian ditolak (pakai potongan rentang). Pilih mana untuk produksi.
2. **Scope `pages_show_list` dan `instagram_basic` ikut default.** Mereka hanya untuk 2 tool kecil (Page dan akun IG). Kalau lebih nyaman hanya `ads_read`, set `META_MCP_SCOPES=ads_read,email` dan dua tool itu akan mengembalikan kosong/izin kurang.
3. **Fencing mengubah nilai nama** (`<untrusted_data>` di sekeliling nama campaign/ad). Aman untuk model, merepotkan untuk skrip. Kalau skrip seperti `nk_update.py` akan memakai server ini, perlu opsi env untuk mematikan fencing pada nama (belum dibuat) atau pembuangan pembungkus di sisi skrip.
4. **Mode Development vs Live** untuk app Meta (siapa saja yang akan login, apakah perlu orang di luar App roles).
5. **Port dan subdomain** (contoh 8772, `meta-ads-mcp.<domain>`) serta kapan boleh deploy.
6. **Pemetaan hasil ke Ads Manager** sebelum dipakai tim: perlu satu sesi pencocokan angka (poin 5 di "Belum terverifikasi").

## Lingkungan

- Dibuat hanya di `~/work/mcp-meta-sozo/server/`. Yang di luar folder itu: cache `uv` (unduhan dependency) dan file sementara test/smoke di `~/.hermes/cache/scratch` (TMPDIR, dipangkas otomatis).
- Tidak ada token/secret server yang dipakai (`~/.hermes/mcp-tokens` dan `.env` tidak disentuh). Semua secret di test/smoke adalah string dummy yang dibuat lokal. Tidak ada panggilan ke Meta, systemd, nginx, DNS, ufw, cron. `~/work/google-ads-mcp` tidak diubah (hanya dibaca).
- Python 3.14.7 dari uv, dependency dipin di `pyproject.toml` dan `uv.lock` (fastmcp 4.2.2, httpx 0.29.0, cryptography 51.0.1, jsonschema 4.26.0; dev: pytest 9.2.0, pytest-asyncio 1.5.0, respx 0.23.1, ruff 0.17.6, mypy 2.4.1). FastMCP menampilkan pemberitahuan versi 4.2.6 tersedia; belum dinaikkan karena versi terpasang di Google Ads MCP adalah 4.2.2.

## Revisi v0.1.1 (4 Des 2026, setelah review asisten)

- Fencing: default hanya teks bebas (body, message, title, description, link_description, caption, text, extra_data) yang dibungkus `<untrusted_data>`. Nama campaign/ad set/ad/akun/page polos, kecuali `META_MCP_FENCE_NAMES=1`. `content_notice` hanya muncul kalau ada yang dibungkus.
- Tren: reach mingguan bernama `reach_sum_daily`, dengan catatan bukan reach unik.
- `scripts/verify_live.py` (belum pernah dijalankan, perlu `--yes-live`): uji 12 tool sekali ke Meta sungguhan + total 7 hari untuk dicocokkan dengan Ads Manager. Logikanya diuji dengan mock (`tests/test_verify_live.py`).
- Template deploy: `deploy/meta-ads-mcp.service` (127.0.0.1:8772), `deploy/nginx-site.conf` (`mcp-meta.sozoskinclinic.com`). Belum dipasang.
- File backup uji mutasi di scratch sudah dihapus.
- Catatan sampingan: google-ads-mcp (8771) listen di 0.0.0.0, bukan loopback. Tidak diubah, perlu dicek terpisah.

Pemeriksaan: `ruff check src tests scripts` bersih, `mypy` bersih (13 file), `pytest -q` 87 lulus, 0 gagal.

## Revisi v0.1.2 (4 Des 2026)

- Facebook Login for Business: env baru `META_FB_LOGIN_CONFIG_ID`. Kalau diisi, URL authorize memakai `config_id` dan parameter `scope` dibuang (izin hanya dari configuration app, klien tidak bisa menambah). Test `test_authorize_url_uses_config_id_for_login_for_business`.
- Default scope (tanpa config_id) jadi `ads_read,pages_show_list`, sesuai configuration `mcp-readonly` di app `sozo-mcp-ads`. `email` dan `instagram_basic` tidak tersedia di configuration itu, jadi allowlist pakai `META_MCP_ALLOWED_FB_USER_IDS` dan `ads_get_ig_accounts` bisa kosong.
- `ruff`, `mypy` bersih, `pytest -q` 88 lulus.

## Deploy v0.1.2 (4 Des 2026)

- Domain final `mcp-meta.sozoskinclinic.com` (DNS dibuat Alfian dengan nama itu). Redirect URI app Meta: `https://mcp-meta.sozoskinclinic.com/auth/callback`.
- Terpasang: `/etc/systemd/system/meta-ads-mcp.service` (127.0.0.1:8772), nginx `/etc/nginx/sites-available/mcp-meta` + SSL certbot, timer `meta-ads-usage-push.timer` (tiap 10 menit ke Sheet "LOG MCP ADS" tab "Meta Usage Log").
- Env `meta-ads-mcp.env` (chmod 600, tidak di-commit). App Secret diisi lewat `scripts/set_app_secret.py`.
