# リリースの手順

リリースは `vX.Y.Z` のタグ。`install.sh` は最新のタグを入れるので、利用者に届くのはタグであり、`main` は明示的に頼んだ人（`SOUNDING_REF=main`）だけのもの。紹介サイト（`site/`、https://sounding.storydrift.dev）は最新のタグについて書き、サイトの `/install.sh` は最新の GitHub Release に添付した `install.sh` を指す。

役割：リリースを準備する人（人でもエージェントのセッションでもよい）がリリース PR を出す。タグの push と GitHub Release の公開はメンテナーが行う。

<a id="versioning"></a>
## 版の付け方

[Semantic Versioning](https://semver.org/) に従う。版を決めるのは [`VERSION`](VERSION) の 1 か所だけ。`scripts/version.py set X.Y.Z` がすべての写し（`backend/pyproject.toml`、`backend/uv.lock`）を書き換え、写しがずれているときと、push したタグが `v$(cat VERSION)` でないときに CI が失敗する。アプリは `VERSION` を自分で読む（イメージにコピーされる）。

公開インターフェース（ほかの人の環境が依存しているもの）：`.env` のキー、`config/profile.yaml`、HTTP API と Atom フィードの URL、データベース（migration を通して）、バックアップ、compose のサービスとボリューム、`install.sh` のオプション。

| 上げる桁 | いつ |
|---|---|
| **MAJOR** | 公開インターフェースを壊す変更（`.env` やプロファイルのキーを移行期間なしに改名・削除、手作業が要る migration、compose のサービスやボリュームの改名） |
| **MINOR** | 後方互換の追加（新しい情報源アダプタ、新しい配信チャネル、既定値のある任意のキー、自動で走る migration） |
| **PATCH** | 修正、ドキュメント、リファクタリング、出力のスキーマを変えないプロンプトの修正、依存の patch・minor 更新 |

**0.x の間**：壊す変更は MINOR を上げ、CHANGELOG に「Breaking」の行と Upgrade notes を必ず書く。0.x のリリースは「プレビュー」と呼ぶ。

**プレリリース**：`vX.Y.Z-rc.N` は migration かインストールの流れを変えるリリースにだけ使う。インストーラは rc のタグを飛ばすので、試す人は `SOUNDING_REF=vX.Y.Z-rc.N` で選ぶ。rc は GitHub の「Pre-release」として公開する。

## 1. 準備（リリース PR）

最新の `main` から切ったブランチ `release/vX.Y.Z` で：

```bash
scripts/version.py set X.Y.Z
```

`CHANGELOG.md` の `## [Unreleased]` を `## [X.Y.Z] - YYYY-MM-DD` に変え、その上に空の `## [Unreleased]` を足し、Upgrade notes に新しい `.env` のキーと手作業がすべて書いてあるか確かめる。サイトと README が版に触れているなら（`site/index.html`、`site/en/index.html`、README の「手で入れる」の clone の例）同じ PR で直す。PR を出し、CI が通ったらマージする（`site/` を変えるのでマージはメンテナーの承認）。

## 2. タグの前の確認

マージしたリリースのコミットで、まず機械で決められる項目をまとめて確かめる（ネットワークに出ず、`.env` も読まない。落ちた項目と理由を表示する。`--list` で項目の一覧、項目名を並べるとそれだけを実行）：

```bash
scripts/preflight.py
```

そのうえで：

- [ ] **秘密と個人の情報**：main への push で CI の `private-info` ジョブが通っている（全ファイル、全コミットのメールとメッセージ、履歴全体の gitleaks）。
- [ ] そのコミットで **CI がすべて通っている**：private-info、version、compose、backend、installer、audit-backend（本番依存に high・critical の勧告がない、ライセンス）。
- [ ] **新規インストール**：開発用のスタックとは別の名前で入れる（開発用には絶対に向けない）。`SOUNDING_DIR=<空のディレクトリ> SOUNDING_INSTANCE=sounding-rel SOUNDING_PORT=18080 SOUNDING_REF=<ブランチかタグ> bash install.sh`。3 つのコンテナが healthy、`/healthz` と `/` が 200、`docker compose exec sounding-worker cat /app/VERSION` が新しい版。終わったらそこで `docker compose down -v`。
- [ ] **更新**（2 回目のリリースから）：前のタグを同じように入れ、`scripts/backup.sh` を取り、新しい ref でインストーラをもう一度実行する。migration が走り、ダイジェストが残り、`scripts/restore.sh --check` で古いバックアップを復元できることを確かめる。
- [ ] CHANGELOG の節がリリースノートとして読める。

## 3. タグと公開

メンテナーが行う。**リリース PR が `main` にマージされてから**（マージ前にタグを打つと、古いコミットにタグが付く）。

```bash
git switch main && git pull && test "$(cat VERSION)" = X.Y.Z && git tag -a vX.Y.Z -m "vX.Y.Z" && git push origin vX.Y.Z
```

`test` は `VERSION` が違えばそこで止める。タグの push で CI がもう一度走り、`version.py check --tag` も確かめる。通ったら：

```bash
awk '/^## \[X.Y.Z\]/{f=1;next} /^## \[/{f=0} f' CHANGELOG.md > /tmp/notes.md
gh release create vX.Y.Z --title "vX.Y.Z" --notes-file /tmp/notes.md --latest install.sh
```

**末尾の `install.sh` は必須の asset**。`https://sounding.storydrift.dev/install.sh` はそれを配る（サイトは `releases/latest/download/install.sh` に転送する）ので、`install.sh` のない Release に Latest が付くとインストーラの入口が 404 になる。Web UI で Release を作るときも、公開の前にタグの `install.sh` を添付する。忘れたら、タグを checkout した状態ですぐ添付する：

```bash
git switch --detach vX.Y.Z && gh release upload vX.Y.Z install.sh
```

公開すると **Release assets** のワークフロー（`.github/workflows/release-assets.yml`、`scripts/check-release-assets.sh`）が走り、`install.sh` がないか、タグの `install.sh` と中身が違えば失敗する。通ったことを確かめる。asset を直したら、Actions → Release assets → Run workflow にタグを入れて再実行するか、手元で `scripts/check-release-assets.sh vX.Y.Z` を実行する（読むだけで、Release は変えない）。0.x も通常のリリースとして公開し（「Pre-release」にしない）、最新のものに Latest が付くようにする。rc は `--prerelease --latest=false`。

Release を公開したタグは動かさない・消さない。誤りは次の PATCH で直す（Release を作る前で、誰も取っていないタグなら、消して付け直してよい）。

## 4. 公開のあと

- [ ] `vX.Y.Z` の **Release assets** のワークフローが通っている（`install.sh` が添付され、タグのものと一致）。
- [ ] `curl -sSLI https://sounding.storydrift.dev/install.sh` が新しいリリースの `install.sh` に転送され、`curl -sSL https://sounding.storydrift.dev/install.sh | SOUNDING_NO_START=1 bash` が `vX.Y.Z` を選ぶ。
- [ ] GitHub Release へのリンクを付けて告知する。

## 戻すとき

利用者は `SOUNDING_REF=vX.Y.(Z-1)` でインストーラを実行して戻る。コードを戻しても migration は戻らない。新しい版がデータベースを migration していたら、更新の前に取ったバックアップを復元する（`scripts/restore.sh --yes <snapshot>`）。そのうえで問題を直し、PATCH を出す。

## 紹介サイト（Cloudflare Workers）

紹介サイトは静的な `site/`（日本語が `/`、英語が `/en/`、ビルドなし）で、ほかの pathvector のサイトと同じく Cloudflare Workers の静的アセットとして配る（[`wrangler.toml`](wrangler.toml)）。`main` に push すると Workers Builds がデプロイする。

- `install.sh` はサイトに置かない。`site/_redirects` が `/install.sh` を最新の GitHub Release に添付した `install.sh` へ 302 で転送するので、利用者に届くのはリリース済みのインストーラだけで、`main` の未リリースのものは届かない。最初の Release ができるまで `/install.sh` は 404。
- `site/_headers` がセキュリティヘッダーを付ける。
- 旧ドメイン `sounding.pathvector.dev` は当面残す。Worker（[`site-worker.js`](site-worker.js)、`run_worker_first`）が Host を見て、旧ドメインへの要求を同じパスとクエリのまま `https://sounding.storydrift.dev` へ 301 で転送する（`/install.sh` も 301 のあと新ドメインで Release へ 302）。旧ドメインをやめるときは `wrangler.toml` の route と `site-worker.js` の `OLD_HOSTS` から外す。
- 手元での確認：`npx wrangler dev`（http://localhost:8787）。

最初の設定（メンテナーが 1 回だけ行う）：

1. **手元から最初のデプロイ**（コマンドだけでできる。Worker・独自ドメインの DNS レコード・証明書ができる。`storydrift.dev` と、旧ドメインの転送のための `pathvector.dev` のゾーンが同じ Cloudflare アカウントにあること）：
   ```bash
   git switch main && git pull
   npx wrangler login     # ブラウザで Cloudflare にログイン（初回だけ。済んでいれば npx wrangler whoami で確認）
   npx wrangler deploy
   ```
2. **Workers Builds の接続**（GitHub との連携。ダッシュボードで行う。これで以後は `main` への push で自動デプロイ）：Workers & Pages → `sounding` の Worker → Settings → Builds → Connect → `pathvector-studio/sounding`。
   - ブランチ `main`、ルートディレクトリ `/`
   - ビルドコマンド：`python3 scripts/check-private-info.py`（検査に落ちればデプロイしない）。デプロイコマンド：`npx wrangler deploy`
   - ビルドの監視パス：`site/*`・`site-worker.js`・`wrangler.toml` だけを含める（アプリの変更でサイトを作り直さない）
   - Settings → Build → Branch control の **Enable Preview Builds** は外す（`main` 以外のブランチをビルドしない）。サイトの確認は手元の `npx wrangler dev` で足り、プレビュー用のホスト（`workers.dev` のプレビュー URL かプレビュー用の独自ドメイン）も用意していない
3. 確かめる：`curl -sSI https://sounding.storydrift.dev/` が 200、`curl -sSI https://sounding.storydrift.dev/install.sh` が Release の URL へ 302、`curl -sSI https://sounding.pathvector.dev/en/?a=1` が `https://sounding.storydrift.dev/en/?a=1` へ 301。

**`main` 以外のブランチで「Workers Builds: sounding」が数秒で失敗するとき**：プレビュービルド（Enable Preview Builds）が有効になっていると見られる。`main` のビルドは同じ中身で通り（30 秒ほど）、ビルドコマンドは失敗したブランチの浅い clone でも通るので、リポジトリ側の問題ではない。ビルドの記録（失敗の行）はダッシュボード（Worker → Builds）にしかない。直し方：

- 推奨：Settings → Build → Branch control で **Enable Preview Builds** を外す。PR に失敗のチェックが付かなくなる。
- あわせて **Build watch paths** が上の設定（`site/*`・`site-worker.js`・`wrangler.toml` だけ）になっているか確かめる。アプリだけを変える PR でビルドが走っているなら未設定。
- プレビューが欲しくなったら：Preview command を `npx wrangler preview`（Wrangler 4.135.0 以上）にし、プレビュー用のホスト（`workers.dev` のプレビュー URL かプレビュー用の独自ドメイン）を有効にする。ビルドコマンドは本番と同じ `python3 scripts/check-private-info.py`。

`site/`・`wrangler.toml`・`install.sh` を変える PR のマージは本番公開。毎回メンテナーの承認を取る。

## 秘密や個人の情報を公開してしまったら

1. まず秘密を失効・更新する（LLM のキー、webhook の URL、SMTP のパスワード、データベースとセッションの秘密）。履歴を書き換えても漏れは取り消せない。
2. 通常の PR でファイルから消す。
3. メンテナーの承認があるときだけ：履歴を書き換える。または受け入れて、そのコミットを理由とともに `scripts/check-private-info.py` に記録する。

<a id="changelog"></a>
## CHANGELOG

[`CHANGELOG.md`](CHANGELOG.md) は Keep a Changelog の形に、**Upgrade notes** の節を足したもの。

- 変更を入れる PR が、`[Unreleased]` に利用者向けの 1〜3 行を足す。行を足さずにマージしたエージェントのセッションは、セッションの終わりまでに足す。
- `CHANGELOG.md` に触れない PR は CI が失敗させる。ただし `skip-changelog` ラベル（CI・テストだけ、誤字の修正）か Dependabot の PR は除く。
- リリースのときに `[Unreleased]` がその版の節になり、その節がリリースノートになる。
