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
| 課金・残高 | — | HTTP 402、`insufficient_quota`、「credit balance」などの課金を理由にした拒否は `billing`。最初の 1 件で止まり（そのケースは `failed:billing`、残りは呼ばずに `not_run: billing`）、「課金ティアか残高の問題でモデルは回っていない」と表示して**終了コード 2**。キー自体は有効なことが多い。無料枠のプロジェクトでキーを発行し直す（か残高を足す）。記録は測定ではないので、`--out` がなければ一時ディレクトリに書き、`eval/runs/` の記録は上書きしない。コミットも `compare` もしない |
| キーの拒否 | — | HTTP 401・403、または 400 で理由が `API_KEY_INVALID` / `invalid_api_key`（Gemini は無効なキーを 400 で返す）は `auth`。課金と同じく最初の 1 件で止まり（そのケースは `failed:auth`、残りは呼ばずに `not_run: auth`）、「キーが拒否された（課金でもケースの結果でもない）」と表示して**終了コード 2**。記録は `--out` がなければ一時ディレクトリ（`sounding-eval-auth-<モデル>.json`）で、`eval/runs/` の記録は上書きしない。環境ファイルの `LLM_API_KEY`（貼り残し・引用符・空白）と `LLM_API_BASE` を見直す。ほかの 400（受け付けないフィールドなど）は今までどおり `failed:http_400` で止まらない |
| 中断・異常終了 | — | 途中の Ctrl-C は `interrupted`、想定外の例外は `crashed`。**それまでに終わったケースの出力と点は記録に残る**（当たったケースは `failed:interrupted` / `failed:crashed` で点なし、ただし払った費用は数える。残りは呼ばずに `interrupted` / `crashed`）。「N of M case(s) finished … partial run, not a measurement」と表示し、終了コードは Ctrl-C で **130**、例外で **2**（例外は型とスタックだけを出し、メッセージは出さない）。記録は `--out` がなければ一時ディレクトリ（`sounding-eval-interrupted-<モデル>.json` など）で、`eval/runs/` の記録は上書きしない。部分の記録なのでコミットも `compare` もせず、全ケースを回し直す |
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
(cd backend && uv run python -m sounding.evalset check)   # 13 cases ok; 版数と指紋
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
- 単価表に Gemini のモデルはないので、費用は**表のいちばん高い単価（今は `claude-opus-5-5`）で見積もる**（ログに `no price for model` の警告が 1 回出る）。無料枠なら実際の請求は 0 だが、表示される費用は多めで、`--budget-usd` はこの見積もりで止める。0 と数えて無制限に呼ぶことはない。8 ケースの初回の記録（`usage` あり）はこの見積もりで $0.16 だったので、13 ケース・15 回なら $0.3 前後。
- サーバーが `usage` を返さなかった呼び出しは、入力を UTF-8 のバイト数・出力を `LLM_MAX_OUTPUT_TOKENS` 全部として数える（警告 `returned no usage`）。既定の 16000 だと 1 回で約 $0.35 になり、13 ケース・15 回では合計 $5.2 前後。`--budget-usd 2` では途中で `not_run: budget` になる。そうなったら記録をベースラインにせず、`--budget-usd` を上げるか `LLM_MAX_OUTPUT_TOKENS` を下げて回し直す。
- 無料枠はレート制限が厳しい。`rate_limited` で止まったら `--pause-seconds 20`〜`30` を付ける。
- `400` で落ちたら、互換レイヤーが受け付けないフィールドがある。記録の `failed:http_400` を添えて報告する（このリポジトリでは実モデルで確かめていない）。

## キーを入手したら：Gemini 無料枠でそのまま回す（コピペ用）
checkout の最上位で、上から順に貼る。**キーの値はどこにも貼らない**（エディタで環境ファイルに書くだけ）。外部送信は手順 4 だけ。

### 1. 最新にする
```bash
git switch main
git pull
```

### 2. 環境ファイルを作る（キーはエディタで入れる）
```bash
mkdir -p ~/.config/sounding
(umask 077; cat > ~/.config/sounding/eval.env <<'EOF'
LLM_PROVIDER=openai
LLM_API_KEY=
LLM_API_BASE=https://generativelanguage.googleapis.com/v1beta/openai/
LLM_MODEL_MAIN=gemini-4-hydrogen
EOF
)
chmod 600 ~/.config/sounding/eval.env
${EDITOR:-vi} ~/.config/sounding/eval.env      # LLM_API_KEY= の右に Google AI Studio のキーを貼って保存
grep -c '^LLM_API_KEY=.' ~/.config/sounding/eval.env   # 1 なら入っている（値は表示しない）
```

