# 次のリリースのノート（下書き）

`CHANGELOG.md` の `[Unreleased]`（2026-12-31 時点、`71760b1` まで。#61・#65・#68 を含む）から作った下書き。版数は決めていない（`vX.Y.Z` はプレースホルダ。決めるのはメンテナー、`RELEASING.md` の「版の付け方」）。リリース PR で `[Unreleased]` が `## [X.Y.Z] - YYYY-MM-DD` の節になり、GitHub Release の本文はその節から作る（`RELEASING.md` 3 章）。この文書は節を整えるための材料で、リリースのあとに消してよい。

## 版数を決めるための材料

- 公開インターフェース（`RELEASING.md`）への変更：
  - **追加**：`GET /readyz`（HTTP、ログイン不要）。web の healthcheck が `/healthz` から `/readyz` に変わった。
  - **変更（互換）**：2 つ目のインスタンスのイメージ名が `<SOUNDING_INSTANCE>-app:local` になった（以前は 1 つ目のイメージに別名を付けていた）。既定のインスタンス（`sounding-app:local`）は変わらない。
  - **変更（互換）**：compose でイメージを作るのは `sounding-worker` だけになり、`sounding-web` は `pull_policy: never` で同じタグを使う（`up -d --build` が毎回コンテナを作り直さなくなった）。サービス名・ボリュームは変わらない。
  - **バックアップ（互換）**：`backup.sh` の `MANIFEST` に版と migration の版（revision）が増えた。`restore.sh` は revision をダンプの中の `alembic_version` から読み、行数の行の形は 0.1.0 と同じなので、0.1.0 で取ったスナップショットもそのまま `--check` / `--yes` できる（`--yes` が復元後に worker と web を起動し直すのは 0.1.0 と同じ。今は今のイメージから作り直して healthy まで待ち、止めたままにする `--no-start` が増えた）。
  - **新しい `.env` のキーなし**（`LLM_API_BASE` は 0.1.0 からある）。**migration なし**（`git diff --stat v0.1.0 origin/main -- backend/alembic .env.example install.sh` が空、2026-12-31 に `71760b1` で再確認。リリース PR の時点でもう一度確かめる）。
  - compose：上のほか、Cloudflare Tunnel のサイドカーのイメージが `cloudflare/cloudflared:2026.10.5` → `2026.12.2`（CHANGELOG の Changed に足した）。
  - 壊す変更は見当たらない。
- 配信の失敗のログが `INFO` から `WARNING` になった（ログを監視している人にだけ見える変化）。
- 以上から MINOR か PATCH のどちらか（`/readyz` を後方互換の追加と見るなら MINOR）。rc は不要（migration もインストールの流れも変えていない）。

## ノートの案（英語。CHANGELOG と同じ言語）

> Second preview release. Operations hardening: a readiness endpoint, a daily-check guide, a restore that verifies the snapshot before touching live data and a documented rollback, and install / restore / upgrade / rollback drills you can run on a throwaway instance. OpenAI-compatible servers such as Gemini's endpoint now respect the daily budget, and summary quality is checked against a synthetic evaluation set (the first real-model run passes 8/8). Nothing to change in `.env`.

### Added
- `GET /readyz` on the web UI: `ok` when the database can be read, `503 not ready` otherwise (no details, no login). The web container's healthcheck now uses it, so `docker compose ps` shows `unhealthy` while the database is down.
- `docs/operations.md` (linked from the README): the daily check, how to read the logs, the order to look in when something breaks.
- `scripts/smoke-fresh-install.sh` (`docs/fresh-install-smoke.md`): installs a throwaway instance with `install.sh`, fetches a synthetic local feed, builds a digest and checks the webhook lands exactly once, then removes everything. Nothing leaves the machine.
- `scripts/drill-restore-upgrade.sh` (`docs/restore-upgrade-drill.md`): on a throwaway instance, checks that a restore into a fresh install and an update from the previous release keep every row, the profile and `.env`. The README gains the steps to restore onto a fresh machine.
- `docs/manual-checks.md`: steps to verify the Tailscale mode and webhook delivery to a real Discord / Slack channel.
- The README gains pre-read install, first digest, uninstall and support sections, plus `SECURITY.md` and `CONTRIBUTING.md`.

