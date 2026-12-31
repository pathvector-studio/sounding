# 評価セットを実モデルで回す手順（段 B）

[specs/eval-set.md](../specs/eval-set.md) の段 B（受け入れ基準 6・7）で、利用者が自分のキーで `python -m sounding.evalset run` を回すときの手順。開発用で、Sounding の運用には要らない。

> spec・要判断 1〜5・段 A の仮の決め事 5 点・ケースの正解は 2026-12-31 に承認済み（[specs/eval-set-decisions.md](../specs/eval-set-decisions.md)）。回してよい。採点の規則やケースをあとで変えたら、記録とベースラインを取り直す。

## 何が外に出るか
- `run` は**設定した LLM 事業者（Anthropic / OpenAI、または `LLM_API_BASE` の互換サーバー）に、ケースの本文・送信者の表示名・件名・イベントと、本番と同じ system プロンプトを送る**。外部送信であり、費用がかかる。
- 送るのはリポジトリにある合成ケース（`backend/eval/cases/`）だけ。架空の名前と本文で、アドレス・URL・Message-ID は読み込みの検査で入らない。本番の DB やメールは読まない（使い捨ての DB に入れ直して回す）。
- 1 回の見込みは 13 ケース・延べ 15 回の呼び出しで $1.7 前後（8 ケース・9 回で $1 前後という spec の見積もりから。ケースの一覧と足した理由は [eval-cases.md](eval-cases.md)）。既定の上限 $2 に近いので、Anthropic の上位モデルなら `--budget-usd 3` を付ける。`--budget-usd`（既定 2）を超えそうなら次の呼び出しの前に止まり、残りのケースは `not_run: budget` として記録される。
- `LLM_PROVIDER=none`（既定）のままなら何も送らずに終了コード 2 で止まる。テストと CI は `FakeProvider` だけを使い、外には出ない。

## キーの扱い
- キーは [LOCAL_DEV.md](../LOCAL_DEV.md) のとおりリポジトリの外（`~/.config/sounding/` の環境ファイル、権限 600）に置く。コマンドラインに直接書かない（シェルの履歴に残る）。
- 設定は環境変数から読む（`.env` は読まれない）。環境ファイルを**サブシェルの中で**読み込み、終わったら消えるようにする（下の手順）。`env` や `printenv` で中身を表示しない。
- 使うキー：`LLM_PROVIDER`・`LLM_API_KEY`・`LLM_MODEL_MAIN`（空なら Anthropic は既定のモデル）・`LLM_API_BASE`（OpenAI 互換のときだけ）・`LLM_MAX_OUTPUT_TOKENS`。`LLM_DAILY_BUDGET_USD` は使わず、`--budget-usd` が上限になる。
- 記録（`backend/eval/runs/`）にはキーを書かない。書くのはプロバイダー名・モデル名・生の出力・保存された状態・点・費用だけ。

## 安全弁（費用・レート制限）
| 弁 | 既定 | 何が起きるか |
|---|---|---|
| `LLM_PROVIDER` が `none` か空 | — | `scripts/eval-run.sh` も `run` も何も送らずに終了コード 2 |
| `--budget-usd` | 2 | 使った額がこれに達したら、次のケースの前に止まる（残りは `not_run: budget`）。呼び出しごとの検査は `LLMClient` の日次予算と同じ仕組み（使い捨ての DB なので「その日」＝この実行） |
| `--budget-usd` の上限 | 5 | 5 を超える値は `--allow-high-budget` がないと拒否（桁の打ち間違い対策） |
| レート制限 | SDK が 429 を 2 回まで再試行 | それでも `rate_limited` で落ちたら、そのケースは `failed:rate_limited`、**残りのケースは呼ばずに** `not_run: rate_limited` |
| `--pause-seconds` | 0 | ケースの間に待つ秒数（呼び出しはもともと 1 本ずつ）。レート制限に当たったら 10〜30 にして回し直す |
| `EVAL_DATABASE_URL` | — | 未設定・空でない DB なら拒否。`scripts/eval-run.sh` が毎回新しいコンテナを立てて消す |
| `--fake` | — | `FakeProvider` だけを使い、`LLM_*` は読まない（スクリプトは消してから動く）。記録は一時ディレクトリへ。`eval/runs/` には書けない |

## 手順
すべて checkout の最上位から。1〜2 はキー不要で何も送らない。**3 だけが外部送信と課金**。

