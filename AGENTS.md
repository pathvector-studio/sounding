# Project Specification: Sounding — Self-Hosted Digest of Where Technical Discussions Stand

エージェント（と人）が作業を始める前に読む文書。設計の詳細は `docs/DESIGN.md`、進め方は `specs/agent-workflow.md`、進捗は `STATUS.md`。

## 1. プロジェクト概要

Sounding は、追うべき一次情報が多すぎる専門職（まずネットワークエンジニア）のための、セルフホスト型のダイジェストである。RSS と IETF メーリングリストを集め、利用者の興味プロファイルで選別し、LLM でスレッドごとに「議論の現在地」（何が争点か・合意はどこまで進んだか・何が未決着か）を要約して届ける。全部は見せない。一般向けのニュース要約とは競合させない。

- セルフホスト / OSS（MIT）。Docker Compose で動く
- LLM は利用者のキー持ち込み（Anthropic / OpenAI を切り替えられる）
- 全文は再配布しない。要約＋出典リンク
- まずは狭く（RSS ＋ IETF ML）、将来は情報源を広げる（`docs/DESIGN.md` 1.4）

## 2. 技術スタック

- Python 3.12、FastAPI、SQLAlchemy、Alembic、uv
- PostgreSQL 16
- Docker Compose（`sounding-db` / `sounding-worker` / `sounding-web`）
- 紹介サイト：`site/`（静的 HTML、Cloudflare Pages）

## 3. 実装の進め方

`docs/DESIGN.md` 9 章の段階計画に従う。各段は着手前に `specs/<name>.md` を書いてユーザーの承認をもらう。モックアップ（`TODO` コメントだけの実装）で済ませない。

## 4. 進捗ステータス & 再開手順（エージェントはまずここを読むこと）

> 最終更新: 2026-11-12

### 4.1 段の進捗
| 段 | 状態 | 備考 |
|---|---|---|
| 立ち上げ（調査・命名・設計・雛形・開発の仕組み） | ✅ 完了 | `docs/SURVEY.md`、`docs/DESIGN.md` |
| 0. スパイク（IETF ML の取得手段、削減率の測定） | ✅ 完了 | `docs/spike-phase0.md`。取得は匿名 IMAP が主 |
| 1. `SourceAdapter`・取得・DB | ✅ 完了 | `specs/phase1.md`。IETF ML（IMAP）と RSS を worker が定時取得 |
| 2. LLM 抽象化・前処理・「現在地」の生成と差分更新 | ✅ 完了 | `specs/phase2.md`。worker が日次で会話の「現在地」を差分更新 |
| 3. 選別・ダイジェスト・Web UI・配信 | ✅ 完了 | `specs/phase3.md`。日次のダイジェストを Web UI・API・Atom・email・webhook で届ける（実チャネルへの配信確認は残り） |
| 4. インストール・公開モード・バックアップ・紹介サイト | ✅ 完了 | `specs/phase4.md`。install.sh、公開モード（LAN・Tailscale・Cloudflare）、バックアップ、紹介サイト（Workers、`/install.sh` は最新 Release へ転送）。v0.1.0 で最初のリリース（Tailscale の実機確認は残り） |

### 4.2 確定済みの設計判断（再検討しない）
- 名前は **Sounding**（2026-11-07）。リポジトリ `pathvector-studio/sounding`、サイト `sounding.storydrift.dev`（2027-01-01 に `sounding.pathvector.dev` から移行。旧ドメインは当面残して 301 で転送）、コンテナ接頭辞 `sounding-`。
- **MVP は狭く**：情報源は RSS と IETF メーリングリスト（利用者が選んだリストのみ）だけ。Datatracker は MVP 直後の最初の拡張（2026-11-07）。
- **情報源はアダプタで差し替え可能にする**（`SourceAdapter`）。IETF 固有の知識はアダプタとプロンプトの差し込み部分に閉じ込め、「現在地」の生成は情報源に依存させない。
- 実装言語は Python（biblioflow の backend と同じ型、2026-11-07）。
- ライセンスは **MIT**（2026-11-07）。本番依存に GPL / AGPL / SSPL / BUSL / Elastic / Commons Clause / 非商用のライセンスを入れない。
- 紹介サイトは**同じリポジトリの `site/`**（2026-11-07）。`site/` か `install.sh` を変える PR のマージは本番公開なので毎回ユーザーの承認を取る。紹介サイトには**名前の由来を必ず載せる**（`docs/DESIGN.md` 4.4）。
- **取り込みは共有の層、利用者のものは別の層**（2026-11-08、`specs/phase1.md` の原則）。取得・会話（`conversations`、スレッドの一般化）・イベント（`events`）・「現在地」は利用者の列を持たない。送信者は表示名＋情報源ごとの識別子（メールは HMAC）で、アドレスは保存しない。
- RSS は「現在地」形式の対象外（通常の項目要約）。
- 出力は要約＋出典リンクのみ。取得した本文は `CONTENT_RETENTION_DAYS` を過ぎたら削除する。
- LLM 既定は `none`（キーを入れるまで何も外に送らない）。

