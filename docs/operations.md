# 運用チェック：動いているか・壊れたらどう気づくか

運用者が Sounding の状態を確かめ、異常に気づき、原因を切り分けるための手順。新しい監視の仕組みは入れていない。ここに書くのは、すでにあるヘルスチェック・ログ・DB の記録・ダイジェストの「健康状態」の使い方だけ。

コマンドはすべて `docker compose` のあるディレクトリ（`install.sh` を入れた場所）で実行する。`<port>` は `.env` の `SOUNDING_PORT`（既定 8080）。

## 1. 気づく経路

| 経路 | 何が分かるか | 分からないこと |
|---|---|---|
| `docker compose ps` のヘルス | DB が応答するか（`sounding-db`）、worker が DB に繋がり migration 済みか（`sounding-worker`）、web が DB を読めるか（`sounding-web`、`/readyz`） | ジョブが成功しているか |
| `GET /healthz` | web のプロセスが応答する（DB は見ない） | DB の状態 |
| `GET /readyz` | web の読み取り専用ロールで DB を読める。読めなければ `503 not ready`（詳細は返さない） | ジョブ・配信の成否 |
| worker・web のログ | 失敗の行が `WARNING` / `ERROR` で出る（下の 3 章） | 古いログは消える（コンテナごとに 10 MB × 5 ファイル） |
| `python -m sounding --version` | 動いているイメージの版（`VERSION`）。web・worker のどちらでも `docker compose exec <サービス> python -m sounding --version` | DB・ジョブの状態 |
| `python -m sounding status` | 先頭の `version` 行に動いている版、直近 10 件のジョブ（`job_runs`）、情報源ごとの件数、当日の LLM 費用、最後の要約・ダイジェスト、チャネルごとの最後の配信と短いエラー、最後のバックアップの時刻と経過時間（古すぎれば `STALE`） | DB が落ちているあいだのこと（記録できないので、ログにだけ出る） |
| 状態ページ `/status`・`/api/status`（ログインが要る） | ジョブごとの最後の成功・最後の失敗とエラー、情報源、配信、LLM 費用 | 同上 |
| ダイジェストの「健康状態」（Health） | その期間に失敗したジョブ（`job_failed`）、予算で止めた要約（`budget_skipped`）、LLM が無効（`llm_disabled`）。**ダイジェストが届けば、失敗も一緒に届く** | ダイジェストそのものの配信の失敗。配信チャネルが 1 つだけでそれが失敗すると、「届かない」ことだけが手がかりになる |

- ヘルスチェックが `unhealthy` になっても、Docker はコンテナを再起動しない（`restart: unless-stopped` が効くのはプロセスが終了したときだけ）。DB が戻れば worker と web は自分で回復する（下の 5 章で確認済み）。
- メトリクスのエンドポイント（Prometheus など）はない。数値が要るなら `/api/status` の JSON を読む。
- `status` コマンドは状態に関係なく終了コード 0 を返す。外から機械的に見るなら `/readyz`（200 / 503）を使う。
- `/healthz`・`/readyz` はログインなしで開ける。返すのは `ok` / `not ready` だけで、エラーの中身・ホスト名・件数は出さない。

## 2. 日次確認（1 分）

```bash
docker compose ps --format '{{.Service}} {{.Status}}'                 # 3 つとも (healthy)
curl -fsS http://127.0.0.1:<port>/readyz                              # ok
docker compose exec sounding-worker python -m sounding status         # 下の「見るところ」
docker compose logs --since 24h sounding-worker sounding-web 2>&1 | grep -E "WARNING|ERROR"
ls -1d /mnt/nas/sounding/2*Z | tail -n 1                               # 最新のスナップショット（BACKUP_DIR に置き換える）
```

定期バックアップ（README「定期バックアップ」）が止まっても何も知らせないので、`status` の `last backup` 行で最後のバックアップの時刻と経過時間を見る。`backup.sh` は取り終えるたびに `job_runs` に 1 行（`job=backup`、スナップショットの名前だけ。パスは入れない）を書き、`status` はその最新の行を読む（状態ページ `/status` の `backup` の「最後の成功」も同じ行）。36 時間より古いと `last backup: STALE - ...` になる（毎日のバックアップが 1 回抜けた）。`(none recorded)` は、この版の `backup.sh` でまだ 1 度も取っていない。STALE なら cron のログ（README の例では `/mnt/nas/sounding.log`）の末尾に `✗` の行があるか、`BACKUP_DIR` のディスクがつながっているかを見る。

`status` に見えるのは DB に記録された事実だけで、`BACKUP_DIR` の中身は見ていない（スナップショットはホストにあり、コンテナからは見えない）。そのため上の `ls` で最新のスナップショット（名前は取った時刻、UTC）が実際にあることも見る。`restore.sh --yes` のあとは、DB がスナップショットの時点に戻るので `last backup` もその時点より前のものになる（STALE と出たら新しく 1 回取る）。