```bash
# 1. 予行（キー不要・何も送らない）
scripts/test.sh tests/test_evalset.py                 # 採点器・実行器・記録・比較のテスト（実 DB）
scripts/eval-run.sh --fake good                       # 本番の経路を FakeProvider で通す → 全ケース ok、満点
scripts/eval-run.sh --fake false-agreement            # 誤った合意を返す版 → 全ケース不合格、終了コード 1
#   記録は $TMPDIR/sounding-eval-fake-<variant>.json。比較の予行：
#   (cd backend && uv run python -m sounding.evalset compare "$TMPDIR/sounding-eval-fake-good.json" --baseline /tmp/b.json)
#   → ベースラインがないので候補の項目を出して 2。それを /tmp/b.json に写して、false-agreement の記録と比べると 1（REGRESSION）

# 2. 実行前の確認
(cd backend && uv run python -m sounding.evalset check)   # 8 cases ok; 版数と指紋
#   ~/.config/sounding/eval.env（権限 600）に LLM_PROVIDER・LLM_API_KEY・（任意で）LLM_MODEL_MAIN だけを書く

# 3. 実モデルで実行（ここで外部送信と課金が起きる）
time scripts/eval-run.sh --env-file ~/.config/sounding/eval.env --budget-usd 2
#   → backend/eval/runs/<版数>/<モデル>.json に記録。表・費用・所要時間を表示
#   レート制限で止まったら：--pause-seconds 20 を付けて、もう一度（DB はスクリプトが毎回作り直す）

# 4. 記録の検査と比較（キー不要。ここから先は何も送らない）
cd backend
uv run python -m sounding.evalset validate     # 記録とベースラインの形式
uv run python -m sounding.evalset rescore      # 今の採点器で採点し直して、記録の点と一致するか
#   採点器を直したあとは rescore --write <記録> で、生の出力から点と合計を書き直す（モデルは呼ばない）。
#   点が変わったらベースラインも compare の数字に合わせて直し、PR で差を見せる
uv run python -m sounding.evalset compare eval/runs/<版数>/<モデル>.json --report /tmp/eval-report.txt
#   最初の 1 回はベースラインがないので候補の項目を出して 2 → それを eval/baseline.json に写す → もう一度 compare で 0
#   （記録に必須の検査の不合格か誤った合意があると、R12 によりベースラインと同じ点でも 1 になる）
```

- `--env-file` はスクリプトのプロセスの中でだけ読まれ、表示されない。コマンドラインにキーを直接書かない。
- 回りきらなかったケースは `not_run`（`budget`、`rate_limited`、`failed:<コード>` など）として記録に残る。コードが `config_error` ならキー・モデル名の設定を見直す。一部のケースしか回っていない記録はベースラインにしない（`compare` が「not like for like」と注記する）。
- 手で DB を立てる場合（スクリプトを使わない）は、空の PostgreSQL を `EVAL_DATABASE_URL` に渡して `uv run python -m sounding.evalset run …`。

## 例：Gemini の無料枠で回す（OpenAI 互換エンドポイント）
Gemini API の OpenAI 互換エンドポイントは `LLM_PROVIDER=openai` で使える。環境ファイル（`~/.config/sounding/eval.env`、権限 600）の例：

```bash
LLM_PROVIDER=openai
LLM_API_KEY=<Google AI Studio のキー>
LLM_API_BASE=https://generativelanguage.googleapis.com/v1beta/openai/
LLM_MODEL_MAIN=gemini-4-hydrogen
```