### 2a. 環境ファイルの検査（キー不要の扱い・何も外に送らない）
キーを貼った・差し替えた直後に、モデルを呼ばずに環境ファイルだけを確かめる。手順 4 と同じ `--budget-usd` を渡す。
```bash
(cd backend && uv run python -m sounding.evalset check-env --env-file ~/.config/sounding/eval.env --budget-usd 6 --allow-high-budget)
```
- ファイルを**テキストとして読むだけ**（シェルで読み込まない・プロバイダーを作らない・接続しない）。値は表示しない。キーは「set, <文字数> characters」「empty」「placeholder」と形の問題だけを出す。`LLM_PROVIDER`・`LLM_MODEL_*`・`LLM_API_BASE` のホストは秘密ではないので表示する。
- 1 行 1 つ、`ok` / `warn` / `FAIL`。最後の行が `env: ok for run`（終了コード 0。`warn` があってもよい）か `env: problems above`（1）。ファイルが読めなければ 2。
- 見るもの：
  - 形式：権限が 600 か（ほかの人が読めれば `FAIL`）、`KEY=VALUE` でない行（中身は出さず行番号だけ）、BOM、Windows の改行（CR が値に残り、キーが拒否される）、同じキーの重複、値の前後の空白・閉じていない引用符・`$` などのシェル文字・全角文字（`eval-run.sh` がシェルで読んだとき書いたとおりにならない。`LLM_API_KEY= …` のように `=` のあとに空白があると、シェルは値を空にして残りをコマンドとして実行し、エラーにキーが出る）、使われないキー（`LLM_*` 以外）。
  - 必須：`LLM_PROVIDER` が `anthropic` か `openai`、`LLM_API_KEY` が空・`change-me`・`<…>` のままでない、`openai` なら `LLM_MODEL_MAIN`。`LLM_API_BASE` は http(s) の URL で、Gemini のホストなら `/v1beta/openai/`、127.0.0.1 以外への平文の http は `FAIL`。キーが `AIza…`（Gemini）・`sk-ant-…`（Anthropic）で始まらなければ `warn` だけ。選んだケースが分割（チャンク）されるほど長いときだけ `LLM_MODEL_CHEAP` も必須（今の 13 ケースは分割されない）。
  - 予算：`run` と同じ規則（0 以下・`--allow-high-budget` なしの 5 超は `FAIL`）。呼び出し回数（13 ケースで 15 回）と、サーバーが `usage` を返さなかったときの 1 回あたりの下限（出力の上限 `LLM_MAX_OUTPUT_TOKENS` × 出力の単価。単価表にないモデルは最高単価）を出し、予算に収まらなければ何回目までで `not_run: budget` になるかを `warn` で出す。入力の分は足していないので、実際の上限見積もりはこれより少し多い（15 回で $4.8 と出たら実際は $5.2 前後）。
  - このシェルに `LLM_*` が出ていて、ファイルにないもの（`eval-run.sh` はファイルをシェルの上に読むので、その値も実行に入る）を `warn` で名前だけ出す。
- キーが**有効か**は確かめない（それは事業者に送らないと分からない）。拒否されたら手順 4 の `STOPPED: the provider rejected the API key` のとおり。