### Changed
- A failed email / webhook delivery is logged at `WARNING` (was `INFO`).
- The Cloudflare Tunnel sidecar (`--profile cloudflare`) uses `cloudflare/cloudflared:2026.12.2` (was `2026.10.5`).

### Fixed
- `scripts/restore.sh --yes` checks the snapshot before touching live data: it restores it into a throwaway database, compares the row counts and refuses a snapshot taken by a newer Sounding. It then starts worker and web from the current image and waits until they are healthy; `--no-start` leaves them stopped for a rollback. `backup.sh` records the version and migration revision in `MANIFEST`. Snapshots taken with 0.1.0 still restore.
- The README explains how to roll back to the previous version (restore the pre-update snapshot with `--no-start`, then `install.sh` with the old tag) and what to check after an update; `docs/operations.md` adds the newest backup to the daily check.
- `docker compose up -d --build` no longer recreates `sounding-worker` and `sounding-web` when nothing changed.
- A second instance on the same machine (`SOUNDING_INSTANCE`) builds its own image (`<SOUNDING_INSTANCE>-app:local`) instead of retagging the first one's.
- OpenAI-compatible servers: Gemini's endpoint (`LLM_API_BASE=https://generativelanguage.googleapis.com/v1beta/openai/`) gets `max_tokens` instead of `max_completion_tokens`, and a server that returns no token usage is charged the upper bound, so `LLM_DAILY_BUDGET_USD` still stops it.

### For developers and maintainers (no change for users)
- An evaluation set for "where it stands": 8 synthetic threads with expected states, a scorer that needs no LLM, prompt-version fingerprints checked in the tests, `python -m sounding.evalset` (`check`, `validate`, `rescore`, `compare`, manual `run`) and `scripts/eval-run.sh` with keyless rehearsals (`--fake good`, `--fake false-agreement`) and run guards. The first real-model record (`gemini-4-hydrogen`, 8/8 cases) and its baseline are in `backend/eval/`; the scorer now pairs expected and output issues by the largest total ref overlap, so the result no longer depends on the order the model lists its issues. A local mock OpenAI-compatible server (`python -m sounding.evalmock`) rehearses the real-run path with no key, and `docs/eval-run.md` has copy-paste steps for a Gemini free-tier run.
- `scripts/drill-restore-upgrade.sh rollback` rehearses the rollback on a throwaway instance.
- `scripts/preflight.py` runs the release checks a machine can decide in one command.
- Webhook idempotency and the daily LLM budget are covered by end-to-end tests.

### Upgrade notes
- Run `install.sh` again (take `scripts/backup.sh` first). No new `.env` keys and no manual steps.
- If you run a second instance, it builds `<SOUNDING_INSTANCE>-app:local` on the next update; the old retagged image can be removed with `docker image rm`.

## リリース PR でやること（このノートとの差分）

- `/readyz` の行のうちログのレベルの話を `### Changed` に分けるか決める（`### Added` の途中の空行は 2026-12-31 に消した）。
- `[Unreleased]` の Fixed には運用硬化（`restore.sh` の検証・ロールバック・compose の作り直し）が入っている。ノートの案のように利用者向けの順に並べ直すか決める。
- eval-set の 5 行（spec の案・承認・実行手順など）を、上の「For developers」の 1 項目にまとめるか決める（利用者向けのノートには長い）。
- サイト（`site/index.html`・`site/en/index.html` の「v0.1.0」）と README の「手で入れる」の clone の例（`v0.1.0`）を新しい版に。
- 移行の確認：`backend/alembic/versions/` が 0.1.0 のタグから増えていないこと（増えていれば Upgrade notes に書き、MINOR）。
- `scripts/preflight.py` と `RELEASING.md` 2 章の手で行う確認（CI、新規インストール、前のタグからの更新と復元）。
