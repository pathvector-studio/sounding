# 拡張 1：IETF Datatracker（ext-datatracker）

> 状態: **案**（2026-12-31）。段 3 のうちプロンプトに触れない 3a（文書単位の束ね）も段 2 の上の draft PR で実装した（「段 3a」）。段 2 も推奨案のまま実装した（段 1 の上の draft PR。「要件（段 2）」「実装メモ（段 2）」）。要判断 1〜7 は推奨案を仮採用して段 1 を実装した（draft PR。採用の理由は「要判断」の末尾の「採用（2026-12-31）」、実装で決めた細部は「実装メモ（段 1）」）。段 0（API の手動確認）と受け入れ基準 8 は 2026-12-31 に実施した（「段 0 の手動確認の結果」）。要判断 1〜7 の確定は利用者の承認を待つ。`docs/DESIGN.md` 1.2・1.4・2.2・3.1・3.2・3.4・8 章の「Datatracker」と、`specs/roadmap.md` の拡張 1 を具体化する。前提は段 1〜3（`specs/phase1.md`〜`specs/phase3.md`）と評価セット（`specs/eval-set.md`。要判断 5 (a) のとおり段 B の実モデル実行が済んだので着手する）。バックログの `ext-datatracker`。

## 目的
ML の議論だけでは「合意がどこまで進んだか」を LLM の読み取りに頼ることになる（`docs/DESIGN.md` 1.2）。Datatracker には draft の改版・WG 採択・WG Last Call・IESG 評価・RFC 公開といった**客観的な手続き上の位置**がある。これを取り込み、

1. ダイジェストの「手続きの更新」を、WG のリストに通知メールが流れない変化（IESG の状態、RFC Editor のキューなど）まで含めて正確にする。
2. 会話に「その draft がいま手続きのどこにいるか」（`process_state`。LLM ではなく取得値）を添える。
3. （後の段）「現在地」の生成に手続き上の位置を骨格として渡す。

完了の目安（この spec の段 1）：**追跡中の WG と draft について、Datatracker 上の状態の変化が、重複なく「手続きの更新」に載る**。LLM の呼び出しとプロンプトは変えない。

## 確認済みの事実（リポジトリのコードとドキュメントから）
外部への実アクセスはこの spec の作成では行っていない。以下はリポジトリの中で確かめられることだけ。

- **設定の枠はある**：`backend/sounding/config.py` に `ietf_datatracker_base`（既定 `https://datatracker.ietf.org`）、`.env.example` に `IETF_DATATRACKER_BASE`。どこからも使われていない。
- **イベントの枠はある**：`events`（`backend/sounding/models.py`）は情報源に依存しない形で、段 1 は自動送信メールから `ietf.id_action`・`ietf.wg_adoption_call`・`ietf.last_call`・`ietf.publication`・`ietf.other_notice` を作る（`classify.py`。件名の規則、`ref` は件名・本文の先頭の draft 名で、版数つき。例 `draft-example-foo-03`）。
  - 一意制約は `unique(item_id, kind)`。**`item_id` が NULL のイベントは重複を防げない**（PostgreSQL の一意制約は NULL 同士を区別する）。Datatracker のイベントは item を持たないので、別の重複排除の鍵が要る。
- **ダイジェストの「手続きの更新」は item 前提**：`digest.py` の `_events` は `Item` を外部結合し、item がないイベントを飛ばす。追跡の判定は「リスト名（`sources.key`）が追跡中の WG」か「`ref` が追跡中の draft の前方一致」。表示の題名と URL は item（メールの件名とアーカイブ URL）から取る。Datatracker のイベントを載せるにはここを変える。
- **`process_state` の枠**：`state.py` は保存する「現在地」に常に `process_state: null` を入れる（`final["process_state"] = None`）。差分更新のプロンプトに前回の状態を渡すときは `process_state` と `sources` を外す（`_previous_for_prompt`）。評価セットも同じく外して比べる（`evalset.py`）。Web UI のテンプレートは `process_state` をまだ表示しない。
- **「現在地」のプロンプトに入るイベント**は `events.conversation_id` がその会話のものだけ（`state.py` の `summarize_conversation`）。Datatracker のイベントは会話を持たないので、何もしなければプロンプトは変わらない。
- **プロンプトを変えると利用者の手が要る**：評価セットの要判断 3 (a) により、`STATE_PROMPT_VERSION` の指紋が変わった版に実モデルの記録（`backend/eval/runs/`）がなければ CI が落ちる。プロンプトに手続き上の位置を入れる変更は、利用者のキーによる実行とセットになる。
- **プロファイル**：`ietf.working_groups`（WG 名＝リスト名）と `ietf.drafts`（前方一致の文字列。検証は文字列であることだけ）がある。`docs/DESIGN.md` 2.1 の例のコメントは「WG 名を書くと ML と Datatracker の両方を追う」。
- **`sources.kind`** は検査制約で `ietf_mail` と `rss` だけ。`docs/DESIGN.md` 8 章は `datatracker` を想定し、`documents(name, wg, rev, state, state_since, updated_at)` を「Datatracker 由来」として挙げている（未作成）。
- **HTTP の取得の型**：RSS のアダプタ（`sources/rss.py`）が `httpx` で、`User-Agent: Sounding/<VERSION> (+…; <FETCH_CONTACT>)`、タイムアウト `EXTERNAL_TIMEOUT_SECONDS`、リダイレクト 5 回・応答 5 MiB の上限、`http`/`https` 以外の拒否を持つ。テストは `httpx.MockTransport`。**新しい依存は要らない**（`httpx` と標準ライブラリの `json` で足りる）。
- **取得ジョブ**（`jobs.py` の `run_fetch`）：プロファイルと `sources` を突き合わせ、ソースごとに逐次取得し、1 ソースの失敗はほかを止めず、ソースごとに `job_runs` を 1 行、3 回連続の失敗で警告。IETF ML は `FETCH_CONTACT` が未設定なら `skipped`。
- `docs/DESIGN.md` 2.1 の例のフィードに `https://datatracker.ietf.org/feed/rfc/` があり、Datatracker が Atom フィードも出していることを前提にしている（中身の形はリポジトリでは未確認）。