### 3. 予行（キー不要・何も外に送らない）
テストと、**本番と同じ `scripts/eval-run.sh --env-file` の経路**を手元のモック LLM サーバー（`python -m sounding.evalmock`、OpenAI 互換・127.0.0.1 だけで待つ）に向けて通す。
```bash
scripts/test.sh tests/test_evalset.py tests/test_eval_mock_server.py
```
端末 A（モックを起動したままにする）：
```bash
cd backend
uv run python -m sounding.evalmock --port 8765 --no-usage
```
端末 B：
```bash
cat > "${TMPDIR:-/tmp}/sounding-mock.env" <<'EOF'
LLM_PROVIDER=openai
LLM_API_KEY=mock-not-a-key
LLM_API_BASE=http://127.0.0.1:8765/v1
LLM_MODEL_MAIN=gemini-4-hydrogen
EOF
scripts/eval-run.sh --env-file "${TMPDIR:-/tmp}/sounding-mock.env" --budget-usd 6 --allow-high-budget --out "${TMPDIR:-/tmp}/sounding-eval-mock.json"
```
- 期待：`REAL RUN: ... provider 'openai'` の表示（モックに向いているので外には出ない）→ 13 ケースすべて `ok`・満点 → 最後の行 `cost: $… time: …s record: …/sounding-eval-mock.json`、終了コード 0。`no usage` の警告が呼び出しごとに出る（`--no-usage` でわざと usage を返していない）。費用は 1 回約 $0.35 の上限見積もりで、合計は $5.2 前後（$6 未満）。
- モックはケースの順に 1 回分だけ答える。もう一度回すときは端末 A を Ctrl-C で止めて起動し直す。`--no-usage` を外すと usage ありの応答になる。
- `--out` を必ず付ける（付けないと `backend/eval/runs/` に書かれ、測定ではない記録が混ざる）。終わったら端末 A を止め、`rm "${TMPDIR:-/tmp}/sounding-mock.env" "${TMPDIR:-/tmp}/sounding-eval-mock.json"`。

### 4. 本実行（ここで外部送信。無料枠なら請求は 0）
```bash
time scripts/eval-run.sh --env-file ~/.config/sounding/eval.env --budget-usd 6 --allow-high-budget
```
- `--budget-usd 6 --allow-high-budget`：Gemini が `usage` を返さなかったときも 15 回ぶん（上限見積もり約 $0.35 × 15 ≈ $5.2）が収まる値。5 を超えるので `--allow-high-budget` が要る。表示される費用は最高単価での見積もりで、無料枠の実際の請求は 0。`usage` が返れば見積もりは $0.3 前後（8 ケースの初回は $0.16）。`tests/test_eval_mock_server.py` がこの値で全ケースが回りきることを固定している。
- `rate_limited` で止まったら、同じコマンドに `--pause-seconds 20` を付けて回し直す（DB は毎回作り直される。止まった記録は一時ディレクトリに書かれ、`eval/runs/` の記録は回りきったときだけ上書きされる）。
- `STOPPED: the provider refused the request for billing` と出て終了コード 2 なら、キーのプロジェクトが課金ティア（前払いの残高切れなど。2026-12-31 は HTTP 402「prepayment credits are depleted」で全ケースが未実行・費用 $0）。ケースの問題ではない。課金を有効にしていない無料枠のプロジェクトでキーを発行し直し、環境ファイルのキーを差し替えて同じコマンドを回す。
- `STOPPED: the provider rejected the API key` と出て終了コード 2 なら、キーの貼り間違い・失効・権限（`failed:auth`、全ケース未実行・費用 $0）。課金の停止とは別の表示。環境ファイルのキーを貼り直して同じコマンドを回す。
- `config_error` はキー・モデル名の未設定、`failed:http_400` は互換レイヤーが受け付けないフィールド（上の節）。

止まり方の区別（どれも記録に残る。キー不要の `tests/test_eval_mock_server.py` が固定）：

| 表示 | 記録 | 終了コード | 原因 | `eval/runs/` |
|---|---|---|---|---|
| `STOPPED: ... for billing` | `failed:billing` → 残り `billing` | 2 | 課金ティア・残高 | 書かない |
| `STOPPED: ... rejected the API key` | `failed:auth` → 残り `auth` | 2 | キー | 書かない |
| `INTERRUPTED on case ...` | 終わったケースは残る。`failed:interrupted` → 残り `interrupted` | 130 | Ctrl-C | 書かない（一時ディレクトリ） |
| `CRASHED on case ...` | 終わったケースは残る。`failed:crashed` → 残り `crashed` | 2 | 想定外の例外 | 書かない（一時ディレクトリ） |
| `STOPPED at --budget-usd on case ...` | 終わったケースは残る。当たったケース（呼び出しの途中なら `skipped:budget_exceeded` など）→ 残り `budget` | 2 | `--budget-usd` に達した | 書かない（一時ディレクトリ `sounding-eval-budget-<モデル>.json`。ベースラインにしない） |
| `STOPPED by the provider's rate limit on case ...` | 終わったケースは残る。`failed:rate_limited` → 残り `rate_limited` | 2 | レート制限 | 書かない（一時ディレクトリ `sounding-eval-rate_limited-<モデル>.json`。`--pause-seconds` で回し直す） |

