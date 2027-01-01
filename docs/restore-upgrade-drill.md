# 復元ドリルとアップグレードの確認（公開前の確認）

`scripts/backup.sh` / `scripts/restore.sh` と `install.sh` の更新経路を、使い捨てのインスタンスで**通しで**確かめる。新しい道具は作らず、README の「バックアップと復元」「更新」に書いた手順をそのまま機械に踏ませる。リリースの前と、migration・`backup.sh`・`restore.sh`・`install.sh`・`docker-compose.yml` を変えたあとに回す。

```bash
scripts/drill-restore-upgrade.sh restore                 # 今のブランチで: バックアップ → 破棄 → 入れ直し → 復元
scripts/drill-restore-upgrade.sh upgrade                 # 最新の vX.Y.Z タグ → 今のブランチ
scripts/drill-restore-upgrade.sh upgrade --from v0.1.0 --ref main
scripts/drill-restore-upgrade.sh rollback                # 最新の vX.Y.Z タグ → 今のブランチ → 元のタグに戻す
scripts/drill-restore-upgrade.sh failed-upgrade          # 最新の vX.Y.Z タグ → migration が失敗する版 → 元のタグ（復元なし）
scripts/drill-restore-upgrade.sh restore --keep          # 終わっても消さない（消し方を最後に表示する）
```

所要時間はイメージのビルド込みで数分（`upgrade` は 2 回、`rollback` は 3 回ビルドする）。Docker（Compose v2）、git、python3、curl、shasum が要る。成功すると最後に `PASS: ...` を出して 0 で終わる。止まったら 0 以外で終わり、そのインスタンスの `docker compose ps` とログの末尾を出す。

## 共通: 合成データを入れる（`seed`）

[新規インストールのスモーク](fresh-install-smoke.md)と同じやり方で、外に出ない合成データを作る。

1. 一時ディレクトリに `install.sh`（非対話、`LLM_PROVIDER=none`、`FETCH_CONTACT` 空、インスタンス名 `sounding-drill-<時刻>`、空いているポート）。
2. ビルドの前に名前を確かめる：Compose のプロジェクト名がインスタンス名で、作るアプリのイメージが `<インスタンス名>-app:local` だけであること。共有の `sounding-app:local` を作る版（v0.1.0）には `docker-compose.override.yml` でこのインスタンスのタグを当てる。**同じマシンで動いている Sounding のイメージを上書きしないため**。
3. 起動して `/healthz`。このときの `.env` は `DELIVERY_CHANNELS=web,atom`（webhook なし）。常駐の worker が止める前の分の境目でダイジェストを作っても、webhook の失敗が残って次の段で再送され、二重に届かないように。
4. 常駐の worker を止めてから `.env` を `DELIVERY_CHANNELS=web,atom,webhook` にして `WEBHOOK_URL` を受け手に向け、使い捨ての worker コンテナで `scripts/smoke-fresh-install-driver.py`：合成 RSS を取得 → ダイジェストを作る → webhook がちょうど 1 回届く。
5. プロファイルを「フィードなし・ダイジェストは年 1 回」に替える。以降、常駐の worker が起動しても数える表には何も書かないので、前後を行単位で比べられる。

比べるもの（**指紋**）：`sources` `items` `conversations` `conversation_states` `events` `digests` `deliveries` `llm_calls` の行数と全行の md5、最新のダイジェスト ID、`config/profile.yaml` と `.env` の sha256（値は出さない）。これに加えて、web（読み取り専用ロール）が合成の記事を含むダイジェストを返すこと、`deliver --digest <ID> --channel webhook` が `already_sent`（復元・更新のあとに二重送信しない）であることを確かめる。

## `restore`: バックアップ → 破棄 → 入れ直し → 復元

