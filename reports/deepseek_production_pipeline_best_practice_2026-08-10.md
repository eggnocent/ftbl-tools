# DeepSeek pada pipeline prediksi produksi — review best practice

Tanggal: 2026-08-10
Ruang lingkup: pemakaian DeepSeek pada jalur prediksi utama (`prediction_service` → `llm_service` → `llm_provider`), bukan evaluasi akurasi model sepak bola atau perubahan kode.

## Kesimpulan eksekutif

Desain intinya **sudah berada di arah yang benar**, tetapi belum dapat disebut best practice penuh. Kekuatan utama sistem adalah memisahkan probabilitas, line, odds, settlement, gate, dan Best Bet yang deterministik dari pembacaan kualitatif DeepSeek. DeepSeek tidak dapat secara langsung meloloskan taruhan melewati exact-quote dan robust-EV gate.

Risiko terbesar bukan “model salah memilih pertandingan”, melainkan *observability dan eksperimen*: mode thinking membuat parameter `temperature` tidak efektif, sementara vote shadow 10x diberi label `temp=0.3`; jalur JSON aktif tidak memberi jaminan schema ketat; dan dampak inkremental LLM terhadap return/kalibrasi belum dievaluasi secara terkontrol. Karena itu, LLM tepat diposisikan sebagai sinyal kualitatif yang dibatasi, bukan sumber probabilitas atau otoritas taruhan.

## Flow aktual yang diaudit

1. `PredictionService.predict_by_match_id()` mengumpulkan data, membentuk statistik/λ dan konteks pertandingan. Tier A dan Tier B dipaksa menjalankan Turn 1 DeepSeek.
2. `llm_service` meminta satu output Turn 1 terstruktur: analisis, arah 1X2, sisi AH, lean O/U, dan conviction.
3. `llm_provider` pada dialek DeepSeek mengirim `thinking` secara eksplisit, memakai `response_format={"type":"json_object"}`, menyisipkan instruksi + contoh JSON, membatasi `top_logprobs` ke 5, serta mencatat usage dan cache hit/miss.
4. `_python_select_markets()` tetap memilih line, menghitung probability/edge, menjalankan gate, dan memilih Best Bet secara Python. Vote 10x adalah shadow-only; ia tidak mengubah pick atau confidence produksi.
5. Bila Turn 1 gagal, sistem turun ke legacy/single-shot dan menandai arm-nya untuk audit.

## Perbandingan dengan sumber primer

| Area | Kondisi saat ini | Penilaian | Risiko/tindakan |
|---|---|---|---|
| Pemisahan LLM vs engine taruhan | LLM memberi arah/analisis; line, odds, settlement, gate, dan Best Bet tetap Python. | Baik dan sesuai prinsip safety. | Pertahankan kontrak ini; jangan gunakan prose/conviction LLM sebagai probabilitas atau bypass gate. |
| Thinking mode | Dinyalakan eksplisit hanya di Turn 1 dan fallback keputusan; panel AI biasa tidak otomatis membayar reasoning. | Baik. | Pertahankan switch per-call dan monitor latency/token reasoning. |
| Temperatur & vote shadow | Turn kanonik memakai `temperature=0.1`; 10 vote memakai `0.3`, tetapi keduanya dijalankan dalam thinking mode. | Tidak best practice. | Dokumentasi DeepSeek menyatakan `temperature` diabaikan saat thinking. Label/interpretasi vote sebagai sampel `temp=0.3` tidak valid; jangan mempromosikan hasil vote sampai eksperimen ulang dengan mode yang parameternya efektif atau dengan desain sampling yang terbukti. |
| Output terstruktur | `json_object` + kata `json` + contoh format; parse dan non-empty guard; strict tool dinonaktifkan pada jalur thinking+logprobs. | Cukup tangguh, belum schema-strict. | JSON mode hanya menjamin JSON valid, bukan kepatuhan penuh terhadap schema bisnis. Tambahkan metrik conformance per field/enum dan revalidasi periodic apakah strict Function Calling beta sudah kompatibel dengan kombinasi thinking yang dipakai. |
| Logprobs/conviction | Top-logprobs diminta; jika distribusi degenerat, kode tidak memakainya untuk menaikkan conviction dan kembali ke self-report. | Defensive, tetapi bukan probabilitas terkalibrasi. | Pertahankan sebagai telemetry/shadow. Jangan menganggap token probability atau self-reported conviction sebagai peluang menang sebelum diuji dengan Brier/ECE dan out-of-sample settlement. |
| Cache & biaya | Usage cache hit/miss dilog; 10 vote menggunakan prompt yang identik dengan canonical call. | Baik, dengan caveat. | DeepSeek cache otomatis dan best-effort; metric cache-hit rate/cost per match harus jadi SLO, bukan asumsi penghematan. Stabilkan prefix prompt statis agar hit tetap tinggi. |
| Kapasitas/retry | Vote 10x memakai `ThreadPoolExecutor(max_workers=n)`; tidak terlihat admission control khusus DeepSeek/429 atau exponential backoff untuk semua request. | Risiko operasional. | Batasi concurrency global per akun, beri retry backoff+jitter khusus 429/transient failure, dan fail-open untuk shadow vote—bukan untuk Turn 1 tanpa pencatatan arm. |
| Evaluasi | Vote tersimpan sebagai shadow, tetapi belum ada evidence gate yang membuktikan Turn 1 meningkatkan kualitas ekonomi di atas Python-only. | Gap riset utama. | Lakukan evaluasi frozen, time-ordered: LLM-off vs Turn 1, per liga/season/market; ukur calibration, ROI net settlement, CLV, abstention, latency, token cost, dan failure/conformance rate. |