`--out` がなければ、止まった記録は `eval/runs/` の完全な記録を上書きしない（前の記録との `diff` も出さない）。`--out` を付けたときはそこに書く。

### 5. 記録の検査と比較（キー不要・何も送らない）
```bash
cd backend
uv run python -m sounding.evalset validate
uv run python -m sounding.evalset rescore
uv run python -m sounding.evalset compare eval/runs/state-v1/gemini-4-hydrogen.json --report /tmp/eval-report.txt
```
ベースラインに（版数, モデル）の項目がなければ終了コード 2 と候補の項目（`{"false_agreed": …, "mandatory_failures": …, "max": {…}, "points": {…}}`）が出る。全 13 ケースが回った記録なら、それを `backend/eval/baseline.json` に `{"state-v1": {"gemini-4-hydrogen": <候補>}}` の形で書き、同じ `compare` をもう一度実行して終了コード 0 を確かめる（必須の検査の不合格か誤った合意が残っていれば 1。R12）。**今は 8 ケースで取った項目がすでにあるので、取り直すときは次の節に従う。**

### 13 ケースでベースラインを取り直す（ケースを足したあと）
今の `backend/eval/baseline.json` と `backend/eval/runs/state-v1/gemini-4-hydrogen.json` は 8 ケースで取ったもの。13 ケースで回した記録とそのまま比べると、最大値が違うので `note: the maximum differs …`（not like for like）が出る。足したケースの点が増えただけで回帰ではない。手順：

1. 上の 1〜4 をそのまま行う。記録は同じ場所（`eval/runs/state-v1/gemini-4-hydrogen.json`）に上書きされる。`git diff --stat` で 8 ケースの記録が置き換わったことを見る。
2. 記録を確かめる（キー不要）：
   ```bash
   cd backend
   uv run python -m sounding.evalset validate
   uv run python -m sounding.evalset rescore
   uv run python -m sounding.evalset compare eval/runs/state-v1/gemini-4-hydrogen.json --report /tmp/eval-report-vs8.txt
   ```
   `compare` の表は 8 ケースのベースラインとの比較（参考。最大値が違う注記が出る）。表の `total` 行が `13/13` 近くで、`skip` の行がない（`budget`・`rate_limited` で欠けていない）ことを確かめる。欠けていたらベースラインにしない（上の 4 の対処で回し直す）。
3. 候補を出す（存在しないファイルをベースラインに指定すると、比較せずに候補だけを出して終了コード 2）：
   ```bash
   uv run python -m sounding.evalset compare eval/runs/state-v1/gemini-4-hydrogen.json --baseline /tmp/no-baseline.json
   ```
4. `backend/eval/baseline.json` の `state-v1` → `gemini-4-hydrogen` の項目を、出た候補で置き換える（ほかの項目は触らない）。
5. もう一度 `validate` と `compare … --report /tmp/eval-report.txt`。最大値の注記が消え、差がすべて +0 になる。判定は必須の検査の不合格と誤った合意が 0 なら 0、残っていれば 1（R12。自分自身と比べても 1 になる）。
6. PR に、`run` の最後の行（費用・所要時間）、`time` の実測、8 ケースのベースラインとの比較（手順 2 のレポート）、新しいベースラインとの比較（手順 5 のレポート）、落ちたケースがあればその理由を書く（下の「PR に書くこと」）。足した 5 件の落ち方は [eval-cases.md](eval-cases.md) の「穴」の番号と対応づける。

所要と費用の見積もり（Gemini 無料枠、`gemini-4-hydrogen`）：

