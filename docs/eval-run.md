# 評価セットを実モデルで回す手順（段 B）

[specs/eval-set.md](../specs/eval-set.md) の段 B（受け入れ基準 6・7）で、利用者が自分のキーで `python -m sounding.evalset run` を回すときの手順。開発用で、Sounding の運用には要らない。

> **まだ回さない。** spec の承認、要判断 1〜5、段 A の PR に書いた仮の決め事、ケースの正解の確認（要判断 4）が済んでからにする。これらで採点の規則やケースが変わると、記録とベースラインを取り直すことになる。

## 何が外に出るか
- `run` は**設定した LLM 事業者（Anthropic / OpenAI、または `LLM_API_BASE` の互換サーバー）に、ケースの本文・送信者の表示名・件名・イベントと、本番と同じ system プロンプトを送る**。外部送信であり、費用がかかる。
- 送るのはリポジトリにある合成ケース（`backend/eval/cases/`）だけ。架空の名前と本文で、アドレス・URL・Message-ID は読み込みの検査で入らない。本番の DB やメールは読まない（使い捨ての DB に入れ直して回す）。
- 1 回の見込みは 8 ケース・延べ約 9 回の呼び出しで $1 前後（spec「決めたこと」）。`--budget-usd`（既定 2）を超えそうなら次の呼び出しの前に止まり、残りのケースは `not_run: budget` として記録される。
- `LLM_PROVIDER=none`（既定）のままなら何も送らずに終了コード 2 で止まる。テストと CI は `FakeProvider` だけを使い、外には出ない。

## キーの扱い
- キーは [LOCAL_DEV.md](../LOCAL_DEV.md) のとおりリポジトリの外（`~/.config/sounding/` の環境ファイル、権限 600）に置く。コマンドラインに直接書かない（シェルの履歴に残る）。
- 設定は環境変数から読む（`.env` は読まれない）。環境ファイルを**サブシェルの中で**読み込み、終わったら消えるようにする（下の手順）。`env` や `printenv` で中身を表示しない。
- 使うキー：`LLM_PROVIDER`・`LLM_API_KEY`・`LLM_MODEL_MAIN`（空なら Anthropic は既定のモデル）・`LLM_API_BASE`（OpenAI 互換のときだけ）・`LLM_MAX_OUTPUT_TOKENS`。`LLM_DAILY_BUDGET_USD` は使わず、`--budget-usd` が上限になる。
- 記録（`backend/eval/runs/`）にはキーを書かない。書くのはプロバイダー名・モデル名・生の出力・保存された状態・点・費用だけ。

## 手順
作業は checkout の `backend/` で行う。DB は `scripts/test.sh` と同じ要領で、空の使い捨てのものを立てる（ほかの DB を指すと「空でない」として断る）。

```bash
cd backend

# 0. キーなしで確かめる（何も送らない）
uv run python -m sounding.evalset check        # ケースの読み込みと、プロンプトの版数・指紋
../scripts/test.sh tests/test_evalset.py        # FakeProvider で記録 → 検査 → 比較の予行（使い捨ての DB を自分で立てて消す）

# 1. 使い捨ての PostgreSQL
docker run -d --rm --name sounding-eval-db -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=sounding_eval \
  -p 127.0.0.1:55433:5432 postgres:16

# 2. 実行（ここで外部送信と課金が起きる）。環境ファイルはサブシェルの中でだけ読む
(
  set -a; . ~/.config/sounding/eval.env; set +a
  EVAL_DATABASE_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:55433/sounding_eval \
    uv run python -m sounding.evalset run --budget-usd 2
)
# → eval/runs/<版数>/<モデル>.json に記録、表と費用を表示。所要時間は time を前に付けて測る

# 3. 片付け
docker stop sounding-eval-db

# 4. 記録の検査（キー不要。ここから先は何も送らない）
uv run python -m sounding.evalset validate     # 記録とベースラインの形式
uv run python -m sounding.evalset rescore      # 今の採点器で採点し直して、記録の点と一致するか
uv run python -m sounding.evalset compare eval/runs/<版数>/<モデル>.json --report /tmp/eval-report.txt
```

- `~/.config/sounding/eval.env` は例。`LLM_*` の行だけを入れた別のファイルにしておくと、ほかの秘密を読み込まずに済む。
- 回りきらなかったケースは `not_run`（`budget`、`failed:<コード>` など）として記録に残る。コードが `config_error` ならキー・モデル名の設定を見直す。
- 同じ DB でもう一度回すときは、コンテナを止めて立て直す。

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
3. 上の手順 1〜3 で `run --out /tmp/eval-worse.json`（`eval/runs/` に書かない）。
4. `compare /tmp/eval-worse.json --version state-v1` で元の版数のベースラインと比べ、回帰として報告されることを確かめる。`--version` を付けないと記録と同じ版数（ここでは仮の版数）のベースラインを探す（既定の比較先は段 A で仮に置いたもの。下の「未決」）。
5. `git restore` で戻す。

## 未決（決まったらここも直す）
- 段 A の仮の決め事 5 点（`positions` の形、`not_agreed` の判定、`agreed_range` を点に入れるか、URL を読み込みで落とすか、`compare` の既定の比較先）。`agreed_range` の扱いが変わると、記録とベースラインの点の欄も変わる（形式の検査は採点器の点の名前に従う）。
- ケースの正解の確認（要判断 4）、記録がない版数を CI で落とすか（要判断 3）、揺れを見る `--repeat` を入れるか（spec「決めたこと」。段 B で実測してから）。
