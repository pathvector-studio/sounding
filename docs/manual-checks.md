# 手で行う確認

テストで自動化できない確認の手順。自動化したものはテストを挙げるだけにする。結果は `STATUS.md` に書く（tailnet 名・ホスト名・IP は書かない。`<tailnet>` と書く）。

## webhook の配信（段 3 の受け入れ基準 6）

### 自動化したもの
`backend/tests/test_deliver.py` の `test_real_webhook_to_a_local_receiver_lands_once_and_reruns_send_nothing`。127.0.0.1 の本物の HTTP の受け手に `digest --once` で送る（MockTransport を使わない）。500 → 失敗を記録、302 → 追わずに失敗、自動の再試行は 2 回で打ち切り、手で `deliver` すると 1 回だけ届き、そのあと `digest --once` と `deliver` を何度実行しても届かない。届かない受け手（`connect_error`）も確かめる。

HTTPS の区間は `test_https_webhook_*` の 3 件。テストの中で openssl の CLI で使い捨ての CA と受け手の証明書を作り、127.0.0.1 の本物の HTTPS の受け手に送る。信頼していない CA → `tls_error`（何も POST されず、同じ実行では送り直さない）、CA を信頼させる（`SSL_CERT_FILE`）と次の実行で 1 回だけ届く。CA は信頼しているが証明書の名前が URL のホストと違う → `tls_error`。信頼できる証明書なら 503 を同じ実行で 1 回送り直して届き、そのあと `digest --once` と `deliver` では届かない。

送る側の署名（受け手が HMAC で送り主を確かめる仕組み）はない。Discord / Slack の受信 webhook は URL そのものが秘密で、署名を検証しないため（入れるなら spec の判断が要る）。

### 残るもの（実チャネル）
Discord または Slack の本物の URL で、届いた見た目を確かめる。

1. `~/.config/sounding/dev.env`（または `.env`）に書く：`DELIVERY_CHANNELS=web,webhook,atom` と `WEBHOOK_URL=<Discord / Slack の webhook URL>`。
2. `docker compose up -d --force-recreate sounding-worker`
3. `docker compose exec sounding-worker python -m sounding digest --once` → `delivery: webhook=sent`。チャンネルに 1 件届き、最後の行がダイジェストのリンクで、メンションが飛ばない。
4. もう一度 `digest --once` → `webhook=already_sent`。チャンネルに増えない。
5. `docker compose exec sounding-worker python -m sounding status` → `delivery webhook: sent`（URL は出ない）。

## LLM の日次予算（`LLM_DAILY_BUDGET_USD`）

### 自動化したもの
`backend/tests/test_summarize_job.py` の `test_budget_from_env_through_cli_stops_reruns_and_resets_next_day`。環境変数 → 設定 → `build_client` → `summarize --once` の経路で、FakeProvider に 1 回 $0.06 の費用を持たせる。予算 $0.10 では 2 回呼んで止まり（実行は `ok`、残りは `budget_skipped` に記録、止めた呼び出しは記録しない）、同じ日の再実行は 1 回も呼ばない。翌日（TZ の暦日）は予算が戻り、`0` は無制限。

### 残るもの
実モデルの費用で既定（$1.00）を見直す（`STATUS.md` の予定）。キーが要る。

## Tailscale のモード（段 4 の受け入れ基準 5）

本物の tailnet・認証キー・tailnet の外の端末が要るので自動化しない。compose の書式は CI の `compose` ジョブが確かめる。

### 用意するもの
- Tailscale のアカウントの管理者権限（MagicDNS と HTTPS 証明書を有効にできる）
- Sounding を動かすマシン（以下「ホスト」）
- tailnet に入っている別の端末（以下「中の端末」）
- tailnet に入っていない端末（以下「外の端末」。スマートフォンの Tailscale を切り、Wi-Fi も切ってモバイル回線にするとよい）

### 手順
1. 管理画面の **DNS** で **MagicDNS** と **HTTPS Certificates** を有効にする。
2. **Settings → Keys → Generate auth key**。Reusable は切り、Ephemeral も切る（状態をボリュームに残すため）。
3. ホストの `.env` に書く（README「B. Tailscale」と同じ）：
   ```
   TS_AUTHKEY=<作った認証キー>
   TS_HOSTNAME=sounding
   PUBLIC_BASE_URL=https://sounding.<tailnet>.ts.net
   COMPOSE_PROFILES=tailscale
   ```
   `BIND_ADDRESS` は既定（`127.0.0.1`）のまま。
4. `docker compose up -d` のあと、`docker compose ps` で `sounding-tailscale` が `running`、ほかの 3 つが `healthy`。
5. サイドカーの状態：
   ```bash
   docker compose exec sounding-tailscale tailscale status        # 自分が sounding として出る
   docker compose exec sounding-tailscale tailscale serve status  # https://sounding.<tailnet>.ts.net → http://sounding-web:8080、「tailnet only」
   docker compose exec sounding-tailscale tailscale funnel status # Funnel なし
   ```
6. ホストで受信ポートを確かめる：`docker compose ps --format '{{.Name}} {{.Ports}}'` で、`sounding-tailscale` にポートがなく、`sounding-web` は `127.0.0.1:<SOUNDING_PORT>` だけ。

### 合格の条件
7. **中の端末**のブラウザで `https://sounding.<tailnet>.ts.net` → 証明書の警告なしで開け、Sounding のトップが出る（`WEB_PASSWORD_HASH` を入れていればログイン画面）。端末で `curl -sS -o /dev/null -w '%{http_code}\n' https://sounding.<tailnet>.ts.net/healthz` が `200`。
8. ダイジェストのリンク（webhook・email・Atom）が `https://sounding.<tailnet>.ts.net/...` になっている（`PUBLIC_BASE_URL`）。
9. **外の端末**で同じ URL → 名前が引けない、またはつながらない（`curl` が `Could not resolve host` か接続失敗）。開けたら不合格（Funnel が有効になっている）。
10. 再起動しても残る：`.env` の `TS_AUTHKEY` を空にして `docker compose up -d --force-recreate sounding-tailscale` のあとも 7 が通る。

### 片づけ（確認だけで使い続けないとき）
`docker compose --profile tailscale down`、`docker volume ls | grep tailscale-state` で出た名前を `docker volume rm`、管理画面の **Machines** から `sounding` を削除、使い終わった認証キーを取り消す。

### 結果の書き方
`STATUS.md` の「直近の完了」に「段 4 の受け入れ基準 5 を利用者の tailnet で確認（7〜10 合格）」と日付だけ書く。