| 項目 | 見積もり | 根拠 |
|---|---|---|
| 呼び出し | 15 回（13 ケース。2 段のケースが 2 つ） | `check` の件数とケースの段数 |
| 実際の請求 | 0 | 無料枠 |
| 表示される費用（`usage` あり） | $0.3 前後 | 8 ケース・9 回の初回が $0.16（表の最高単価で見積もり） |
| 表示される費用（`usage` なし） | $5.2 前後 | 1 回約 $0.35（出力 16000 トークン × 最高単価）× 15。`--budget-usd 6 --allow-high-budget` に収まる |
| 所要時間（実行） | 数分（未計測） | 初回は測っていない。呼び出しは 1 本ずつなので、1 回数秒〜数十秒 × 15。`--pause-seconds 20` を付けるとケースの間 12 回ぶん（約 4 分）が足される |
| 所要時間（人の手） | 30 分前後 | 予行（手順 3）・本実行・検査と候補の写し・PR |
| レート制限 | 1 日の上限には通常当たらない | 15 回だけ。1 分あたりの上限に当たったら `--pause-seconds 20`〜`30` で回し直す（DB と記録は作り直される） |

所要時間は次の実行で `time` の出力を取り、この表を実測に置き換える。

### レポートの読み方
`run` と `compare` が出す表（1 行 1 ケース）：

| 列 | 意味 |
|---|---|
| `result` | `ok` 合格／`FAIL` 必須の検査に落ちた／`skip` 回っていない（理由は `failures` 列） |
| `issues` `status` `citation` `positions` `next` `changed` | 点／満点。回帰の判定に使うのは `issues`・`status`・`citation` だけ（2 以上下がると回帰） |
| `false_agr` | 根拠のない「合意」の数。**0 でなければならない** |
| `failures` | 落ちた必須の検査（`schema` 形式違い・`unknown_ref` 存在しない参照・`not_agreed` 根拠のない合意・`address` アドレスの形・`long_quote` 15 語以上の引用）、または回っていない理由（`budget`・`rate_limited`・`failed:<コード>`） |
| `total` 行 | 合格ケース数／全ケース数と、必須の検査の不合格の合計 |

`compare --report` のファイル（ベースラインがあるとき）：
- 1〜2 行目：記録の版数・モデル・指紋・プロバイダー・費用と、比べたベースライン。
- 表：点ごとの「ベースライン / 今回 / 差」と規則（`regression at -2 or more`、`not judged`、`must be 0`）。
- `note: the maximum differs …`：満点が違う＝一部のケースしか回っていない（予算・レート制限）かケースが変わった。その記録はベースラインにしない。
- `failed cases:`：落ちたケースと理由。
- 最後の行が判定：`no regression against (…)`（終了コード 0）か `REGRESSION: <理由>`（1）。比べられないときは 2。

PR には `run` の最後の行（費用・所要時間）・モデル名・`compare` の表と判定を貼る（下の「PR に書くこと」）。usage なしの応答での予算停止からレポートまでは `tests/test_eval_mock_server.py` が固定している。

## 結果とベースラインの置き場所
| もの | 場所 | 誰が書くか | コミット |
|---|---|---|---|
| 実モデルの記録（生の出力・保存された状態・点・費用・指紋） | `backend/eval/runs/<STATE_PROMPT_VERSION>/<モデル>.json` | `run`（`--out` がなければここ） | する（入力が合成なので）。`validate` を通ること |
| ベースライン | `backend/eval/baseline.json`（`{版数: {モデル: 点}}`） | 人（`compare` の候補を写す） | する（PR で数字の差を見せる） |
| 比較レポート | `--report` で指定（例 `/tmp/eval-report.txt`） | `compare` | しない（PR 本文に貼る） |
| `--fake` の記録 | `$TMPDIR/sounding-eval-fake-<variant>.json` | `run --fake` | しない（`eval/runs/` には書けない・置けば `validate` が落とす） |
| モック LLM サーバーでの予行の記録 | `--out "$TMPDIR/sounding-eval-mock.json"` | `run` | しない（必ず `--out` を付ける） |
| 受け入れ基準 7 の悪い版の記録 | `--out /tmp/eval-worse.json` | `run` | しない |

## ベースライン
- `compare` は、ベースライン（`backend/eval/baseline.json`。`{版数: {モデル: 点}}`）にその（版数, モデル）がなければ**候補の項目を表示して終了コード 2** で終わる。ベースラインは自動では書かない。人が候補を `baseline.json` に写し、PR で数字の差を見せる（R12）。
- ある場合は、点ごとの「ベースライン / 今回 / 差」の表と判定を出す。回帰の判定は R12 のとおり：必須の検査の不合格が 1 つでもある、誤った合意が 0 でない、`issues`・`status`・`citation` のどれかが 2 件以上下がる。ほかの点は表に出すだけ（`not judged`）。最大値が違う（ケースや期待値が変わった・一部のケースしか回っていない）ときは注記が出る。
- 終了コード：0 回帰なし、1 回帰、2 比べられない（ベースラインがない・ファイルの形式が違う）。