### 段 0 の手動確認の結果（2026-12-31、利用者の承認を受けた親が実施）
実 `datatracker.ietf.org` への読み取り専用の GET だけ（認証なし、`User-Agent` は Sounding とリポジトリの URL）。WG は `sidrops` の 1 つ。応答の本文はリポジトリに入れていない。人の情報の項目は表示も保存もしていない。

- **`robots.txt`**：`Disallow: /doc/pdf/` だけ。`/api/` の取得は禁じられていない。頻度の目安の記載はない。
- **状態の表** `/api/v1/doc/state/?format=json&limit=1000`：200、1 ページ（`meta.total_count` 182、`next` null）、57,475 バイト（展開後。gzip で届く）。各要素は `resource_uri`・`slug`・`name`・`type`（`/api/v1/doc/statetype/<種類>/`）など。想定どおり。
- **文書の一覧** `/api/v1/doc/document/?format=json&type=draft&limit=100&group__acronym=sidrops`：200、1 ページ（`total_count` 68）、112,525 バイト（展開後）。`meta` は `limit`・`offset`・`next`・`previous`・`total_count`。各要素に `name`・`rev`（文字列）・`title`・`time`（`2026-12-23T14:34:26Z` の形、UTC）・`states`（状態の URI の配列）・`stream`（URI）・`group`（URI）・`rfc`・`rfc_number` がある。想定どおり。
- **ずれ 1：`order_by=-time` は 400**（`The 'time' field does not allow ordering.`）。実装から `order_by` を外した。並びはサーバ任せなので、`DATATRACKER_MAX_DOCS_PER_SOURCE` で切るときは新しい順ではない（切られた文書は差分の対象外になるだけで、誤ったイベントは作らない）。
- **ずれ 2：RFC になった draft でも `rfc`・`rfc_number` は null**（2023 年以降、RFC は別の文書）。`documents.rfc_number` はふつう NULL になる。公開は `draft` の状態 `rfc` と IESG の状態「RFC Published」で取れる（R6 の対応はそのまま効く）。
- **置き換え先**：文書の資源に `replaced_by` に当たる項目はない（実装メモのとおり NULL、置き換えは `draft` の状態「Replaced」の変化で載る）。
- **WG の一覧の中身**：WG に結びついた個人 draft（「Candidate for WG Adoption」「Replaced」など）・期限切れ・RFC 済みも含む。68 件の状態の種類は `draft` 68、`draft-iesg` 68、`draft-stream-ietf` 66、`draft-iana-review` 30、`draft-iana-action` 27、`draft-iana-experts` 6、`draft-rfceditor` 3。
- **受け入れ基準 8（表示の一致）**：実装のアダプタ（`DatatrackerAdapter.fetch_snapshot`）で `group:sidrops` を 1 回取得し、**1 回の取得は 2 リクエスト**（状態の表 1 ＋文書の一覧 1）、68 文書、`unknown_states` なし。`draft-ietf-sidrops-rtr-yang` について、取得した値（版 16、Active、WG の状態 Submitted to IESG for Publication、IESG の状態 IESG Evaluation、IANA review Version Changed - Review Needed、IANA expert review Expert Reviews OK、最終更新 2026-12-23）が Datatracker の文書のページの表示と一致した。DB への書き込み（`documents`・イベント）は実 DB では通していない（差分とイベントは合成の応答のテストで確かめている）。
- **リクエスト数の合計**：11 本（`robots.txt` 2、状態の表 4、文書の一覧 3、文書のページ 1、文書 1 件の API 1）。確認用の補助スクリプトの不具合（gzip の二重展開）での再送 2 本と、`order_by` の 400 の確認 2 本を含む。

## 未確認の前提（段 0 の手動確認で確かめる）
以下は Datatracker について一般に知られている形で、**この spec の作成では確かめていない**。設計はこれを前提に書くが、実装の前に段 0（下の「段階分け」）で 1 回ずつ確かめ、違えばこの spec を直してから進む。**2026-12-31 に確かめた結果は上の「段 0 の手動確認の結果」**（1〜3 行目と 5 行目は確認済み、ただし `order_by` は使えない。4 行目の docevent は段 3 の範囲なので未確認。6 行目は取らない方針のまま）。

| 前提 | 使いみち | 違ったときの代わり |
|---|---|---|
| 認証なしの読み取り API（`/api/v1/…`、`?format=json`、`limit`/`offset` と `meta.next` のページ送り）がある | 取得の主手段（要判断 1 (a)） | 要判断 1 の (c)（Atom フィード） |
| 文書の一覧を WG で絞れる（例：`/api/v1/doc/document/?group__acronym=<wg>&type=draft`）、名前の前方一致で絞れる（例：`name__startswith=`） | WG と draft の前方一致から追跡対象の文書を 1〜数リクエストで得る | 文書ごとの取得（リクエスト数が文書数に比例するので、頻度を下げる） |
| 文書の応答に版数（`rev`）・題名・最終更新時刻・状態（`states`：文書の状態、WG の状態 `draft-stream-ietf`、IESG の状態 `draft-iesg` など）がある。状態は別の資源（`/api/v1/doc/state/…`）への参照で、slug と表示名が引ける | 状態のスナップショットと差分 | 文書ごとの `/doc/<name>/doc.json` |
| 文書ごとの出来事の履歴（`/api/v1/doc/docevent/?doc__name=…&time__gt=…`）がある。Last Call の締め切りもここにある | 段 3 の「次の動き」（締め切り） | 段 3 で別手段を探す |
| `robots.txt` と利用案内が `/api/` の低頻度の自動取得を禁じていない。明示的な頻度の目安があればそれに従う | 取得してよいか・頻度 | 禁じられていれば Atom か ML の通知メールだけに切り替える（要判断 1 (d)） |
| 文書の人（著者・議長）の情報はメールアドレスを含みうる | 取得しない・保存しない | — |

段 0 の確認は外部への実アクセスなので、**利用者か、利用者の承認を受けた親が手で行う**（ループは行わない）。結果は「確認済みの事実」に移し、使った URL の形・応答の大きさ・リクエスト数だけを書く（応答の本文はリポジトリに入れない）。

## 要件