`status` で見るところ：
- `recent job_runs` に `failed` がないか。`fetch` が定期的に（`FETCH_INTERVAL_MINUTES` ごと）並んでいるか。
- `digest schedule: up to date` か。`OVERDUE` なら、予定どおりならもうあるはずのダイジェスト（`profile.digest.schedule` の直近の時刻から 1 時間過ぎても無い）が作られていない。worker（スケジューラ）が止まっていないか `docker compose ps` とログを見て、必要なら `digest --once` で作る。`last digest` の `built=... (... ago)` は最後に作った時刻とその経過時間。
- `delivery email` / `delivery webhook` が `sent`。`failed ... error=<トークン>` なら 4 章。
- `llm today` の費用が予算（`LLM_DAILY_BUDGET_USD`）に張り付いていないか。
- `last backup` が `STALE` でないか（上の段落）。

ログの `WARNING` / `ERROR` のうち、設定どおりなら毎回出るもの（異常ではない）：
- `FETCH_CONTACT is not set: IETF lists will be skipped` / `IDENTITY_SECRET is not set: ...`（IETF を使わない設定）
- `WEB_PASSWORD_HASH is empty: the web UI has NO login. ...`（ログインなしで使う設定）

`/readyz` を cron で見て記録だけ残すなら、たとえば次のように書く（通知の仕組みは各自のものを使う）。

```cron
*/5 * * * * curl -fsS -m 5 http://127.0.0.1:8080/readyz >/dev/null || echo "$(date -u +\%FT\%TZ) sounding readyz failed" >> /var/log/sounding-readyz.log
```

## 3. ログの読み方

形式は `時刻 レベル ロガー: メッセージ`。秘密（API キー、webhook の URL、SMTP のユーザー・パスワード、宛先、送信者のアドレス）は出さない。エラーは型名か短いトークンだけ。

| 行（例） | 意味 | 次に見るもの |
|---|---|---|
| `WARNING sounding.jobs: fetch failed for rss <URL>: connection_error` | その情報源の取得が失敗した（ほかの情報源は続く）。RSS のトークン：`dns_error`（ホスト名が引けない：URL の打ち間違い・ドメインの失効、DNS の障害）、`connection_refused`（ホストには届いたがそのポートで受けていない）、`tls_certificate_error`（証明書の検証に失敗：期限切れ・自己署名・ホスト名の不一致）、`tls_error`（そのほかの TLS の失敗）、`connection_error` / `timeout`（そのほかの理由で届かない）、`http_4xx` / `http_5xx`（フィードを消した・サーバーの障害。`http_3xx` は転送先の指定がない）、`too_many_redirects`（転送が 5 回を超えた・ループ）、`unsupported_url`（http/https 以外へ転送された）、`not_a_feed`（HTML のページが返った：ログイン・エラー・移転先のページ、ボット対策の確認ページなど。転送の先でも同じ）、`parse_error`（XML が壊れている・フィードの形式でない）、`response_too_large`（5 MiB 超）。`http_429` / `http_503` に `Retry-After` が付いていれば、その時刻（最長 1 日）まではその情報源にリクエストを送らない（その間の実行は `job_runs` に `skipped` / `retry_after` と残り、失敗回数は増えない） | `python -m sounding sources`（`consecutive_failures` と `error=`）。フィードの URL をブラウザで開き、移転していれば profile の URL を直す。失敗した情報源は取得できたことにならないので、その期間に何もなければダイジェストは「不完全かもしれない」と出る |
| `WARNING sounding.jobs: source <kind> <key> has failed 3 times in a row` | 3 回続けて失敗 | 同上。IETF なら `FETCH_CONTACT` と IMAP への到達 |
| `WARNING sounding.deliver: digest <id>: webhook delivery failed (<トークン>), attempts=<n>` | そのチャネルへの配信が失敗した。次のダイジェストの実行で 1 回だけ再送する（README「配信」） | 4 章 |
| `ERROR sounding.deliver: digest <id>: webhook delivery failed (<トークン>), attempts=2: no more automatic retries; resend by hand: python -m sounding deliver --digest <id> --channel webhook` | 自動の再送も失敗した。**このチャネルはもう自動では送らない**。`status` の行と状態ページにも `no more automatic retries` が出る（`/api/status` では `gave_up: true`） | 4 章で原因を直し、行にあるコマンドで手で送る |
| `WARNING sounding.deliver: digest <id>: webhook delivery got <トークン>, trying once more in 10s` | 一時的な失敗（`connect_error`、`http_429`、`http_502`〜`504`）。同じ実行の中で 10 秒後に 1 回だけ送り直す（試行回数は 1 回のまま）。続く行が `sent` なら対応は不要。頻繁に出るなら受け手を見る | 4 章 |
| `INFO sounding.deliver: digest <id>: <channel> delivery skipped: another process is sending it` | worker と手動の `deliver` / `digest --once` が同時に同じチャネルを送ろうとした。後から来た方は送らない（結果は `in_progress`） | 少し待って `status` |
| `ERROR sounding.deliver: digest <id>: <channel> delivery crashed: <型名>` | 送信処理の想定外の例外 | issue に型名と版を添えて報告 |
| `ERROR sounding.worker: job <name> failed`（続けてトレースバック） | ジョブ全体が例外で止まった。DB に繋がらないときはこれになる（`job_runs` にも残らない） | 5 章の順で DB から |
| `ERROR sounding.worker: job <name>: profile error: ...` / `digest job not registered: ...` | `config/profile.yaml` が不正 | プロファイルを直して `docker compose restart sounding-worker` |
| `WARNING sounding.web: readyz: database not readable (<型名>)` | web が DB を読めなくなった（状態が変わったときに 1 回だけ出る） | 5 章。戻ると `INFO ... readyz: database readable again` |
| `WARNING sounding.worker: WEB_DB_PASSWORD is not set ...` | web の DB ロールにパスワードがない。web は起動できない | `.env` の `WEB_DB_PASSWORD` |
| worker の起動直後のトレースバックに `alembic` と `Can't locate revision identified by '<版>'` | DB が、この版の知らない（新しい版の）migration まで進んでいる。worker は起動できず再起動を繰り返し、web も起動しない | 5 章の 6 |

