# 開発に参加する / Contributing

Issue と PR を歓迎します（日本語でも英語でも）。大きな変更は、先に Issue で相談してください。設計の確定済みの判断（[AGENTS.md](AGENTS.md) 4.2）を変える提案は、理由を添えて Issue でお願いします。

Issues and pull requests are welcome, in Japanese or English. Please open an issue before a large change. The docs are mostly Japanese; English in issues and PRs is fine.

- 質問・不具合：[GitHub Issues](https://github.com/pathvector-studio/sounding/issues)。`.env` の中身・キー・webhook の URL・アドレスは貼らない
- 脆弱性：Issue にせず [SECURITY.md](SECURITY.md) へ
- 参加する人は [行動規範（CODE_OF_CONDUCT.md）](CODE_OF_CONDUCT.md) に従ってください。問題の報告も非公開の窓口へ / Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md); report problems privately as described there

## 手元の準備

```bash
git clone https://github.com/pathvector-studio/sounding.git && cd sounding
git config core.hooksPath .githooks      # コミット前に個人情報・秘密の形をした値を検査する
```

秘密はチェックアウトの外（`~/.config/sounding/`）に置き、`.env` は symlink にします（[LOCAL_DEV.md](LOCAL_DEV.md)）。Python 3.12 と [uv](https://docs.astral.sh/uv/)、Docker が要ります。

## テスト

実 PostgreSQL に対して走らせます（スキップは失敗扱い）。

```bash
scripts/test.sh            # 使い捨ての postgres:16 を立てて backend のテストを走らせる。引数は pytest へ
```

## PR の約束事

- `main` から切ったブランチで。更新は rebase + force push ではなく `git merge origin/main`
- `CHANGELOG.md` の `[Unreleased]` に利用者向けの 1〜3 行を足す（CI・テストだけの PR は `skip-changelog` ラベル。[RELEASING.md](RELEASING.md#changelog)）
- `.env` のキーを足したら `.env.example` にダミー値で足し、既存の環境で要る手作業は CHANGELOG の Upgrade notes に書く
- 公開リポジトリに書かないもの：LAN の IP、`*.local` のホスト名、ホームのパス、個人のメールアドレス、tailnet 名。例には `192.168.1.10`、`digest.example.com`、`you@example.com`、`<host>.<tailnet>.ts.net` を使う（`scripts/check-private-info.py` が CI でも検査する）
- コミットのメールは GitHub の noreply アドレス
- 本番の依存に GPL / AGPL / SSPL / BUSL / Elastic / Commons Clause / 非商用のライセンスを入れない（CI の Audit が検査する）
- 出力は要約＋出典リンクだけ。取得した本文を再配布する機能は入れない（[docs/DESIGN.md](docs/DESIGN.md#7-著作権への配慮)）
- `site/` と `install.sh` を変える PR のマージは本番公開なので、メンテナーが判断します

ライセンス：PR の内容は [MIT](LICENSE) で公開されます。