| 段 | 中身 | 確かめること |
|---|---|---|
| 1 | `seed`（`--ref`、既定は今のブランチ） | 上記 |
| 2 | `BACKUP_DIR=<一時>/backups scripts/backup.sh`、続けて `scripts/restore.sh --check` | スナップショットができ、使い捨ての DB に戻して行数が `MANIFEST` と一致 |
| 2b | `alembic_version` を一時的に存在しない版にしてもう 1 つスナップショットを取り（すぐ元に戻す）、それを `restore.sh --yes` に渡す | 「この版の知らない migration」で断られ、指紋が変わらず、worker と web が動いたまま（新しい版のスナップショットを戻してしまう事故の代わり） |
| 2c | 段 2 のスナップショットの `db.dump` を半分で切ったコピー（途中で止まったコピーの代わり）を 2 つ作り、`restore.sh --yes` に渡す：`MANIFEST` そのまま（`dump_sha256` あり）と、`dump_sha256` の行を消したもの（古い `backup.sh` のスナップショットの代わり） | 前者は「`MANIFEST` の checksum と合わない」、後者は「使い捨ての DB に戻せない」で断られる。指紋が変わらず、復元前のバックアップを取らず、使い捨ての DB（`sounding_restore_check`）が残らず、worker と web が動いたまま |
| — | `.env` を別の場所に控える（`backup.sh` は `.env` を含まない。利用者が安全な場所に控えている想定） | — |
| 3 | インスタンスを破棄：`docker compose down -v`、イメージ、ディレクトリ | そのインスタンスのコンテナとボリュームが残っていない |
| 4 | 空のディレクトリに `install.sh`（準備だけ）→ 控えた `.env` とスナップショットの `profile.yaml` を戻す → `install.sh`（起動） | 新しい DB は空（ダイジェスト 0 件） |
| 5 | `scripts/restore.sh --yes <スナップショット>` | 行数が `MANIFEST` と一致（スクリプト内）、全サービスが healthy |
| 6 | 指紋を比べる | 段 1 のあとと完全に同じ。alembic の版も同じ。web が配信でき、webhook は `already_sent` |

これは README「バックアップと復元」の「まっさらな環境に戻す」手順そのもの。

## `upgrade`: 旧版 → 新版

| 段 | 中身 | 確かめること |
|---|---|---|
| 1 | `seed`（`--from`、既定は最新の `vX.Y.Z` タグ） | 上記 |
| 2 | `scripts/backup.sh` と `restore.sh --check`（README「更新」は更新前のバックアップを求める） | 同上 |
| 3 | override を外し、`install.sh` を `--ref` でもう一度（README の更新手順。checkout を進め、作り直して起動） | `VERSION` が変わる。新しい版の compose でも名前がこのインスタンスのものだけ |
| 4 | 指紋を比べる | alembic の版が新しい版の head。行・`profile.yaml`・`.env` が同じ（`install.sh` は `.env` とプロファイルに触らない）。web が配信でき、webhook は `already_sent` |

## `rollback`: 旧版 → 新版 → 旧版に戻す

README「更新」の「前の版に戻す」をそのまま踏む。

| 段 | 中身 | 確かめること |
|---|---|---|
| 1〜3 | `upgrade` の段 1〜3（段 2 のスナップショットが「更新前のスナップショット」） | 同上 |
| 4 | 新しい版の `scripts/restore.sh --yes --no-start <更新前のスナップショット>` | 復元の検査が通り、worker と web が止まったまま（新しい版の worker が戻した DB を進めない） |
| 5 | `install.sh` を `--from` の版で（checkout を戻し、作り直して起動） | 全サービスが healthy |
| 6 | 指紋を比べる | `VERSION` と alembic の版が更新前と同じ。行・`profile.yaml`・`.env` が同じ。web が配信でき、webhook は `already_sent` |

## `failed-upgrade`: 旧版 → migration が失敗する新版 → 旧版（復元なし）

更新が migration の途中で落ちたとき、DB が更新前のまま残り、前の版がそのまま起動することを確かめる（`docs/operations.md` 5 章 6）。壊れた版は手で用意しない：このリポジトリを一時ディレクトリに clone し、`--ref` の上に使い捨てのコミット（ブランチ `drill-broken`）を 1 つ足す。中身は新しい migration 2 つで、1 つ目は表を作り、数える表の行を変え（`sources` を書き換え、`deliveries` を消す）、2 つ目が失敗する（`SELECT 1 / 0`）。版を飛ばして更新すると、このように複数の migration が 1 回で流れる。