### 取得
- [x] R1: **情報源の種類 `datatracker`** を足す。`sources` の行は**追跡の単位ごと**に作る：`key` は `group:<wg>`（`ietf.working_groups` の各 WG）と `prefix:<draft の前方一致>`（`ietf.drafts` の各項目）。`url` は Datatracker 上の WG・検索のページ。プロファイルから消えたら `enabled=false`（段 1 と同じ。データは消さない）。`ietf.extra_lists` は WG ではないので Datatracker の対象にしない。
- [x] R2: **`DatatrackerAdapter`**（`sources/datatracker.py`）は 1 回の取得で、そのソースの追跡対象の文書（WG の現役の draft、または前方一致の draft）の**現在の状態の一覧**を返す（要判断 1 (a)）。リクエストは WG または前方一致ごとに 1 本（ページ送りを含めて上限 `DATATRACKER_MAX_PAGES`、既定 5）。状態の表示名の対応表は 1 回の実行で 1 度だけ引いてメモリに持つ。
  - 取得するのは文書名・版数・題名・WG・ストリーム・状態（種類ごとの slug と表示名）・RFC 番号（あれば）・置き換え先（あれば）・最終更新時刻だけ。**要旨（abstract）・著者・人の情報は取らない**。
  - `User-Agent`・タイムアウト・リダイレクトと応答の大きさの上限・URL の検査は RSS のアダプタと同じもの（共通部分を関数に切り出す）。
  - `FETCH_CONTACT` が未設定なら IETF ML と同じく `skipped`（`fetch_contact_not_set`）。`IETF_DATATRACKER=off`（要判断 2）なら Datatracker のソースは作らない（既存の行は `enabled=false`）。
- [x] R3: **前方一致の検証**。`ietf.drafts` の項目は `draft-` で始まり、`draft-` の後に少なくとも 2 つの区切り（例 `draft-ietf-sidrops-`）があるものだけを Datatracker の対象にする。短すぎる前方一致（`draft-`、`draft-ietf-`）は取得せず、そのソースを `skipped`（`prefix_too_broad`）にする（ML の選別には従来どおり使う）。1 ソースの文書数の上限は `DATATRACKER_MAX_DOCS_PER_SOURCE`（既定 200）。超えた分は `counts.truncated` に数を残す。
- [x] R4: **取得の頻度**は要判断 3 に従う。推奨 (a) なら既存の `fetch` ジョブ（毎時）の中で、IETF ML → Datatracker → RSS の順に回す。

### スナップショットと差分（共有の層）
- [x] R5: **`documents` テーブル**（共有の層。利用者の列なし）に文書ごとの最新のスナップショットを持つ：`name`（版数なし、一意）、`rev`、`title`、`group_acronym`、`stream`、`states`（jsonb：状態の種類 → `{slug, name}`）、`rfc_number`、`replaced_by`、`dt_updated_at`（Datatracker の最終更新時刻）、`first_seen_at`、`last_seen_at`、`updated_at`。複数のソース（WG と前方一致）から同じ文書が来ても 1 行。
- [x] R6: **差分からイベントを作る**。取得したスナップショットを `documents` と比べ、変わったものごとに `events` を 1 行作る（`source_id` は取得したソース、`item_id`・`conversation_id` は NULL、`ref` は版数つきの文書名、`data` に `origin: "datatracker"`・状態の種類・前と後の slug と表示名・URL）。種類の対応：

  | 変化 | `events.kind` |
  |---|---|
  | 版数が上がった | `ietf.id_action`（既存） |
  | WG の状態が「採択の呼びかけ」になった | `ietf.wg_adoption_call`（既存） |
  | WG の状態が「WG Last Call 中」、または IESG の状態が「Last Call 中」になった | `ietf.last_call`（既存） |
  | IESG の状態が「承認」、または文書の状態が RFC になった | `ietf.publication`（既存） |
  | 上以外の状態の変化（WG 文書になった、IESG に提出、AD 評価、RFC Editor のキュー、期限切れ、置き換え、など） | `ietf.state_change`（新規。ラベル「手続きの状態の変化」） |

  既存の種類を使うのは、メールの通知と同じ出来事を同じ種類で数え、ダイジェストで束ねられるようにするため（R9）。
- [x] R7: **初回の扱い**は要判断 7 に従う。推奨 (a) なら、`documents` にまだない文書は行を作るだけで**イベントを作らない**（追跡を始めた日に全文書の「WG 文書になった」が並ばないように）。
- [x] R8: **重複排除**。`events` に `dedupe_key`（NULL 可）と、それに対する一意制約を足す。Datatracker のイベントの鍵は `dt:<文書名>:<状態の種類>:<後の slug>:<dt_updated_at>`（版数は `dt:<文書名>:rev:<版数>`）。同じ文書が WG と前方一致の 2 つのソースから来ても、同じ取得を 2 回しても、イベントは 1 つ。メールのイベントは従来どおり `dedupe_key` NULL（`unique(item_id, kind)` で防ぐ）。

### 表示
- [x] R9: **ダイジェストの「手続きの更新」**（`digest.py` の `_events`）：
  - item のないイベントも載せる。Datatracker のイベントの題名は「文書名：前 → 後」（例 `draft-example-foo: WG Document → In WG Last Call`）、URL は Datatracker の文書のページ（`<IETF_DATATRACKER_BASE>/doc/<name>/`）。
  - 追跡の判定に「`data.group` が追跡中の WG」を足す（Datatracker のソースの `key` はリスト名ではないため）。
  - **メールの通知との重複**は要判断 4 に従う。推奨 (a) なら、同じ文書（版数を除いた名前）・同じ種類・発生日の差が 1 日以内のメールのイベントと Datatracker のイベントは 1 行にまとめ、Datatracker の方を見せる（メールのアーカイブへのリンクは添える）。
  - 表示のラベルに `ietf.state_change` を足す（ja・en）。
- [x] R10: **状態のページと CLI**：`sources`・`status`・Web UI の状態のページに Datatracker のソースが出る（既存の表がソースの種類を問わないことを確かめる）。`status` に `documents` の数を足す。

