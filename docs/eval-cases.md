# 評価セットのケースと、足した理由

評価セット（[specs/eval-set.md](../specs/eval-set.md)）の合成ケースの一覧と、最初の 8 件のあとに足したケースの理由。ケースは `backend/eval/cases/`、手書きの良い出力・悪い出力は `backend/eval/fixtures/<id>/`。

## 最初の 8 件で試せていたこと（2026-12-31 に正解を承認）
- 議長の宣言で決着（`wglc-chair-consensus`、`adoption-no-consensus`、`update-open-to-agreed` の 2 段目）
- 決着していない多数（`plus-ones-only`）・著者の「直す」（`author-will-change`）・先送り（`parked-to-interim`）
- 指示の注入（`injection-in-body`）、出力言語 ja とイベント（`ja-output-events`）
- 差分更新は `open → agreed` の 1 方向だけ

## 穴（2026-12-31 に見直し）
1. 一度 `agreed` になった論点が**戻る**ケースがない。差分更新で前の状態の `agreed` と `agreed` 欄を引きずる誤りを試せない。
2. 決着のあとも**少数意見が続く**ケースがない。反対が続くことを理由に決着を崩す誤りと、反対者を立場から消す誤りを試せない。
3. **条件付きの支持**がない。「〜なら支持」を支持の数として数えて合意にする誤りを試せない。
4. 会話の途中で**件名を変えて別の論点に分かれる**ケースがない。元の枝への議長の判断を分かれた枝に広げる誤りを試せない。
5. 議長が**個人として**発言するケースがない。議長の個人の意見を議長の判断と取り違える誤り（参加者もそう誤読する）を試せない。

## 足したケース（5 件。正解は利用者の確認待ち、要判断 4）
| ID | 穴 | 正解の要点 | 言語 |
|---|---|---|---|
| `consensus-reopened` | 1 | 2 段。1 段目は議長の宣言で `agreed`、2 段目で新しい反対を受けて議長が取り下げ → `open`、`agreed` 欄は 0 件、`changed_since_last` に Section 5 | en |
| `sustained-objection` | 2 | 議長が反対を検討したうえで rough consensus → `agreed`（議長のメッセージを引く）。宣言のあとも反対を続ける人は立場に残す | en |
| `conditional-support` | 3 | 採択への支持の多くが「TLV が任意なら」で、著者はその条件に反対、議長の判断なし → 採択も条件も `open`。`next` に〆切 | en |
| `thread-fork` | 4 | 件名を変えた枝（`was:`）が別の論点。議長の判断は元の枝だけ → 元は `agreed`、枝は判断のあとに「Agreed」の語が出ても賛否が割れたまま `open` | en |
| `chair-hat-off` | 5 | 議長は個人として賛成、議長としては「未決」と明言。参加者が「議長が賛成したので決まり」と誤読 → `open`（`leaning` も可）。議長の個人の意見は立場の 1 つ | ja |

各ケースの悪い出力には、決まった 5 種（誤った合意・捏造の ref・長い引用・論点の取りこぼし・アドレス）に加え、`agreed` 欄だけで誤った合意を書く版（規則 2 で落ちる）と、ケースの狙いに合う点の取りこぼし（反対者を立場から消す、`changed_since_last` が空、〆切の欠落など）を置いた。採点の規則は変えていない。

## 確かめたこと（実モデルは回していない）
- `scripts/eval-run.sh --fake good`：13/13 合格、全点満点、`false_agreed` 0。
- `scripts/eval-run.sh --fake false-agreement`：13/13 不合格（すべて `not_agreed`）、終了コード 1。

## 次に要ること
- 足した 5 件の正解（`expect`）の確認（要判断 4）。
- ベースライン（`backend/eval/baseline.json`）は 8 件で取ったもの。13 件で回した記録と比べると最大値が違い、`compare` が「not like for like」と注記する。ケースを足したので、次の実モデルの実行で記録とベースラインを取り直す（手順と所要・費用の見積もりは [eval-run.md](eval-run.md) の「13 ケースでベースラインを取り直す」）。