### 4.3 ルール
- **秘密**：実値はコミット・PR・issue・ドキュメント・メモリ・会話の要約・scratchpad に書かない。`.env` の中身は表示しない（キー名と「設定済み・空・`change-me` のまま」だけを出す）。新しい秘密は `.env.example` にダミー値で足す。実体はリポジトリの外の `~/.config/sounding/` に置く（`LOCAL_DEV.md`）。
- **公開リポジトリに書かないもの**（ファイル・コミットメッセージ・PR 本文・issue のすべて）：LAN の IP、`*.local` のホスト名、ホームのパス、個人のメールアドレス、tailnet 名、開発用ホスト名、同じマシンのほかのプロジェクトやサービスの名前・運用の詳細。例には `192.168.1.10`、`digest.example.com`、`you@example.com`、`<host>.<tailnet>.ts.net` を使う。手元の情報は `AGENTS.local.md`（git に入らない）に書く。`scripts/check-private-info.py` が git フックと CI で検査する。
- **clone したら最初に** `git config core.hooksPath .githooks`。
- コミットのメールは GitHub の noreply アドレスを使う。
- ブランチの更新は rebase + force push ではなく `git merge origin/main`。
- PR ごとに `CHANGELOG.md` の `[Unreleased]` に利用者向けの 1〜3 行を足す（CI・テストだけの PR は `skip-changelog` ラベル）。
- バージョンは `VERSION` だけで決める（`RELEASING.md`）。タグの push と GitHub Release の作成はユーザーが行う。
- 権限と承認の範囲は `specs/agent-workflow.md`（`.claude/settings.json` と `.claude/hooks/guard.py` が補助する）。無人の開発ループ（`/loop dev-loop スキルを 1 回まわす`、作業キューは `specs/backlog.md`）も同じ文書の「ループ」。

### 4.4 環境の再開手順
```bash
cd <checkout>
git config core.hooksPath .githooks     # 初回だけ
git fetch && git status
cat STATUS.md                            # 進行中・承認待ち・詰まり
cat AGENTS.local.md                      # ローカル固有のこと（なければユーザーに聞く）
```

起動（環境ファイルと `config/profile.yaml` を用意したあと。手順の詳細は `README.md`）：
```bash
docker compose up -d --build
docker compose exec sounding-worker python -m sounding status
docker compose exec sounding-worker python -m sounding fetch --once    # 手動で 1 回取得
docker compose exec sounding-worker python -m sounding summarize --once # 要約（LLM_PROVIDER が none なら skipped）
docker compose exec sounding-worker python -m sounding show <会話ID>     # 保存した「現在地」を表示
docker compose exec sounding-worker python -m sounding deliver --digest <ID> [--channel email|webhook] [--force]  # ダイジェストを手動で再送（送信済みは --force でだけ）
docker compose exec sounding-worker python -m sounding digest --once --no-deliver  # 今の期間のダイジェストを作る（同じ期間はその場で作り直す）
docker compose exec sounding-worker python -m sounding show-digest [ID]  # 保存したダイジェストを表示（既定は最新）
docker compose exec sounding-worker python -m sounding hash-password     # WEB_PASSWORD_HASH の値を作る（README「Web UI」）
```
`sounding-web`（Web UI、`http://localhost:${SOUNDING_PORT}`）も `docker compose up` で一緒に起動する（`SESSION_SECRET` は 32 バイト以上必須。`WEB_PASSWORD_HASH` が空ならログインなしで、全ページに警告の帯が出る）。ホストで直接動かすときは `cd backend && uv run python -m sounding.web`（ポート 8080）。
テスト（実 PostgreSQL。スキップは不可）：
```bash
docker run -d --rm --name sounding-test-db -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=sounding_test \
  -p 127.0.0.1:55432:5432 postgres:16
cd backend && TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:55432/sounding_test \
  uv run pytest -q -rs -p no:cacheprovider
docker stop sounding-test-db
```
ホストで直接動かすときは `cd backend && uv run python -m sounding fetch --once`（要約は `summarize --once`、表示は `show <会話ID>`）（`DATABASE_URL` などを環境に出しておく）。
イメージは名前付きコンテキストでビルドする：`docker build --build-context repo=. backend`（`VERSION` を入れるため）。