## Bukti dan implikasi

### 1. Thinking dipakai dengan scoping yang sehat, tetapi `temperature` vote tidak efektif

Dokumentasi DeepSeek menyatakan thinking aktif secara default, dapat ditoggle melalui `extra_body`, dan parameter `temperature`, `top_p`, serta penalty **tidak didukung/tidak berpengaruh** dalam thinking mode. [Thinking Mode — DeepSeek](https://api-docs.deepseek.com/guides/thinking_mode/). Wrapper aplikasi mengirim switch thinking secara eksplisit dan membatasi pemakaian hanya pada call yang mengambil keputusan, yang baik untuk biaya dan latency.

Namun canonical Turn 1 (`temperature=0.1`) dan vote shadow (`temperature=0.3`) sama-sama memakai `allow_thinking=True`. Karena itu, `temp=0.3` bukan treatment sampling yang didokumentasikan efektif. Vote masih dapat berguna sebagai telemetry empiris bila provider memang menghasilkan variasi, tetapi bukan pengukuran self-consistency yang terkontrol oleh temperatur. Ini adalah risiko metodologis berprioritas tertinggi.

### 2. JSON mode dipakai sesuai panduan, tetapi bukan jaminan kontrak schema penuh

DeepSeek mensyaratkan `response_format={"type":"json_object"}`, kata “json” di prompt, contoh format, dan `max_tokens` yang cukup; dokumentasi juga memperingatkan JSON mode kadang menghasilkan konten kosong. [JSON Output — DeepSeek](https://api-docs.deepseek.com/guides/json_mode/). Implementasi memenuhi elemen tersebut, membangun hint schema, memeriksa JSON/analisis kosong, dan memiliki fallback. Itu praktik defensif yang tepat.

Tetapi valid JSON bukan validasi field, enum, atau kontrak bisnis. Dokumentasi DeepSeek kini menyatakan strict Function Calling beta memvalidasi JSON Schema dan didukung pada thinking maupun non-thinking mode. [Tool Calls — DeepSeek](https://api-docs.deepseek.com/guides/tool_calls/). Kode memiliki alasan historis untuk tidak menggabungkan strict tool dan jalur logprobs, sehingga tindakan tepatnya bukan mengganti jalur sekarang, melainkan menjalankan compatibility probe terukur setelah perubahan API/model: strict+thinking, strict+logprobs, validasi schema, latency, dan error rate.

### 3. Logprobs dan conviction sudah diperlakukan hati-hati—tetapi belum boleh menjadi confidence taruhan

Chat Completions DeepSeek menyediakan `logprobs`/`top_logprobs` (maksimum 20). [Chat Completions API — DeepSeek](https://api-docs.deepseek.com/api/create-chat-completion/). Pipeline sudah mendeteksi distribusi token degenerat dan tidak menaikkan conviction darinya; ini lebih aman daripada menganggap `p_pick≈1` sebagai keyakinan nyata.

Riset primer menemukan bahwa confidence LLM perlu dievaluasi sebagai kalibrasi; model lebih besar tidak otomatis lebih terkalibrasi dan metode self-consistency bergantung pada tugas/metric. [Tian et al., 2024](https://arxiv.org/abs/2402.06544). Studi lain menunjukkan consistency-based calibration dapat mengungguli beberapa post-hoc baseline, tetapi perlu pengukuran Brier score/outcome nyata dan jumlah sampel yang memadai. [Lyu et al., 2024](https://arxiv.org/abs/2402.13904). Jadi logprobs, conviction verbal, dan vote harus tetap menjadi fitur shadow sampai lolos evaluasi time-split terhadap hasil pasar/settlement.

### 4. Cache instrumentation sudah tepat; cache bukan jaminan operasi

DeepSeek mengaktifkan context cache otomatis. Hit hanya terjadi bila prefix cache yang lengkap cocok; cache bersifat best-effort dan tidak menjamin hit rate 100%. API mengembalikan `prompt_cache_hit_tokens` dan `prompt_cache_miss_tokens`. [Context Caching — DeepSeek](https://api-docs.deepseek.com/guides/kv_cache/). Logging aplikasi terhadap kedua angka tersebut adalah praktik yang benar dan, pada log contoh, memang menunjukkan vote memakai cache prefix secara efektif.

Tindakan berikutnya adalah metrik agregat per route/model/prompt-version: hit rate, cache-miss token, output/reasoning token, p50/p95 latency, truncation retry, dan cost per completed prediction. Itu akan mengungkap regressi prompt atau perubahan provider tanpa menunggu user membaca log satu per satu.

### 5. Concurrency provider besar tidak menggantikan backpressure aplikasi

Dokumentasi DeepSeek menetapkan concurrency pada level akun—2500 untuk V4-Flash dan 500 untuk V4-Pro—dan mengembalikan HTTP 429 bila terlampaui. [Rate Limit & Isolation — DeepSeek](https://api-docs.deepseek.com/quick_start/rate_limit). Sepuluh vote paralel biasanya jauh di bawah batas tersebut, tetapi batas itu dibagi seluruh aplikasi dan request hidup hingga respons selesai. Karena Turn 1 thinking dapat lama, burst prediksi paralel dapat memperbesar latency dan kegagalan.

Tambahkan budget concurrency aplikasi yang shared, retry transient yang bounded dengan jitter, serta circuit breaker/queue untuk vote shadow. Turn 1 canonical harus memiliki failure arm yang tersimpan; vote shadow boleh gagal tanpa menunda atau menjatuhkan prediksi.

### 6. Risiko model drift dan evaluasi inkremental belum ditutup

DeepSeek mendokumentasikan perubahan model/API melalui changelog, termasuk peralihan model dan perubahan mode thinking. [DeepSeek API Change Log](https://api-docs.deepseek.com/updates/). Karena prompt, model, parameter, dan data pertandingan berubah bersamaan, observasi akurasi agregat tidak cukup untuk menyimpulkan bahwa reasoning/vote menambah nilai.

Simpan pada setiap prediction: `model` respons aktual, `system_fingerprint` bila tersedia, prompt/schema version, thinking on/off, effort, arm/fallback, usage cache/reasoning token, dan validation outcome. Kemudian lakukan evaluasi walk-forward yang membandingkan Python-only dengan Turn 1 pada pasangan data dan policy yang dibekukan. Promote hanya jika manfaat ekonomi dan kalibrasi mengalahkan biaya/latency secara statistik, bukan karena analisis naratif tampak meyakinkan.

## Prioritas tindakan

1. **P0 — koreksi interpretasi vote:** ubah label telemetry agar tidak menyatakan `temperature=0.3` sebagai treatment efektif dalam thinking mode; jangan gunakan vote untuk promotion sebelum desain eksperimen valid.
2. **P1 — observability kontrak:** tambah metric schema conformance, empty JSON, fallback arm, `system_fingerprint`, usage/cost/latency per prompt-version dan model.
3. **P1 — reliability operasi:** global concurrency budget + bounded exponential backoff untuk 429/transient error; shadow vote harus queued atau rate-limited.
4. **P2 — compatibility test strict schema:** benchmark strict tool beta vs JSON mode untuk kombinasi aktual thinking/logprobs; pilih berdasarkan conformance, error, latency, dan data evaluasi—bukan asumsi docs atau observasi satu match.
5. **P2 — evaluasi ilmiah:** run pre-registered walk-forward LLM-off vs LLM-on, per tier/league/season; ukur market outcome, calibration, robust EV/ROI/CLV, abstention, serta cost dan tail latency.

## Verdict

DeepSeek sudah digunakan dengan **guardrail engineering yang baik**: reasoning scoped, JSON guard, fallback, telemetry cache, dan otoritas taruhan tetap di Python. Dari sudut pandang researcher profesional, ini belum best practice penuh karena bukti kausal bahwa LLM meningkatkan keputusan belum ada, output contract belum strict pada jalur produksi, dan eksperimen vote saat ini memakai parameter yang tidak efektif pada thinking mode. Fokus perbaikannya adalah evaluasi dan reliability—bukan memberi DeepSeek kontrol lebih besar atas market selection.