### 失敗時の振る舞い
- [x] R11: 1 ソースの失敗はほかを止めない（段 1 と同じ）。失敗したソースの `documents` とイベントは**一切書かない**（ソース単位のトランザクション。途中までのスナップショットで差分を作ると、まだ取っていない文書が「消えた」ように見えるため）。エラーは決めた短い符号だけ（`http_<status>`、`timeout`、`unexpected_response`、`too_large`、`too_many_pages`）。応答の本文はログにも DB にも入れない。
- [x] R12: **429 と 503**（混雑）を受けたら、その実行の残りの Datatracker のソースはすべて `skipped`（`rate_limited`）にして次の定時まで待つ（同じホストなので続けて叩かない）。その場での再試行はしない。`Retry-After` があれば、その時刻までは次の定時でも Datatracker を取りに行かない（`sources.cursor` に持つ）。
- [x] R13: **応答の形が想定と違う**（必要な項目がない、型が違う）ときは `unexpected_response` で失敗させ、推測で埋めない。知らない状態の slug は失敗にせず、slug をそのまま表示名にして記録する。
- [x] R14: Datatracker が落ちていても、ML・RSS の取得、要約、ダイジェストはふだんどおり動く。3 回連続の失敗は既存の警告と、ダイジェストの健康状態（期間内に失敗したジョブ）に出る。

### 安全と個人情報
- [x] R15: Datatracker から**人の情報（名前・メールアドレス）を取らない・保存しない**。全テーブルの検索でアドレスの形が出ないことをテストする（段 1 と同じ方法）。
- [x] R16: `documents` は本文ではなく手続きのメタデータなので `CONTENT_RETENTION_DAYS` の対象にしない（題名と状態だけを持つ）。

### 段 2（会話に手続き上の位置を添える）
- [x] R17: **会話と文書の結びつき**（`sounding/process.py`、問い合わせだけで列は足さない）：会話の件名に出る draft 名、次にその会話のイベントの `ref`（自動送信メールの「I-D Action: draft-…-04」など）を、版数を除いて出た順に集め、`documents` に行があるものだけを最大 3 件（`MAX_LINKED_DOCUMENTS`）結びつける。
- [x] R18: **見出しの状態**：文書の状態の種類から 1 つを選ぶ。文書の状態が終わり（RFC・置き換え・期限切れ・取り下げ）ならそれ、なければ RFC Editor の状態、なければ IESG の状態（「I-D Exists」以外）、なければストリームの状態（WG なら「In WG Last Call」など）、なければ文書の状態。「いつから」は、その状態に変わった Datatracker のイベントを Sounding が見ていればその日（初回の取得の時点ですでにそうだった状態にはない）。
- [x] R19: **表示**：ダイジェストの会話の行（本文の `conversations[].process`、テキスト・HTML のメール、webhook の行の先頭）と Web UI の会話ページ・API（`process`）に `[In WG Last Call] draft-…-04（いつから）` を出す。値は表示のときの `documents` の現在値で、文書のページへのリンクつき。`IETF_DATATRACKER=off` のときは更新されない値なので出さない。
- [x] R20: **`state_json.process_state`**（要判断 5 (a)）：要約のジョブが新しい版を保存するとき、結びついた最初の文書の値を `docs/DESIGN.md` 3.2 の形（`doc`・`state`・`since`、加えて `state_type`）で写す。なければ null、`IETF_DATATRACKER=off` なら null。**プロンプトには入れない**（`_previous_for_prompt` が外す。`STATE_PROMPT_VERSION` は `state-v1` のまま、指紋の検査が通ることで確かめる）。会話ページには「この版を作ったとき：[…]」として出し、CLI の `show` にも 1 行出す。
- [x] R21: **選別の点数**（`docs/DESIGN.md` 2.2 の 3）：期間内に起きた、結びついた文書の Datatracker のイベントの数を `process_changes`（重み 1.0）、そのうち節目（採択の呼びかけ・Last Call・公開と承認）の数を `process_milestones`（重み 2.0、上乗せ）として点数に足し、`reasons_json.components` と `weights` に残す。節目 1 つで合計 3.0（キーワード 1 つの一致と同じ）。会話が選別の候補になる条件（期間内の人の発言）は変えない。
- [x] R22: **イベントを作る状態の種類を絞る**（段 1 の PR で残った点）：差分からイベントを作るのは `draft`・`draft-stream-*`・`draft-iesg`・`draft-rfceditor` だけ。IANA の状態（`draft-iana-review`・`draft-iana-action`・`draft-iana-experts`）などは `documents.states` には記録するがイベントにしない。

## 既存の会話モデルへの写像
`docs/DESIGN.md` 1.4 は拡張 1 の「現在地」の単位を draft としている。この spec では次のように写す。

| Datatracker | Sounding | 理由 |
|---|---|---|
| 文書（draft）の現在の状態 | `documents` の 1 行（共有の層） | 会話ではない。議論の発言がないので「現在地」を LLM で作る対象にしない |
| 状態の変化・改版 | `events`（`item_id` NULL、`dedupe_key`） | 段 1 で「拡張 1 も同じテーブルに入る」と決めた枠 |
| 文書と ML の会話の結びつき | 段 2：会話の件名と、会話の中の自動送信メールのイベントの `ref` から文書名（版数なし）を引く。`conversations` に列は足さず、問い合わせで結ぶ | 1 つの会話が複数の文書に触れることがあり、文書の側も複数の会話を持つ。保存すると付け替え（会話の統合）で崩れる |
| 「現在地」の `process_state` | 段 2：表示のとき `documents` から現在値を引く。加えて生成のときの値を `state_json.process_state` に写す（要判断 5） | `process_state` は取得値だけ（`docs/DESIGN.md` 3.2）。LLM に書かせない |
| 文書単位の束ね（「動きがあった文書」） | 段 3 | 段 3 のスコープ外の宿題（`specs/phase3.md`）。束ねの単位が決まってから |

`conversations` と `conversation_states` の形は変えない。Datatracker の会話（`conversations` の行）は作らない。

