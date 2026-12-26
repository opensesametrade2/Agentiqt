# FIX: 3 dari 4 agent AgentIQT "unavailable · ai_response_incomplete" (bos, 26 Des 2026)

## Gejala (screenshot bos, agentiqt.com Research)
Research `QQQ270108P00682000` (kv `research:QQQ270108P00682000`, at 2026-12-26T13:16:59Z):
SCOUT / ATLAS / GUARD = `unavailable` · `ai_response_incomplete`; cuma FLOW `complete`.

## Root cause (sudah dibuktikan Hermes, repro di dalam container aq-web dengan evidence ASLI dari DB)
- Prod env: `OPENAI_BASE_URL=https://api.deepseek.com`, `OPENAI_MODEL=deepseek-flash` (reasoning model).
- `agentiqt/providers.py` `_analysis()` Chat Completions path kirim `max_tokens: 1200`.
- Dengan evidence asli (payload ~3.1k chars), DeepSeek menghabiskan SEMUA token untuk reasoning:
  ```
  ATLAS finish=length content_len=0 completion_tokens=1200 reasoning_tokens=1200
  GUARD finish=length content_len=0 completion_tokens=1200 reasoning_tokens=1200
  SCOUT finish=length content_len=0 completion_tokens=1200 reasoning_tokens=1200
  ```
- `finish_reason=length` + content kosong -> line 284 raise `ai_response_incomplete`. FLOW cuma kebetulan lolos.
- Bukan masalah key/network: evidence kecil (dummy) selesai `stop` dalam ~4 s.

## Yang harus dikerjakan
1. `webctx agentiqt` dulu (repo /root/agentiqt, container aq-web di APPS host, docker run bukan compose, health /healthz).
2. Fix di `_analysis()` (chat-completions path):
   - Tambah env `OPENAI_EXTRA_BODY` (JSON, di-merge ke body request, invalid JSON -> abaikan + log), set prod
     `OPENAI_EXTRA_BODY={"thinking":{"type":"disabled"}}` (format yang sudah terbukti jalan di SentimentIQT
     `SIQ_LLM_EXTRA_BODY` dengan DeepSeek).
   - Naikkan budget: `max_tokens` dari env `AI_MAX_TOKENS` (default 4000, clamp wajar).
   - Kalau masih `finish_reason=length` TAPI content non-kosong: jangan buang — tetap gagal-tertutup sesuai desain
     (truncated != analysis), tapi error dibedakan: `ai_response_truncated` vs `ai_response_empty_reasoning_only`,
     supaya UI/ledger bisa bedain.
3. Test: tambah test unit (mock response finish=length + reasoning-only -> error baru; extra_body ter-merge ke body).
   Jangan hapus/lemahin assert lama. Jalankan suite repo, laporkan angka pass/fail asli.
4. Deploy (prosedur AgentIQT: git archive -> rpo.sh -> extract preserve .env -> BUILD_SHA di .env + --build-arg ->
   docker build -> stop+rename aq-web -> docker run swap, read-only + tmpfs /tmp + cap-drop ALL, volume agentiqt-data:/data,
   172.17.0.1:8118->8000). Tambahkan `OPENAI_EXTRA_BODY` + `AI_MAX_TOKENS` ke .env prod.
5. Verifikasi LIVE (wajib, bukan cuma healthz):
   - `docker exec aq-web printenv OPENAI_EXTRA_BODY AI_MAX_TOKENS`
   - Re-run research untuk `QQQ270108P00682000` (atau contract terbaru di scan) -> keempat agent SCOUT/FLOW/ATLAS/GUARD
     `state=complete` di kv `research:<symbol>`. Tulis output-nya.
   - Perhatikan `ai_reserve` daily call limit — kalau kena `ai_daily_call_limit_reached`, laporkan, jangan diakalin.
6. Push GitHub: `main` + branch `live` + tag `live-agentiqt-<YYYYMMDD>-<sha>`; /healthz build_sha == GitHub.
7. Laporan ke bos (Indonesia, singkat): root cause, commit SHA, test count, printenv, status 4 agent live, yang belum kelar.

## AUTO DEPLOY + AUTO PUSH (perintah bos, 26 Des) — JANGAN NANYA KONFIRMASI
- Begitu test hijau: langsung backup (DB `/data/agentiqt.sqlite3` + `.env`, sebut nama file) -> deploy -> `deployverify agentiqt --sha <sha>` -> push `main` + `live` + tag. Semuanya otomatis, satu alur, tanpa berhenti nanya bos.
- Health gagal -> rollback ke container lama (rename balik) + lapor jujur.
- `deployverify` hijau -> hapus backup pra-deploy.
- Jangan force-push. Kalau `live` diverged, push ke branch `live` lewat merge/ff, kalau gak bisa tulis BLOCKED.

Aturan: no fabricate. Kalau ada yang gagal tulis `BLOCKED: <alasan> + perintah yang dicoba`.
Kredensial baca dari file/env saat run, jangan dari ingatan.
