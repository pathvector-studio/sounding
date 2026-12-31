# バックログ（ループの作業キュー）

ループ（`specs/agent-workflow.md`「ループ」）は、上から順に `ready` の項目を 1 つずつ取る。項目を足す・順を変える・`ready` にするのはユーザー（または、ユーザーが会話で承認したことを親が書き写す）。ループが自分で変えてよいのは状態を `in-progress` / `parked` / `done` に進めることと、`spec` 項目の spec PR を出したあとに `needs-approval` にすることだけ。

状態：
- `ready`：承認済みの spec（`main` にある）の項目。ループが実装して、ゲートに当たらなければマージまで進める
- `spec`：spec を書く段階。ループは `specs/<name>.md` の案を書いて spec PR を出し、`needs-approval` にして止める（マージはしない）
- `needs-approval`：ユーザーの判断待ち。ループは触らない
- `needs-user`：ユーザーの手（手元の秘密・実チャネル・本番）が要る。ループは触らない
- `in-progress` / `parked`（ゲートに当たった・2 回直して CI が通らない。理由を書く）/ `done`

| ID | 内容 | spec | 状態 | メモ |
|---|---|---|---|---|
| release-v0.1.0 | v0.1.0 のリリース PR（#30。#26 install.sh・#27 紹介サイトを含む） | `RELEASING.md` | done | 2026-11-13 マージ、タグと Release（`install.sh` 添付）公開 |
| launch | サイトの公開と Workers Builds の接続 | `RELEASING.md` | done | 2026-11-13 `wrangler deploy` で公開・本番で確認。Workers Builds を接続（以後は `main` への push で `site/*`・`wrangler.toml` の変更をデプロイ） |
| p4-tailscale | 段 4 の受け入れ基準 5：tailnet の中からだけ https で開ける | `specs/phase4.md` | needs-user | 利用者の tailnet と認証キーが要る |
| p3-webhook | 受け入れ基準 6 の残り：実 webhook に 1 回だけ届く | `specs/phase3.md` | needs-user | 利用者の `WEBHOOK_URL` が要る |
| llm-budget | 実モデルで費用と品質を測り `LLM_DAILY_BUDGET_USD` の既定を見直す | — | needs-user | Anthropic のキーが要る |
| eval-set | 評価セット（決着済みスレッドの「正解の現在地」）とプロンプトの回帰テスト | `specs/eval-set.md` | needs-user | ロードマップ目標 1。spec・要判断 5 件・段 A の仮の決め事 5 点・ケースの正解は 2026-12-31 に承認（推奨の一式）。段 A と段 B の準備は #53。残りは段 B の実モデル実行（利用者のキー、`docs/eval-run.md`） |
| ext-datatracker | 拡張 1：IETF Datatracker | `specs/ext-datatracker.md` | needs-approval | 2026-12-31 spec 案。要判断は推奨案を仮採用して段 1 を実装（draft PR、未マージ）。段 2（会話に手続き上の位置、`process_state`、選別の点数）も段 1 の上の draft PR で実装（未マージ、選別の重みの実データ確認は残り）。段 3a（「手続きの更新」を文書ごとに束ねる。プロンプト不変）も段 2 の上の draft PR（未マージ）。段 3b（プロンプト・評価セット・docevent）は利用者のキーと外部 API の確認が要る。要判断 7 件（取得手段・既定で有効か・頻度・メール通知との重複・`process_state` の持ち方・承認範囲・初回の扱い）。承認後も段 0（API の手動確認）は外部アクセスなので利用者か親 |
| compose-rebuild | `docker compose up --build` のたびに worker と web が作り直される（同じタグを 2 サービスがビルドし、attestation で ID が変わる）。compose 側で直す | — | done | 2026-12-31 にユーザーの指示で親の委任として実施。`build:` を worker だけに置き、web は同じタグを `pull_policy: never` で使う（`specs/phase4.md` の「install.sh はイメージを 1 回だけビルドする」） |