## 段階分け
| 段 | 内容 | 動くもの | 人の手 |
|---|---|---|---|
| 0 | **手動の確認**：上の「未確認の前提」を 1 つずつ確かめる。sidrops 程度の WG 1 つで、文書の一覧の取得に何リクエスト・何 KiB かかるかを測る | spec の「確認済みの事実」が埋まる | 外部アクセスなので利用者（か承認を受けた親） |
| 1 | **最小**：R1〜R16。種類 `datatracker`、アダプタ、`documents`、差分のイベント、`dedupe_key`、ダイジェストの「手続きの更新」、状態のページ | 追跡中の WG・draft の状態の変化と改版が、メールの通知と重複せずに「手続きの更新」に載る。WG のリストに流れない IESG・RFC Editor の変化も載る。LLM とプロンプトは不変 | 実装はループで進められる（CI は偽の HTTP だけ）。最後に実 Datatracker で 1 回取る確認だけ利用者か親 |
| 2 | **会話に手続き上の位置を添える**：会話と文書の結びつき、Web UI の会話ページとダイジェストの会話の行に `[In WG Last Call]` のような状態、`state_json.process_state` への記録。選別の点数に「状態の変化」を足す（`docs/DESIGN.md` 2.2 の 3） | 会話の横に、その draft のいまの手続き上の位置が出る | 選別の重みの変更は実データで順位を見る（利用者か親） |
| 3 | **「現在地」の骨格にする**：プロンプトに手続き上の位置と Last Call の締め切りを渡す、文書単位の束ね（「動きがあった文書」）、評価セットのケースに `process_state` を足す | 「現在地」の `status_line`・`next` が手続きの事実と食い違わなくなる | `STATE_PROMPT_VERSION` が変わるので実モデルの記録が要る（評価セットの要判断 3 (a)）。利用者のキー |

この spec で承認を求めるのは**段 0〜2**（要判断 6）。段 3 はプロンプトと評価セットの形式を変えるので、段 2 の結果を見てから別の spec にする。

## スコープ外
- 文書ごとの出来事の履歴（docevent）の取り込み。段 1 はスナップショットの差分だけなので、2 回の取得の間に 2 回変わったときは最後の状態しか見えない（毎時なら実害は小さい）。必要になったら段 3 で足す。
- 認証の要る API、Datatracker への書き込み、通知の購読。
- WG 以外のストリーム（IRTF・IAB・独立投稿）の状態の作り込み。状態の種類は汎用に記録するが、ラベルの対応は IETF ストリームの主なものだけ。
- 会合（議題・議事録・スライド）。拡張 5。
- GitHub（拡張 2）。
- `docs/DESIGN.md` の段 3 以降の宿題（Web UI でのプロファイル編集など）。

## 受け入れ基準（段 1）
1. `scripts/test.sh`（実 DB）がすべて通る。CI は `httpx.MockTransport` と合成の応答（`draft-example-…`、架空の WG `example-wg`）だけを使い、外部に接続しない。
2. **冪等**：同じ応答で取得を 2 回しても `documents` と `events` の行は増えない。同じ文書を WG と前方一致の 2 つのソースから取っても、イベントは 1 つ。
3. **初回**：追跡を始めた最初の取得では `documents` だけができ、イベントはできない（要判断 7 (a) のとき）。
4. **差分**：合成の応答で WG の状態を「WG Document」→「In WG Last Call」に、版数を `-03` → `-04` に変えると、`ietf.last_call` と `ietf.id_action` が 1 つずつでき、`digest --once --no-deliver` の「手続きの更新」に Datatracker の文書のページへのリンクつきで載る。同じ日に同じ文書の I-D Action の通知メールがあっても 1 行にまとまる（要判断 4 (a) のとき）。
5. **失敗**：500・タイムアウト・壊れた JSON・必要な項目の欠けた応答で、そのソースは `failed`、`documents` とイベントは変わらず、ほかのソース（ML・RSS・ほかの WG）は取得される。429 で残りの Datatracker のソースが `skipped`（`rate_limited`）になり、`Retry-After` の時刻までは取りに行かない。
6. **切り替え**：`IETF_DATATRACKER=off`、`FETCH_CONTACT` 未設定のどちらでも Datatracker へのリクエストは 0（MockTransport で数える）。短すぎる前方一致は取得されない。
7. **個人情報**：全テーブルの検索でメールアドレスの形が出ない。ログに `FETCH_CONTACT` が出ない（caplog）。
8. **手動（利用者か親）**：実 Datatracker から追跡中の WG を 1 回取得し、`documents` の状態が Datatracker の文書のページの表示と一致すること、1 回の取得のリクエスト数を PR に書く。

## 実装計画（PR 単位。承認後）
0. **手動の確認**（利用者か親）：「未確認の前提」を確かめ、この spec の「確認済みの事実」を直す PR（spec だけ）。
1. **取り込み**：migration `0005`（`sources.kind` に `datatracker`、`documents`、`events.dedupe_key` と一意制約）、HTTP の共通部分の切り出し（RSS の挙動は変えない）、`sources/datatracker.py`、プロファイルからのソースの作成と前方一致の検証、差分とイベント、失敗時の振る舞い、`fetch` ジョブの順序、`.env.example`（`IETF_DATATRACKER`・`DATATRACKER_MAX_PAGES`・`DATATRACKER_MAX_DOCS_PER_SOURCE`）、テスト（受け入れ基準 1〜3・5〜7）。
2. **表示**：ダイジェストの「手続きの更新」（item のないイベント、メールの通知との束ね、ラベル）、状態のページと `status`、README（何を取りに行くか・止め方）、CHANGELOG（受け入れ基準 4）。最後に受け入れ基準 8（手動）。
3. **段 2**：会話と文書の結びつき、会話ページとダイジェストの状態の表示、`state_json.process_state` の記録、選別の点数。プロンプトは変えない（`STATE_PROMPT_VERSION` は据え置き。指紋の検査で確かめる）。

依存の追加はない（`httpx`・`json`・既存の SQLAlchemy と Alembic）。

## 要判断
1. **取得の手段**
   - (a) 読み取り API（JSON）で、WG・前方一致ごとに文書の現在の状態を取り、前回のスナップショットとの差分からイベントを作る（推奨。リクエストが WG の数に比例して少ない。差分なので重複排除が素直。状態の slug が取れるので判定が件名の規則より正確）。
   - (b) 読み取り API の出来事の履歴（docevent）を時刻のカーソルで追う。2 回の取得の間の変化も全部見えるが、出来事の種類が多く、文書ごとに問い合わせが要るかもしれない（段 0 で確かめる）。段 3 で必要なら足す。
   - (c) Datatracker の Atom フィード（WG・文書ごと）を既存の RSS のアダプタで取る。実装は最小だが、状態を題名の文章から読むことになり、件名の規則と同じ弱さが残る。
   - (d) 新しく取りに行かず、ML に流れる通知メール（段 1 のイベント）だけを使う。外部アクセスは増えないが、WG のリストに流れない変化（IESG・RFC Editor）は見えない。