## 4. 配信の失敗

`status` の `delivery webhook: failed digest=<id> attempts=<n> error=<トークン>` の `<トークン>` で分ける。

- `not_configured`：チャネルを有効にしたが値が空か `change-me`。`.env` を直して `docker compose up -d`（worker を作り直す）。
- `connect_error` / `timeout`：受け手に届かない。URL のホスト、外への接続（`sounding-egress`）を確かめる。
- `tls_error`：受け手の HTTPS の証明書を信頼できない（自己署名・社内 CA・期限切れ・URL のホスト名と違う）。何も送っていない。同じ実行の中では送り直さない（次の実行で 1 回だけ再送）。受け手の証明書を直すか、URL を証明書の名前に合わせる。社内 CA を信頼させるなら worker の環境に `SSL_CERT_FILE=<コンテナの中の CA の PEM のパス>` を渡す（ファイルは compose の override でマウントする。そのファイルだけが信頼の起点になり、公開の CA は信頼しなくなる）。
- `http_4xx`：URL が無効（webhook を消した、トークンが違う）。`http_3xx` はリダイレクト（追わない）。
- `http_5xx`：受け手の障害。次の実行で 1 回だけ自動で再送する（`502`〜`504` と `http_429`、`connect_error` は、その前に同じ実行の中でも 1 回送り直している）。
- `in_progress`（手動の `deliver` の結果）：別のプロセスがいまそのチャネルを送っている。何も送っていない。終わってから `status` を見る。
- `smtp_auth_failed`：SMTP サーバーが `SMTP_USER` / `SMTP_PASSWORD` を受け付けなかった（パスワードの誤り・失効、アプリ パスワードが要るサービスで通常のパスワードを入れた、など）。何も送っていない。設定の誤りなので、`connect_error` と違って同じ実行の中では送り直さない（次の実行で 1 回だけ再送し、それも失敗すると自動ではもう送らない）。毎日のダイジェストもそれぞれ 1 回ずつ失敗し続けるので、`.env` を直して `docker compose up -d` のあと、下のコマンドで手で送る。
- `starttls_unavailable` / `smtp_auth_unsupported` / `smtp_refused` など：SMTP の設定（README「配信」）。

直したら手で送り直す（試行回数の上限は無視される。送れたチャネルは `--force` なしでは送らない）。

```bash
docker compose exec sounding-worker python -m sounding deliver --digest <id> --channel webhook
```

自動の再送は最初と合わせて 2 回まで、3 日以内の期間のダイジェストだけ。それより古いものは手で送る。2 回目も失敗すると、ログに `ERROR ... no more automatic retries` が 1 回だけ出て、`status` の行の末尾に `(no more automatic retries; resend: deliver --digest <id> --channel <channel>)` が付く。3 日の枠を過ぎて再送されなかったもの（試行 1 回のまま）にはこの印は付かないので、`failed` の行の日付も見る。

## 5. 異常時の切り分け順

上から順に見る。上で止まっていれば、下はその結果であることが多い。

