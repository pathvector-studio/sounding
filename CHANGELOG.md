# Changelog

All notable changes to Sounding are written here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/) as described in [RELEASING.md](RELEASING.md#versioning).

Each pull request adds its lines under `[Unreleased]` (CI checks it; see RELEASING.md). Sections: Added, Changed, Deprecated, Removed, Fixed, Security, and **Upgrade notes** for anything an operator has to do (new `.env` keys, manual steps).

## [Unreleased]

### Added
- `python -m sounding status`: the `last digest` line now shows when it was built and how long ago, and a new `digest schedule` line says `up to date` or `OVERDUE` when the digest of the latest `profile.digest.schedule` time is still missing an hour later (before the first digest it says `no digest yet` instead), so a stopped worker or scheduler is noticed. Read-only; nothing is sent.
- `python -m sounding status`: after the per-channel delivery lines, a "failed deliveries" list shows every email or webhook delivery that is still failed (newest first, up to 20) with its digest, attempts, time and error, the same list as the status page. Read-only; resend with `python -m sounding deliver` as before.
- CLI: `python -m sounding --version` prints the running version, and `python -m sounding status` starts with a `version` line, so an upgrade or restore can be checked against the intended release (`/healthz` is unchanged and still returns only `ok`).
- Status page: a "Failed deliveries" table lists every email or webhook delivery that is still failed (newest first, up to 20) with its digest, error and attempts, so a failure is not hidden once a later digest is delivered. Also in `/api/status` as `failed_deliveries`. Read-only; resend with `python -m sounding deliver` as before.
- Digest quality check: every built digest is checked for entries without a source link, summaries that exist but are empty, and the same conversation, article or event listed twice. Each problem is logged at WARNING and counted in `counts.quality_problems`; `show-digest [ID] --check` lists them and exits 1 if there are any. A conversation or article that is not summarized yet (e.g. `LLM_PROVIDER=none`) is not a problem.
- Developers: re-taking the evaluation baseline now ends with one page against the previous run: per case pass/fail (`BROKE`, `fixed`, `new`, `gone`), the judged points, cost and time (`python -m sounding.evalset diff`, and automatically from `run` when it replaces a record). Records also keep each case's cost and time and the run's time (optional fields; older records stay valid). No scoring rule changes. Nothing changes for users.
- Developers: `python -m sounding.evalset check-env --env-file <file> --budget-usd <n>` checks an eval env file right after a key is pasted or replaced, without calling a model or showing any value: file permissions and format (CR line endings, stray spaces or quotes the shell would misread), the keys `run` needs, and what the budget guard would do with a server that returns no usage. Nothing changes for users.
- Developers: `scripts/drill-restore-upgrade.sh failed-upgrade` updates a throwaway instance to a version whose new migrations change data and then fail, and checks that `install.sh` stops, the database (revision and every row), `.env` and the profile are as before, and the previous version starts again with `SOUNDING_REF=<previous tag> ./install.sh` without a restore. A test now fails if a migration run stops rolling back as a whole. Nothing changes for users.
- docs/operations.md 4 now has its own entry for `smtp_auth_failed` (the SMTP server rejected `SMTP_USER` / `SMTP_PASSWORD`): nothing was sent, it is not retried in the same run, and after fixing `.env` the digest is resent by hand. Tests pin this behaviour; nothing changes in how delivery works.
- Maintainers: RELEASING.md explains why "Workers Builds: sounding" fails within seconds on branches other than `main` (preview builds are on, a dashboard setting; the repository builds fine) and which settings to change. Nothing changes for users.

### Changed
- The introduction site moves to https://sounding.storydrift.dev (install: `curl -sSL https://sounding.storydrift.dev/install.sh | bash`). The old address https://sounding.pathvector.dev keeps working for now and redirects (301) to the same page on the new one, so existing commands and links still work.
- Developers: an evaluation run stopped by `--budget-usd` or the provider's rate limit is now handled like an interrupted run. It no longer overwrites the complete record in `eval/runs/`: without `--out` it goes to the temp directory, it is not diffed, it exits 2, and it says it is a partial run and not a baseline. Nothing changes for users.
- Delivery: a webhook or email that fails in a way the receiver cannot have taken it (`connect_error`, `http_429`, `http_502`–`504`) is tried once more 10 seconds later in the same run instead of waiting a day for the next digest. It still counts as one attempt.
- Delivery: when a webhook answers `429` or `503` with `Retry-After` (seconds or a date), that in-run retry waits as long as asked instead of 10 seconds, but no shorter than 10 seconds and no longer than 60 (a longer ask is cut to 60; the next digest run still retries if that fails).
- Delivery: a webhook whose HTTPS certificate cannot be verified (untrusted CA, expired, or for another host name) now fails with `tls_error` instead of `connect_error`, and is not tried again in the same run (the next digest run still retries it once). See `docs/operations.md` 4.
- Delivery: when the last automatic retry of a channel fails, the worker logs it at ERROR with the `deliver` command to resend by hand, and `status`, the status page and `/api/status` (`gave_up`) say there will be no more automatic retries. Before, it looked the same as the first failure.
- A provider refusing an LLM call for billing (HTTP 402, no credit, quota or prepaid balance used up) is now recorded as `billing` instead of `http_402` / `rate_limited`. Developers: `python -m sounding.evalset run` stops at the first such refusal, says that the model did not run because of the key's billing tier or balance (not the cases), keeps the record out of `eval/runs/` and exits with 2.
- A rejected API key (HTTP 401/403, or Gemini's 400 `API_KEY_INVALID`) is now recorded as `auth` instead of `http_401` / `http_403` / `http_400`. Developers: `python -m sounding.evalset run` stops at the first one with its own message (the key, not billing), sends nothing more, keeps the record out of `eval/runs/` instead of overwriting the committed one, and exits with 2.

### Fixed
- Backup: `scripts/backup.sh` records the sha256 of `db.dump` in `MANIFEST`, and `scripts/restore.sh` (`--check` and `--yes`) refuses a snapshot whose dump does not match it, or cannot be restored into the throwaway database, with a message that says the snapshot is damaged and live data was not touched. Snapshots from older versions (no checksum) are still accepted and checked by the throwaway restore.
- Delivery: the worker and a manual `deliver` / `digest --once` running at the same time no longer send the same digest to the same channel twice; the later one reports `in_progress` and sends nothing (`deliver` exits 1).
- Developers: an evaluation run stopped part way by Ctrl-C or an unexpected error no longer loses the cases that already finished (and were paid for). The record is still written, marked `interrupted` / `crashed` and called a partial run that is not a baseline; without `--out` it goes to the temp directory, never over the committed record in `eval/runs/` (exit 130 on Ctrl-C, 2 on an error). Nothing changes for users.

## [0.2.0] - 2026-12-31

Second preview release. Operations and release tooling: a readiness endpoint, a daily-check guide, safer restore and a documented rollback, install / restore / upgrade drills you can run on a throwaway instance, and OpenAI-compatible servers such as Gemini's endpoint now respect the daily budget. Nothing to change in `.env`, and no database migration.

### Added
- `GET /readyz` on the web UI: `ok` when the database can be read, `503 not ready` otherwise (no details, no login). The web container's healthcheck now uses it, so `docker compose ps` shows `unhealthy` while the database is down.
- `docs/operations.md` (linked from the README): the daily check (including the newest backup), how to read the logs, the order to look in when something breaks, and what to do when the worker will not start after an update or restore.
- `scripts/smoke-fresh-install.sh` (`docs/fresh-install-smoke.md`): installs a throwaway instance with `install.sh`, checks health, fetches a synthetic local feed, builds a digest and checks the webhook lands exactly once and reruns send nothing, then removes everything. Local only; nothing is sent outside the machine.
- `scripts/drill-restore-upgrade.sh` (`docs/restore-upgrade-drill.md`): on a throwaway instance with synthetic data, checks that a backup restored into a freshly reinstalled instance, and an update with `install.sh` from the previous release, keep every row, the profile and `.env`; `rollback` rehearses a rollback. README gains the steps to restore onto a fresh machine.
- `docs/manual-checks.md`: the exact steps to verify the Tailscale mode on your tailnet and webhook delivery to a real Discord / Slack channel; webhook idempotency and the daily LLM budget are now covered by end-to-end tests.
- README gains pre-read install, first digest, uninstall and support sections, how to roll back to the previous version (restore the pre-update snapshot with `--no-start`, then `install.sh` with the old tag) and what to check after an update; plus `SECURITY.md` and `CONTRIBUTING.md`. The README also says an OpenAI-compatible server can be used with `LLM_API_BASE`.

### Changed
- A failed email / webhook delivery is logged at `WARNING` (was `INFO`), so it shows up in the daily check.
- The Cloudflare Tunnel sidecar (`--profile cloudflare`) uses `cloudflare/cloudflared:2026.12.2` (was `2026.10.5`).
- Introduction site (https://sounding.pathvector.dev, Japanese and English): an example of a "where it stands" entry, what Sounding does today (delivery channels, OpenAI-compatible servers including Gemini, operations), how summary quality is checked on synthetic cases, a fuller "what is sent where", and links to releases, the CHANGELOG, SECURITY.md and PathVector Studio.

### Fixed
- `scripts/restore.sh --yes` checks the snapshot before touching live data: it restores it into a throwaway database, compares the row counts and refuses a snapshot taken by a newer Sounding (a migration this version does not know). It then starts worker and web from the current image and waits until they are healthy. New `--no-start` for rolling back; `backup.sh` records the version and migration revision in `MANIFEST`.
- OpenAI-compatible servers: Gemini's endpoint (`LLM_API_BASE=https://generativelanguage.googleapis.com/v1beta/openai/`) gets `max_tokens` instead of `max_completion_tokens`, and a server that returns no token usage is charged the upper bound, so `LLM_DAILY_BUDGET_USD` still stops it. `docs/eval-run.md` shows a Gemini free-tier example (synthetic cases only: free-tier input is used by Google to improve its products).
- A second instance on the same machine (`SOUNDING_INSTANCE`) now builds its own image (`<SOUNDING_INSTANCE>-app:local`) instead of retagging the first one's.
- `docker compose up -d --build` no longer recreates `sounding-worker` and `sounding-web` when nothing changed: only the worker builds the shared image now, so it is built once and keeps its id.

### For developers and maintainers (nothing changes for users)
- An evaluation set for "where it stands" (`specs/eval-set.md`, approved 2026-12-31 with its scoring decisions): 13 synthetic threads with their expected state (`docs/eval-cases.md`; the expected answers of the five newest, added for patterns the first eight missed, await review), a scorer that needs no LLM run in the tests, and a prompt change fails the tests until `STATE_PROMPT_VERSION` is bumped. `python -m sounding.evalset` (`check`, `validate`, `rescore`, `compare`, and a manual `run` that sends nothing while `LLM_PROVIDER=none`); the scorer pairs expected and output issues by the largest total ref overlap, so the result no longer depends on the order the model lists its issues.
- `scripts/eval-run.sh` runs the evaluation set against a throwaway database; `--fake good` / `--fake false-agreement` and a local mock OpenAI-compatible server (`python -m sounding.evalmock`) rehearse the whole run with no key and nothing sent. A real run stops after a rate limit, can pause between cases and refuses a `--budget-usd` above 5 without `--allow-high-budget`. `docs/eval-run.md` explains how to run it with your own key.
- `docs/eval-run.md` describes all 13 cases, explains how to re-take the baseline, and estimates the time and cost of a Gemini free-tier run. Runs without token usage now take `--budget-usd 6 --allow-high-budget` because 15 calls no longer fit under 4, which fixes the failing mock-server test.
- The first real-model record of the evaluation set (`gemini-4-hydrogen`, 8/8 of the first eight cases) and its baseline entry (`specs/eval-set-decisions.md`).
- `scripts/preflight.py` runs the release checks a machine can decide in one command (version copies, CHANGELOG sections, required documents and links, private-info, production licenses, compose with `.env.example`, the site's `/install.sh` redirect, a clean tree). Offline; it never reads `.env`.

### Upgrade notes
- Take a backup (`scripts/backup.sh`), then run `install.sh` again. No new `.env` keys, no database migration and no manual steps.
- If you run a second instance (`SOUNDING_INSTANCE`), it builds its own `<SOUNDING_INSTANCE>-app:local` on the next update. Update the default instance as well: until then both may share `sounding-app:local` (do not remove that image while the default instance uses it).
- Monitoring that watches `/healthz` keeps working; `/readyz` additionally reports whether the database can be read.

## [0.1.0] - 2026-11-12

First preview release. Sounding fetches the IETF mailing lists and RSS / Atom feeds you choose, picks what matches your interest profile, and sends a daily digest of where each discussion stands, with links to the sources. It runs on your machine with Docker Compose and uses your own LLM key; with the default `LLM_PROVIDER=none` nothing is sent to an LLM.

### Added
- **Install**: `curl -sSL https://sounding.pathvector.dev/install.sh | bash` clones the latest release, creates `.env` with generated secrets (asking only for the fetch contact and an optional LLM provider and key), copies the example profile and starts the stack. Running it again updates and leaves `.env` alone.
- **Fetching**: IETF mailing lists over anonymous IMAP (thread reconstruction, auto-mail detection, missing ancestors fetched) and RSS / Atom with conditional GET, on a schedule (`FETCH_INTERVAL_MINUTES`). Senders are kept as display names and HMAC identifiers, never addresses; fetched bodies are deleted after `CONTENT_RETENTION_DAYS`.
- **"Where it stands"**: with `LLM_PROVIDER=anthropic` or `openai`, each followed IETF conversation gets a summary of what is contested, what is agreed, what is open and what moved, updated daily from new messages only, within `LLM_DAILY_BUDGET_USD`. RSS items get a short summary.
- **Digest and delivery**: one digest per day (`profile.digest.schedule`), chosen by your profile with the reason for every pick recorded; read it in the web UI, the JSON API or an Atom feed, or have it sent by email (SMTP) or webhook (Discord / Slack), each channel at most once.
- **Web UI** (`sounding-web`, `http://localhost:8080`): latest digest, history, each conversation's versions and why it was chosen, a status page. It connects to the database with a read-only role, has an optional scrypt password login, and refuses to listen beyond loopback without a password.
- **Deployment modes**: this machine only (default), LAN with a password (`BIND_ADDRESS`), Tailscale (`--profile tailscale`) or Cloudflare Tunnel + Access (`--profile cloudflare`); see README 「公開のしかた」.
- **Backup**: `scripts/backup.sh` and `scripts/restore.sh --check | --yes`.
- CLI: `python -m sounding status | fetch --once | summarize --once | digest --once | show | show-digest | deliver | hash-password`.
- Introduction site at https://sounding.pathvector.dev (Japanese and English).

### Upgrade notes
Only for checkouts of `main` from before this release (new installs need nothing):
- **Add `WEB_DB_PASSWORD` to `.env` before `docker compose up -d`** (generate it with `openssl rand -hex 32`; see `.env.example`). The worker sets it as the password of the `sounding_web` role at every start, and `sounding-web` starts only after the worker is healthy. New optional key `BIND_ADDRESS`.
- `sounding-web` now starts with `docker compose up` (it no longer needs `--profile web`) and refuses to start unless `SESSION_SECRET` is at least 32 bytes and not a `change-me` value (`openssl rand -hex 32`). With `WEB_PASSWORD_HASH` empty there is no login, a warning is logged and every page shows a banner: set a password (`docker compose exec sounding-worker python -m sounding hash-password`) unless the UI sits behind Tailscale or an access proxy. In `.env`, put the hash in single quotes (or write each `$` as `$$`) so compose does not expand it. The new dependencies are fastapi, uvicorn and jinja2.
- LLM settings (phase 2): with `LLM_PROVIDER=anthropic`, empty or `change-me` model names now mean `claude-opus-5-5` (main) and `claude-haiku-5-5` (cheap); `openai` needs both models set. Run `python -m sounding migrate` (adds `llm_calls`, `conversation_states`; phase 3 adds `item_summaries`, `digests`, `selections`, `deliveries`).
- IETF lists are skipped (job status `skipped`) until both `FETCH_CONTACT` and `IDENTITY_SECRET` are set; RSS still runs. The image is built with `docker build --build-context repo=. backend` (compose does this itself).
- `.env.example`: `IETF_IMAP_HOST` now defaults to `imap.ietf.org`; new `IETF_RSYNC_BASE`. `FETCH_CONTACT` is sent to IETF as the anonymous IMAP password.
- New keys for phase 1 (see the example env file): `IDENTITY_SECRET` (generate with `openssl rand -hex 32`; do not change it after the first run, because author keys are derived from it), `IETF_BACKFILL_DAYS`, `IETF_MAX_MESSAGES_PER_RUN`, `IETF_ANCESTOR_MAX_DEPTH`, `IETF_ANCESTOR_MAX_AGE_DAYS`.