2. **既定で有効にするか**
   - (a) `ietf.working_groups` と `ietf.drafts` を書けば Datatracker も追う（`docs/DESIGN.md` 2.1 のコメントどおり）。`.env` の `IETF_DATATRACKER=off` で止められる（推奨。更新した利用者の取得先が 1 つ増えることを CHANGELOG の Upgrade notes と README に書く）。
   - (b) プロファイルに `ietf.datatracker: true` と書いたときだけ追う（明示的。ただし DESIGN の説明と食い違い、書き忘れると拡張が効かない）。
3. **取得の頻度**
   - (a) 既存の `fetch` ジョブ（`FETCH_INTERVAL_MINUTES`、既定 60 分）と同じ（推奨。1 回のリクエストは WG と前方一致の数＋状態の対応表で、5 WG なら 10 本前後。設定を増やさない。段 0 の確認で目安が示されていればそれに合わせる）。
   - (b) Datatracker だけ間引く（`DATATRACKER_INTERVAL_MINUTES`、既定 360）。より控えめだが設定が 1 つ増え、変化の時刻の精度が落ちる。
   - (c) 日次、要約（06:00）の前に 1 回。最小だが「手続きの更新」の発生時刻が粗くなり、差分で中間の状態を見落としやすい。
4. **メールの通知との重複**
   - (a) 両方を `events` に残し、ダイジェストで同じ文書・同じ種類・1 日以内のものを 1 行に束ねて Datatracker の方を見せる（推奨。取り込みは情報源ごとに正直に残し、束ねは表示の層でやる。Datatracker が落ちている日もメールの通知で載る）。
   - (b) Datatracker で追っている文書については、メールの通知からイベントを作らない（行は少ないが、Datatracker の障害の日に何も載らず、取り込みの層が別の情報源の有無に依存する）。
   - (c) 束ねずに両方を載せる（実装は最小だが同じ出来事が 2 行並ぶ）。
5. **`process_state` の持ち方**（段 2）
   - (a) 表示のときは `documents` の現在値を見せ、生成のときの値も `state_json.process_state` に写して履歴に残す（推奨。表示は常に最新、版の履歴から「この版を作ったときはどの状態だったか」も辿れる）。
   - (b) 表示のときの現在値だけ（`state_json.process_state` は null のまま）。単純だが履歴が残らない。
   - (c) 生成のときの値だけ。会話に新着がない限り版が作られないので、状態だけが変わったときに古い値が出続ける。
6. **この spec で承認する範囲**
   - (a) 段 0〜2。段 3（プロンプトと評価セットの形式の変更、文書単位の束ね）は段 2 の結果を見て別の spec にする（推奨。ロードマップ目標 1 の「質が固まるまで広げない」に合わせ、プロンプトは別に評価してから変える）。
   - (b) 段 0〜3 をまとめて承認し、段 3 の詳細は実装の PR で詰める。
7. **初回（追跡を始めたとき）の扱い**
   - (a) スナップショットだけを作り、イベントは作らない（推奨。追跡の開始やプロファイルの変更のたびに「手続きの更新」が全文書で埋まるのを防ぐ）。
   - (b) 文書の最終更新が直近 N 日（例 7 日）以内のものだけイベントを作る。始めた日の状況が少し分かるが、前の状態が分からないので「前 → 後」の「前」が空になる。

### 採用（2026-12-31、段 1 の実装のため推奨案を仮採用。利用者の承認で確定）
| 要判断 | 採用 | 理由 |
|---|---|---|
| 1 取得の手段 | (a) 読み取り API のスナップショットの差分 | リクエストが WG・前方一致の数に比例して少ない。状態の slug で判定でき、件名の規則より正確。差分なので `dedupe_key` による重複排除が素直。履歴（b）は段 3 で要るときに足せる |
| 2 既定で有効か | (a) プロファイルに WG・draft があれば追う。`IETF_DATATRACKER=off` で止める | `docs/DESIGN.md` 2.1 の説明（WG を書くと ML と Datatracker の両方を追う）と一致し、書き忘れで拡張が効かない事故がない。取得先が 1 つ増えることは README と CHANGELOG に書いた |
| 3 取得の頻度 | (a) 既存の `fetch` ジョブ（毎時）の中で ML → Datatracker → RSS の順 | 1 回のリクエストは「WG と前方一致の数＋状態の表 1 本」で少なく、設定を増やさない。混雑の応答（429・503）では残りを止め `Retry-After` まで待つので、間引き（b）がなくても控えめにできる |
| 4 メールの通知との重複 | (a) 両方を `events` に残し、ダイジェストで束ねる | 取り込みの層を情報源ごとに正直に保ち、束ねは表示の層だけでやる。Datatracker が落ちた日もメールの通知で載る |
| 5 `process_state` | (a)（段 2 で実装） | 表示は常に最新、版の履歴からその時点の状態も辿れる。段 1 では触らない |
| 6 承認の範囲 | (a) 段 0〜2 | プロンプトと評価セットを変える段 3 は、段 2 の結果を見てから別の spec にする（ロードマップ目標 1） |
| 7 初回 | (a) スナップショットだけ、イベントなし | 追跡の開始やプロファイルの変更のたびに「手続きの更新」が全文書で埋まるのを防ぐ |

## 実装メモ（段 1）
段 0 の手動確認の前に、上の「未確認の前提」の形（Tastypie 形式の `/api/v1/`）を仮定して実装した。テストは `httpx.MockTransport` の合成の応答だけ。段 0 で形が違えば、`sources/datatracker.py` の解釈だけを直す（`documents`・差分・ダイジェストは形に依存しない）。