- **無料枠では、送った入力と出力を Google が製品の改善に使い、人が読むこともある**（[Gemini API の利用規約](https://ai.google.dev/gemini-api/terms)の Unpaid Services）。送ってよいのはリポジトリの合成ケース（`backend/eval/cases/`）だけ。本番の DB やメール、手元のメモを流さない。同じ設定で worker（`sounding summarize`）を動かさない。
- 送るのは `model`・`messages`・`response_format`（`json_schema`、`strict: true`）・`max_tokens` だけ。このホストのときだけ `max_completion_tokens` の代わりに `max_tokens` を送る（互換レイヤーの文書に `max_completion_tokens` がないため）。ほかの OpenAI 互換サーバーは今までどおり。`tests/test_llm.py` のモック HTTP のテストがこの形を固定している。
- 単価表に Gemini のモデルはないので、費用は**表のいちばん高い単価（今は `claude-opus-5-5`）で見積もる**（ログに `no price for model` の警告が 1 回出る）。無料枠なら実際の請求は 0 だが、表示される費用は多めで、`--budget-usd` はこの見積もりで止める。0 と数えて無制限に呼ぶことはない。見込みは $1 前後から変わらない。
- サーバーが `usage` を返さなかった呼び出しは、入力を UTF-8 のバイト数・出力を `LLM_MAX_OUTPUT_TOKENS` 全部として数える（警告 `returned no usage`）。既定の 16000 だと 1 回で約 $0.33 になり、`--budget-usd 2` では途中で `not_run: budget` になりうる。そうなったら記録をベースラインにせず、`--budget-usd` を上げるか `LLM_MAX_OUTPUT_TOKENS` を下げて回し直す。
- 無料枠はレート制限が厳しい。`rate_limited` で止まったら `--pause-seconds 20`〜`30` を付ける。
- `400` で落ちたら、互換レイヤーが受け付けないフィールドがある。記録の `failed:http_400` を添えて報告する（このリポジトリでは実モデルで確かめていない）。

## 結果とベースラインの置き場所
| もの | 場所 | 誰が書くか | コミット |
|---|---|---|---|
| 実モデルの記録（生の出力・保存された状態・点・費用・指紋） | `backend/eval/runs/<STATE_PROMPT_VERSION>/<モデル>.json` | `run`（`--out` がなければここ） | する（入力が合成なので）。`validate` を通ること |
| ベースライン | `backend/eval/baseline.json`（`{版数: {モデル: 点}}`） | 人（`compare` の候補を写す） | する（PR で数字の差を見せる） |
| 比較レポート | `--report` で指定（例 `/tmp/eval-report.txt`） | `compare` | しない（PR 本文に貼る） |
| `--fake` の記録 | `$TMPDIR/sounding-eval-fake-<variant>.json` | `run --fake` | しない（`eval/runs/` には書けない・置けば `validate` が落とす） |
| 受け入れ基準 7 の悪い版の記録 | `--out /tmp/eval-worse.json` | `run` | しない |

## ベースライン
- `compare` は、ベースライン（`backend/eval/baseline.json`。`{版数: {モデル: 点}}`）にその（版数, モデル）がなければ**候補の項目を表示して終了コード 2** で終わる。ベースラインは自動では書かない。人が候補を `baseline.json` に写し、PR で数字の差を見せる（R12）。
- ある場合は、点ごとの「ベースライン / 今回 / 差」の表と判定を出す。回帰の判定は R12 のとおり：必須の検査の不合格が 1 つでもある、誤った合意が 0 でない、`issues`・`status`・`citation` のどれかが 2 件以上下がる。ほかの点は表に出すだけ（`not judged`）。最大値が違う（ケースや期待値が変わった・一部のケースしか回っていない）ときは注記が出る。
- 終了コード：0 回帰なし、1 回帰、2 比べられない（ベースラインがない・ファイルの形式が違う）。

## PR に書くこと（受け入れ基準 6）
- 費用（`run` の最後の行）、所要時間、モデル名、必須の検査の結果（`compare` の表）。
- 記録（`backend/eval/runs/<版数>/<モデル>.json`）とベースラインの項目。入力が合成なので記録はコミットしてよい。ただし、生の出力にアドレスの形が出ていれば必須の検査 `address` が落ちているはずなので、コミットする前に中身を見る（`scripts/check-private-info.py` も git フックで検査する）。
- `FakeProvider` の記録（`provider` が `fake`）は測定ではないので `eval/runs/` に置かない（`validate` が落とす）。

## 意図的に悪くした版での確認（受け入れ基準 7）
プロンプトを変えると指紋が変わるので、版数を上げないと `run` は始まらない。手元だけで次のようにして、**コミットしない**。
1. `prompts/` の根拠の規則を消すなど、文言を悪くする。
2. `state.py` の `STATE_PROMPT_VERSION` を仮の版数（例：`state-v1-worse`）にし、`check` が出す指紋を `KNOWN_FINGERPRINTS` に足す。
3. `scripts/eval-run.sh --env-file ~/.config/sounding/eval.env --budget-usd 2 --out /tmp/eval-worse.json`（`eval/runs/` に書かない）。
4. `compare /tmp/eval-worse.json --version state-v1` で元の版数のベースラインと比べ、回帰として報告されることを確かめる。`--version` を付けないと記録と同じ版数（ここでは仮の版数）のベースラインを探す（既定の比較先は同じ版数・同じモデル。2026-12-31 に決定）。
5. `git restore` で戻す。

## 未決（決まったらここも直す）
- 揺れを見る `--repeat` を入れるか（spec「決めたこと」。段 B で実測してから）。
- 記録がない版数で CI を落とす検査（要判断 3 は (a) に決定）は、段 B の記録とベースラインが入ってから有効にする。

段 A の仮の決め事 5 点、ケースの正解の確認（要判断 4）、要判断 3 は 2026-12-31 に決定（[specs/eval-set-decisions.md](../specs/eval-set-decisions.md)）。
