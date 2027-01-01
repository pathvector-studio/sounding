# 新規インストールのスモーク（公開前の確認）

`install.sh` で入れた**まっさらな 1 台**が、起動してから最初のダイジェストを webhook に届けるまでを通しで確かめる。リリースの前と、`install.sh`・`docker-compose.yml`・Dockerfile・取得・ダイジェスト・配信を変えたあとに回す。

```bash
scripts/smoke-fresh-install.sh            # 今のブランチ（コミット済みの分だけ）
scripts/smoke-fresh-install.sh --ref main # ブランチかタグを指定
scripts/smoke-fresh-install.sh --keep     # 終わっても消さない（消し方を最後に表示する）
```

所要時間はイメージのビルド込みで数分。Docker（Compose v2）、git、python3、curl が要る。成功すると最後に `PASS: ...` を出して 0 で終わる。どこかで止まったら 0 以外で終わり、そのインスタンスの `docker compose ps` とログの末尾を出す。

## 何をするか

| 段 | 中身 | 確かめること |
|---|---|---|
| 1 | 一時ディレクトリに `install.sh`（`SOUNDING_NO_START=1`、非対話） | `.env` ができ、`LLM_PROVIDER=none`・`FETCH_CONTACT` は空・`COMPOSE_PROJECT_NAME` がインスタンス名 |
| — | 合成のプロファイル（フィードなし、IETF なし）を書き、`.env` を `DELIVERY_CHANNELS=web,atom`（webhook なし）にする。常駐の worker が止める前の分の境目でダイジェストを作っても、webhook の失敗が残って段 4 で再送されないように | — |
| 2 | `install.sh` をもう一度（既存の `.env`・プロファイルはそのまま、ビルドして `up --wait`） | 3 つのコンテナが healthy |
| 3 | ホストから `GET /healthz` | `ok` |
| — | 常駐の worker を止め、`.env` を `DELIVERY_CHANNELS=web,atom,webhook` にして `WEBHOOK_URL` を使い捨てコンテナの中の受け手（127.0.0.1 の 18765 番）に向け、プロファイルのフィードを合成フィードに替える | 以降の取得と送信はスクリプトのものだけ |
| 4 | 使い捨ての worker コンテナ（`docker compose run`）の中で、合成 RSS と webhook の受け手を 127.0.0.1 に立て、CLI を順に実行 | 下記 |
| 5 | ホストから `GET /api/digests/<ID>` | 合成の記事が入っている |
| 6 | `sounding status` | `delivery webhook: sent`（URL は出ない） |

段 4 の中身（`scripts/smoke-fresh-install-driver.py`）：
1. `fetch --once` → 0 で終わり、合成フィードが取得される。
2. 次の分の境目まで待つ（プロファイルの `schedule` は `* * * * *`。ダイジェストの期間は直近の予定時刻で終わるので、取得した記事を今の期間に入れるため）。
3. `digest --once` → `digest <ID> (created)`、記事 1 件以上、`webhook=sent`。受け手に**ちょうど 1 回** POST が届き、本文にダイジェストのリンクと記事の件数がある。
4. もう一度 `digest --once` → 同じ ID が `(rebuilt)`、`webhook=already_sent`。`deliver --digest <ID> --channel webhook`（`--force` なし）→ `already_sent`。受け手の POST は 1 回のまま。

終わったら `docker compose down -v`、そのインスタンスのイメージ（`sounding-smoke-<時刻>-app:local`）、一時ディレクトリを消す。

## 外に出ないこと
- Sounding 自身は外に接続しない：`LLM_PROVIDER=none`、`FETCH_CONTACT` が空なので IETF は取らない、フィードと受け手は使い捨てコンテナの中の 127.0.0.1。常駐の worker は起動時の取得の時点でフィードを持たない。
- `install.sh` の取得元はこのリポジトリ（`file://`）で、`--ref` を決めて渡すので GitHub には問い合わせない。
- イメージのビルドだけは、ふつうのインストールと同じくベースイメージと Python のパッケージを取りに行く。

## ほかの Sounding とぶつからない
インスタンス名（`sounding-smoke-<時刻>`。コンテナ名・Compose のプロジェクト名・イメージ名・ボリューム名になる）とホストのポート（空いているもの）を毎回別にする。同じマシンで動いている Sounding には触らない。

## 限界
- 取得するのはコミット済みの内容だけ（`install.sh` が clone する）。作業ツリーの未コミットの変更は入らない。
- `curl -sSL https://sounding.storydrift.dev/install.sh | bash` の配布経路（Release のアセット、サイトの転送）は確かめない。
- 実チャネル（Discord / Slack）の見た目と Tailscale のモードは `docs/manual-checks.md`。
- CI（`.github/workflows/ci.yml` の `fresh-install` ジョブ）が PR と main への push ごとに回す。イメージのビルドと分の境目の待ちで数分かかる。