1. **コンテナ**：`docker compose ps -a`。`Exited` があれば `docker compose logs --tail 50 <service>` で終了の理由。`sounding-web` が起動しないときは、`SESSION_SECRET`・`WEB_PASSWORD_HASH`（LAN に開くときは必須）・`WEB_DB_PASSWORD` の設定を疑う（起動時のログに理由が出る）。
2. **DB**：`sounding-db` が `healthy` か。`unhealthy` / `Exited` ならディスクの空き（`docker system df`、ホストの `df -h`）と `docker compose logs --tail 50 sounding-db`。DB が落ちているあいだは、`/readyz` が `503`、状態ページなどは `500`、worker のジョブは `ERROR ... job <name> failed` になり、約 2 分で worker と web が `unhealthy` になる。`docker compose start sounding-db` で戻れば、両方とも何もしなくても回復する。
3. **web**：`curl -fsS http://127.0.0.1:<port>/healthz` が `ok` で `/readyz` が `not ready` なら、web は動いていて DB を読めない（2 に戻る）。両方だめなら web のプロセス（1）。外から開けないだけなら公開のしかた（README「公開のしかた」、サイドカーのログ）。
4. **worker のジョブ**：`status` の `recent job_runs` で `failed` のジョブとエラー。取得なら `python -m sounding sources`、要約なら `llm today` と `last summarize`（`config_error` はキーとプロバイダ、`all_failed` は LLM 側）。手で 1 回まわして確かめる：`fetch --once`、`summarize --once`、`digest --once --no-deliver`（AGENTS.md の起動手順と同じ）。
5. **配信**：4 章。
6. **更新・復元のすぐあと**：worker が `unhealthy` のまま・`Restarting` を繰り返すなら、`docker compose logs --tail 50 sounding-worker` で migration のエラーを見る。
   - `Can't locate revision`：DB がこの版より新しい。新しい版で動かしていた DB に古い版を入れた（ダウングレードの順番違い）か、新しい版のスナップショットを戻した。新しい版に入れ直す（`SOUNDING_REF=<新しいタグ> ./install.sh`）か、README「前の版に戻す」の順でやり直す（今の版の `restore.sh` は、知らない migration のスナップショットを触る前に断る）。
   - migration そのものが失敗した（`sqlalchemy` のエラー）：DB は更新前の状態のまま残る（migration はまとめて 1 つのトランザクションで流すので、途中で失敗すると全部巻き戻る）。そのため前の版のタグで `install.sh` を流せば（`SOUNDING_REF=<前のタグ> ./install.sh`）、復元なしで前の版が同じデータで起動する（`scripts/drill-restore-upgrade.sh failed-upgrade` で確かめた。巻き戻ることは `backend/tests/test_migration.py` が毎回確かめる）。データがおかしいときは更新前のスナップショットから README「前の版に戻す」で戻す。どちらでも、ログの行と版を添えて issue に報告する。
   - `restore.sh --yes` が最後に `did not become healthy` で止まった：データは戻っている（行数は確かめ済み）。原因は上の 2 つか 1〜3 と同じ。
7. **版**：報告するときは `docker compose exec sounding-worker cat /app/VERSION` と、該当するログの行（秘密が出ないことは確認済みだが、貼る前に自分でも見る）。

## 6. 確かめたこと（2026-12-31）

使い捨てのインスタンス（`scripts/smoke-fresh-install.sh --keep`、合成のフィードと 127.0.0.1 の webhook、`LLM_PROVIDER=none`、外への接続なし）で：

- 正常時：3 つとも `healthy`、`/healthz`・`/readyz`・`/status` が 200。
- webhook を閉じたローカルのポートに向けた：毎分のダイジェストで `WARNING sounding.deliver: digest 2: webhook delivery failed (connect_error), attempts=1`、次の実行で再送して `attempts=2`。`status` は `delivery webhook: failed digest=2 attempts=2 ... error=connect_error`。`digest` ジョブそのものは `ok`（配信の失敗でダイジェストは止めない）。
- フィードを消した：`WARNING sounding.jobs: fetch failed for rss ...: connection_error`、`job_runs` に `fetch failed error=connection_error`、その期間のダイジェストの健康状態に `job_failed`。
- DB を止めた：`/healthz` 200、`/readyz` 503、`/status` 500。web は `WARNING sounding.web: readyz: database not readable (OperationalError)` を 1 回、worker は毎分 `ERROR sounding.worker: job digest failed`。約 2 分で web・worker とも `unhealthy`。DB を起動すると 45 秒以内に両方 `healthy`、web は `readyz: database readable again`、worker は次のダイジェストを普通に作った。

更新・復元・前の版に戻すことの確認は `scripts/drill-restore-upgrade.sh`（[restore-upgrade-drill.md](restore-upgrade-drill.md)）。

まだ確かめていないこと：実際の Discord / Slack・SMTP への配信の失敗（`docs/manual-checks.md`）、IETF の IMAP の取得失敗の実物、ディスクがいっぱいになったときの挙動、長期間動かしたときのログのローテーション。