| 段 | 中身 | 確かめること |
|---|---|---|
| 1〜2 | `upgrade` の段 1〜2 | 同上（スナップショットは取るが、以下では使わない） |
| 3 | override を外し、`install.sh` を `drill-broken` で | `install.sh` が「did not become healthy」で止まる。worker のログに migration のエラー（`DivisionByZero`）が出る |
| 4 | 指紋を比べる（復元はしない） | alembic の版が更新前のまま、1 つ目の migration の表が残っていない、行・`profile.yaml`・`.env` が同じ |
| 5 | `install.sh` を `--from` の版で（復元なし） | 全サービスが healthy |
| 6 | 指紋を比べる | `VERSION` と alembic の版が更新前と同じ。行・`profile.yaml`・`.env` が同じ。web が配信でき、webhook は `already_sent` |

migration がまとめて巻き戻ること自体は、`backend/tests/test_migration.py` が CI で毎回確かめる（`env.py` を migration ごとのトランザクションに変えると失敗する）。

## 外に出ないこと・ほかの Sounding とぶつからないこと
[新規インストールのスモーク](fresh-install-smoke.md)と同じ。Sounding 自身は外に接続しない（`LLM_PROVIDER=none`、IETF なし、フィードと受け手は使い捨てコンテナの 127.0.0.1）。`install.sh` の取得元はこのリポジトリ（`file://`）。イメージのビルドだけがベースイメージと Python のパッケージを取りに行く。インスタンス名・ポート・イメージ名は毎回別で、ほかのインスタンスには触らない。

## 限界（確かめないこと）
- **migration で列が変わる更新**：指紋は全行の `row_to_json` の md5 なので、列を足す・変える migration が入ると、データが保たれていても `upgrade` は「指紋が違う」で止まる。そのときは前後の出力（行数）と、migration が意図したとおりかを人が見て判断し、必要ならこの比べ方を版に合わせて直す。v0.1.0 → 現行 main は migration の差がない（`backend/alembic/versions` が同じ）ので、今回の `upgrade` は「migration が進む更新」を試していない。`VERSION` も両方 0.1.0（main は未リリース）なので、版の表示が変わることも試していない。
- 種のデータは RSS 1 件とダイジェスト 1 件・webhook の送信 1 件だけ。IETF の会話・「現在地」（`conversation_states`）・LLM 呼び出しの行は 0 件のまま比べている（表があり、空のまま保たれることだけ）。
- 種を入れるのは今のブランチの `smoke-fresh-install-driver.py`。旧版の CLI の出力が変わっていると `upgrade` の段 1 で止まる。
- 旧版へ戻す経路（`rollback`）は、上と同じ理由で「migration が戻る」ことはまだ試していない（v0.1.0 と現行 main の migration が同じ）。新しい migration を持つ版を出したら、その版から前の版への `rollback` を回す。新しい版のスナップショットを断ることは、`restore` の段 2b が版の名前をずらして代わりに確かめる。
- v0.1.0 の `restore.sh` には事前の検査と `--no-start` がない。v0.1.0 のまま `restore.sh --yes` を使うとデータを消してから戻すので、v0.1.0 の利用者には先に `restore.sh --check` を勧める（次の版に更新すれば `--yes` が自分で検査する）。
- `failed-upgrade` の失敗は「migration が例外で止まる」だけ。イメージのビルドが落ちる更新（その場合 `install.sh` は `up` の前に止まるので、checkout は進むが動いているコンテナは前の版のまま）、migration が成功するのにデータを壊す更新、`ALTER TYPE ... ADD VALUE` のようにトランザクションの中で流せない migration は試さない（後の 2 つは更新前のスナップショットから「前の版に戻す」）。
- `.env` をなくした場合の復元は試さない（`IDENTITY_SECRET` が変わると、以後のメールの送信者の識別子が前と繋がらない。README のとおり `.env` は自分で控える）。
- `BACKUP_DIR` を別のディスク・別のマシンに置く運用、cron での定期実行、別の OS・アーキテクチャへの移行は試さない。
- `curl ... | bash` の配布経路（Release のアセット、サイトの転送）は試さない。
- 壊れ方は「`db.dump` が途中で切れている」だけ。checksum のない古いスナップショットで、切れずに中身だけが化けている場合は `pg_restore` か行数の比較で止まることを期待しているが、確かめていない（checksum のあるスナップショットなら 1 バイトの違いでも止まる）。
- CI では回さない（ビルドと分の境目の待ちで数分かかるため）。CI（`installer`）は、`db.dump` が `MANIFEST` の checksum と合わないスナップショットを `restore.sh` が Docker に触る前に断ることだけを確かめる。手で回して結果を PR か `STATUS.md` に書く。