- **リクエスト**：状態の表 `/api/v1/doc/state/?format=json&limit=1000` をアダプタ 1 つにつき 1 回（worker は取得のたびにアダプタを作るので、取得 1 回に 1 回）。文書は `/api/v1/doc/document/?format=json&type=draft&limit=<min(100, 上限)>` に `group__acronym=<wg>` か `name__startswith=<前方一致>`。実 API は `order_by=time` を 400 で断る（段 0）ので並びはサーバ任せで、`DATATRACKER_MAX_DOCS_PER_SOURCE` で切る文書は新しさによらない。`meta.next` は同じホストのときだけたどる（違えば `unexpected_response`）。
- **状態**：文書の `states` の各 URI を状態の表で `{種類: {slug, name}}` にする。表にない URI は記録せず `counts.notes` に `unknown_states:N` を残す（失敗にしない）。名前が空の状態は slug を表示名にする（R13）。
- **時刻**：`time` にタイムゾーンがなければ UTC とみなす（段 0 で確かめる）。イベントの `occurred_at` は文書の最終更新時刻（未来なら取得時刻）。
- **WG**：WG のソースから来た文書は `group_acronym` をその WG にする。前方一致のソースだけから来た文書は WG を知らないので NULL のまま、あとで WG のソースから来れば埋める（前方一致のソースが WG を消すことはない）。
- **置き換え先**（`replaced_by`）：文書の資源に含まれない前提なので段 1 では取らず NULL。置き換えは文書の状態 `repl` の変化（`ietf.state_change`）として載る。
- **種類の対応**：`draft-stream-ietf` の `c-adopt` → 採択の呼びかけ、`wg-lc` と `draft-iesg` の `lc` → Last Call、`draft-iesg` の `approved`・`ann`・`pub` と `draft` の `rfc` → 公開・承認、ほかは `ietf.state_change`。1 回の比較で複数の状態が同じ種類（`ietf.state_change` 以外）に当たるときは 1 つだけ作る（例：IESG の承認と RFC 化が同時に見えたときの公開・承認）。
- **束ね**（要判断 4 (a)）：同じ文書（版数を除いた名前）・同じ種類・発生時刻の差が 1 日以内のメールのイベントと Datatracker のイベントを 1 行にし、Datatracker の行に `mail_url`（通知メールのアーカイブ）を添える。ダイジェストの「一覧」（`list`）は `datatracker`。
- **失敗**：符号は既存の `http_<status>`・`timeout`・`unexpected_response`・`too_many_pages` と、RSS と共通の `response_too_large`（spec の `too_large` の代わり）・`connection_error`。取得をすべて終えてから同じトランザクションで `documents`・イベント・`job_runs` を書くので、途中のページで失敗したソースは何も書かない。
- **混雑**：429・503 を受けたソースは `failed`（`http_429` など）、その回の残りの Datatracker のソースは `skipped`（`rate_limited`）。`Retry-After`（秒か HTTP 日付、上限 7 日）があればそのソースの `cursor.retry_after` に持ち、その時刻まではすべての Datatracker のソースを取りに行かない。なければその回だけ止める。成功したら消す。
- **状態のページ**：既存の情報源の表は種類を問わないので、Datatracker のソースもそのまま出る。`status` に `documents (Datatracker): N` を足した。
- 段 0 と受け入れ基準 8 は 2026-12-31 に実施（「段 0 の手動確認の結果」）。ずれは `order_by` の 400 と `rfc_number` が null の 2 点で、前者は実装を直し、後者は実装の変更なし（記述だけ）。

## 実装メモ（段 2、2026-12-31）
段 1 の draft PR（#69）の上に積んだ。外部への実アクセスはしていない（テストは DB に直接書いた `documents` と Datatracker のイベントだけ）。新しい依存なし。

### 段 2 で決めたこと（推奨案を採用。利用者の承認で確定）
| 点 | 採用 | 理由 |
|---|---|---|
| 要判断 5 `process_state` | (a) 表示は現在値、生成のときの値も `state_json.process_state` に写す | spec の推奨どおり。表示は常に最新で、版ごとに「そのときの位置」も辿れる |
| 結びつける文書の数 | 最大 3 件、件名の draft 名を先に | 1 つの会話が複数の draft に触れても行が長くなりすぎない。件名に出る draft がその会話の主題である見込みが高いので先に置き、`process_state` に写すのもその 1 件 |
| 結びつきの手がかり | 件名とその会話のイベントの `ref` だけ。本文の draft 名は使わない | 本文の言及（「draft-x も参照」）は主題でないことが多く、引用でほかの draft が混ざる。件名とイベントなら誤りが少ない。足りなければ段 3 の文書単位の束ねで見直す |
| 見出しの状態 | R18 の順（終わった文書 → RFC Editor → IESG → ストリーム → 文書） | 手続きの先の段にいるほど利用者にとって情報が多い。IESG の「I-D Exists」は IESG の前にいるという意味しかないので飛ばす |
| 「いつから」 | Sounding が見た Datatracker のイベントの日だけ。docevent は取らない | 段 1 と同じく取得を増やさない（docevent はスコープ外）。初回からあった状態は空にし、推測で埋めない |
| 選別の重み | `process_changes` 1.0、`process_milestones` 2.0（上乗せ） | 節目 1 つでキーワード 1 つと同じ 3.0、ふつうの状態の変化や改版は発言 1 件と同じ 1.0。既存の重み（発言 1・参加者 2・キーワード 3・論点の変化 2）との釣り合い。**実データでの順位の確認は残り**（段階分けのとおり利用者か親） |
| 候補になる条件 | 変えない（期間内の人の発言が要る） | Datatracker の変化だけの会話は「手続きの更新」に載るので、会話の欄に発言のない行を出さない |
| `IETF_DATATRACKER=off` のとき | 表示しない、`process_state` も null | 止めたあと `documents` は更新されないので、古い位置を「いま」として見せない |
| IANA などの状態の変化（#69 で残った点） | イベントにしない（R22） | sidrops の 68 文書のうち 30 に IANA review の状態があり（段 0）、版ごとに動くので「手続きの更新」が埋まる。`documents.states` には残すので、必要になればあとで足せる |

### 細部
- `sounding/process.py` が結びつき・見出し・表示用の形・保存用の形・選別用の数をまとめて持つ（読み取りだけ）。ダイジェスト・Web・要約・選別はここを呼ぶ。
- ダイジェストの本文の `conversations[].process` は `[{doc, state, since, url}]`。`clean_body` が `url` を検査する。古いダイジェストの本文にはこの鍵がなく、表示側は空として扱う。
- webhook は行の先頭に最初の 1 件の状態だけ（`* [In WG Last Call] 件名`）。メールのテキストと HTML は全件。
- 段 3（プロンプトに手続き上の位置と Last Call の締め切りを渡す、文書単位の束ね、評価セットのケースの形式）は未着手。`STATE_PROMPT_VERSION` が変わり実モデルの記録が要るので、要判断 6 (a) のとおり段 2 の結果を見てから別の spec にする。→ 段 3 を 3a と 3b に分け、プロンプトに触れない 3a（文書単位の束ね）だけを先に実装した（下の「段 3a」）。