## PR に書くこと（受け入れ基準 6）
- 費用（`run` の最後の行）、所要時間、モデル名、必須の検査の結果（`compare` の表）。
- 記録（`backend/eval/runs/<版数>/<モデル>.json`）とベースラインの項目。入力が合成なので記録はコミットしてよい。ただし、生の出力にアドレスの形が出ていれば必須の検査 `address` が落ちているはずなので、コミットする前に中身を見る（`scripts/check-private-info.py` も git フックで検査する）。
- `FakeProvider` の記録（`provider` が `fake`）は測定ではないので `eval/runs/` に置かない（`validate` が落とす）。

## 前回の記録との差分（ベースラインを取り直したとき）
`compare` はベースライン（合計の点）と比べて回帰かどうかを決める。`diff` はそれとは別に、**前回の記録と今回の記録**をケースごとに並べた 1 枚を出す。採点はし直さず、記録にある点を読むだけで、判定はしない（回帰の判定は今までどおり `compare`）。

- `run` は、書き込む先（`--out`、なければ `eval/runs/<版数>/<モデル>.json`）に前の記録があれば、**実行の前に**それを読み、表のあとに差分を出す。`--previous <記録>` で比べる相手を指定できる（読めない・形式が違えば何も送らずに終了コード 2）。書き込む先にある記録が壊れているときは警告だけ出して、差分なしで回す。`--diff-report <ファイル>` で差分をファイルにも書く。
- あとからでも比べられる：`uv run python -m sounding.evalset diff <前回> <今回> [--report <ファイル>]`（終了コード 0、読めなければ 2）。コミット済みの前回の記録と比べるなら、先に `git show HEAD:backend/eval/runs/state-v1/gemini-4-hydrogen.json > /tmp/eval-prev.json` で取り出しておく。

```bash
# 取り直しの本実行（前回の記録を上書きする。差分は自動で出る）
time scripts/eval-run.sh --env-file ~/.config/sounding/eval.env --budget-usd <値> --diff-report /tmp/eval-diff.txt
# キー不要の予行：同じ --out に good → false-agreement の順で回すと、全ケースが BROKE と出る
scripts/eval-run.sh --fake good --out /tmp/eval-fake.json
scripts/eval-run.sh --fake false-agreement --out /tmp/eval-fake.json --diff-report /tmp/eval-diff.txt
```

1 枚の読み方：
| 部分 | 意味 |
|---|---|
| `before:` `after:` | 両方の記録の版数・プロバイダー/モデル・指紋・ケース数。指紋かモデルが違えば `note:` が出る（変化の原因がプロンプトかモデルか分けられない） |
| `before` `after` 列 | ケースごとの `ok`／`FAIL`／`skip`（回っていない）／`-`（その記録にないケース） |
| `change` 列 | `same`（両方合格）、`BROKE`（合格→不合格・未実行）、`fixed`（不合格→合格）、`still`（両方不合格）、`new`（今回だけ）、`gone`（前回だけ） |
| `issues` `status` `citation` | 判定に使う 3 つの点。変わったら `前>今/満点`（満点も変われば `前/満点>今/満点`） |
| `false_agr` | 今回の根拠のない「合意」の数 |
| `cost` `time` | ケースごとの費用と所要（ケースの間の待ちは含まない）。変わったら `前>今`。`?` はその記録にない値（2026-12-31 より前の記録はケースごとの費用と所要、全体の所要を持たない） |
| 下の行 | 合格ケース数・3 つの点・必須の検査の不合格・誤った合意・費用・所要の「前 -> 今」と、`BROKE:` `fixed:` `new:` などのケースの一覧 |

記録には、ケースごとの `cost_usd`・`seconds`（`outputs` の各項目）と全体の `elapsed_seconds` が加わった。どれも省略できる（前の記録もそのまま `validate` を通る）。採点・ベースライン・`compare` には使わない。PR には `compare` の表と判定に加えて、この 1 枚を貼る。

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