## 段 3a：文書単位の束ね（「動きがあった文書」、2026-12-31）
段 2 の draft PR（#74）の上に積んだ。外部への実アクセスはしていない（テストは DB に直接書いた `documents` とイベントだけ）。新しい依存なし。LLM の呼び出し・プロンプト・`STATE_PROMPT_VERSION`・評価セットは変えない。

### 段 3 の分け方（判断待ちを推奨案で仮採用。利用者の承認で確定）
| 点 | 採用 | 理由 |
|---|---|---|
| 段 3 の範囲 | **3a**（文書単位の束ね。表示の層だけ）と **3b**（プロンプトに手続き上の位置と Last Call の締め切り、評価セットのケースに `process_state`、docevent の取り込み）に分け、3a だけを先にやる | 3b は `STATE_PROMPT_VERSION` が変わり、利用者のキーでの実モデルの記録がないと CI が落ちる（評価セットの要判断 3 (a)）。docevent は段 0 で未確認の外部 API。3a はどちらも要らず、要判断 6 (a) の「プロンプトは段 2 の結果を見てから」にも反しない |
| 束ねる場所 | ダイジェストの「手続きの更新」を文書ごとにまとめる。新しい欄は作らない | 同じ draft の改版・状態の変化・通知メールが別々の行に散らばるのを 1 か所にする。欄を増やすとメールと webhook が長くなる |
| 本文の形 | `events` はそのまま（各行に `doc`＝版数を除いた draft 名、draft でなければ null を足す）、`documents` を新設（文書ごとの見出し：`name`・`doc`・`title`・`state`・`url`・`changes`・`milestone`・`latest`・`conversations`）。描画は `event_groups` で組む | API の利用者が読む `events` の形を壊さない。古いダイジェスト（`documents` なし）は従来どおり平らに出る |
| 束ねの単位 | 表示するイベント（`MAX_EVENTS` の 50 件まで）の `ref` が draft 名なら、その名前（版数なし）で束ねる。メールだけのイベントも束ねる。draft 名のないイベント（その他のお知らせなど）は最後に平らに出す | Datatracker の有無で束ね方が変わらないようにする。`documents` に行がなくても名前だけで束ねられる |
| 文書の並び | 節目（採択の呼びかけ・Last Call・公開と承認）のある文書が先、次に最新の変化が新しい順、次に名前。文書の中のイベントは時刻順 | 利用者が先に見るべきは手続きの節目。中は経過が分かる時刻順 |
| 見出しの値 | 状態は段 2 の見出しの状態（`process.headline`）、題名と URL は `documents` の現在値。`IETF_DATATRACKER=off` なら状態・題名・URL は出さない（名前だけで束ねる） | 段 2 の会話の行と同じ値・同じ扱い。止めたあとの古い値を「いま」として見せない |
| 会話との結びつき | その期間のダイジェストに載った会話のうち、段 2 の結びつき（件名・会話のイベントの `ref`）がその文書に当たるものを、文書の下に「会話：件名」とリンクで出す | 「draft が動いた」と「その draft の議論」を行き来できる。結びつきは段 2 の問い合わせをそのまま使い、列は足さない |
| webhook | 変えない（会話の行と「手続きの更新 N 件」の数だけ） | 文字数の上限が厳しい。束ねはダイジェストのページで見られる |

### 要件（段 3a）
- [x] R23: ダイジェストの本文に `documents`（上の形）と `counts.documents`、`events[].doc` を足す。`clean_body` が `documents[].url` と `documents[].conversations[].web_url`（あわせて `events[].mail_url`）を検査する。
- [x] R24: テキスト（メール・Atom・`show-digest`）、HTML のメール、Web UI のダイジェストのページの「手続きの更新」を文書ごとに束ねる：見出し `draft-x-04 [In WG Last Call] 題名`（文書のページへのリンク）、その下にイベントの行（文書のページと同じ URL は繰り返さない。通知メールのリンクは残す）、結びついた会話。束ねられないイベントは最後。
- [x] R25: `documents` を持たない古いダイジェストは従来どおり平らに出る。

### 3b に残すもの
- プロンプトに手続き上の位置と Last Call の締め切りを渡す（`STATE_PROMPT_VERSION` が変わる。利用者のキーで実モデルの記録が要る）。
- 評価セットのケースに `process_state` を足す。
- docevent（締め切りと、2 回の取得の間の中間の状態）の取り込み。段 0 で未確認なので、外部アクセスの確認（利用者か親）が先。

### 3b の材料（2026-12-31、未承認・どのジョブにもつながない）
段 3a の draft PR（#77）の上に、docevent の取得クライアントだけを置いた。実 API へのアクセス・DB への書き込み・プロンプト・`STATE_PROMPT_VERSION`・評価セットはどれも変えていない。形はこの spec の「未確認の前提」4 行目の仮定だけで、段 0 で違えば `sources/datatracker.py` の `fetch_history` と `_parse_history_event` だけを直す。
- `DatatrackerAdapter.fetch_history(name, since)`：`/api/v1/doc/docevent/?format=json&doc__name=<name>&limit=100&time__gt=<UTC>`、`meta.next` を同じホストだけ・`DATATRACKER_MAX_PAGES` まで。読むのは `id`・`time`・`type`・`rev`・`expires` だけ（`desc`・`by` は人の情報を含みうるので読まない、R15）。並びは手元で (time, id)。`since` 以前のものはサーバの絞り込みに頼らず落とす。失敗の符号は段 1 と同じ。`FETCH_CONTACT` 未設定なら `skipped`（`fetch_contact_not_set`）。
- `last_call_deadline(history, now)`：`expires` を持つ最新のイベントの締め切りが未来ならそれ、なければ None。
- 未確定（段 0 の確認か利用者の判断が要る）：docevent の資源の名前と絞り込み（`doc__name`・`time__gt`）が使えるか、時刻の書式、締め切りの項目名（`expires` は仮定）とそれを持つイベントの種類、`order_by` の可否、呼ぶ頻度と対象の文書（文書ごとに 1 リクエストなので数の上限）、取り込み先（`events` か別のテーブルか）、`since` のカーソルの持ち方、中間の状態をイベントにするときの `dedupe_key` とスナップショットの差分との重複。
