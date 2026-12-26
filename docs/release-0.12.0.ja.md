# xiryu 0.12.0

Python 3.11+ やリポジトリのチェックアウトなしで動作するネイティブ `xiryu guard postgres|mysql`（およびカスタム `sql_migration` パック）を追加し、`guard` のエラー時フェイルクローズ強化、公式サイトの反例ステップ再生デモ・評価セクション、宣言的 DSFL 日本語入門を追加しました。既存のコマンド、終了コード、スキーマは後方互換で、破壊的変更はありません。

## 主な追加機能・改善

### ネイティブ `xiryu guard postgres|mysql`（Python 不要、PR #391・#393）

- `xiryu-forge-rs` にゼロ依存の `sql_migration` 変換器・参照意味論エンジンを移植し、Path A（`.xry` 生成）と Path B（独立 `BSemantics`）を物理的に分離した上で、1 ステップ DRAT 変換検証（`xiryu-kernel`）をネイティブ実行します。
- `guard postgres` / `guard mysql` およびカスタム `sql_migration` パックが、Python 3.11+ やチェックアウトのない環境（配布バイナリ単体）でそのまま実行できます。
- 出力および JSON レポートに `tv_obligations` を示し、ネイティブの DRAT BMC+TV と Python `check --domain sql_migration`（BFS / ゲート）の違いを明示します。

```sh
xiryu guard postgres --include '**/*.sql' examples/db/sql_pr_safe
```

詳しくは [docs/guard.en.md](guard.en.md) と [docs/rust-port-status.md](rust-port-status.md) を参照してください。

### `xiryu guard` のエラー時フェイルクローズ強化（PR #393）

- エラー終了時にも対象・入力・探索済みファイルへの `--json-out` 上書きを拒否します（入力以外の古い `--json-out` の置き換えは維持）。
- `releases.toml` が非通常ファイルやシンボリックリンクの場合、および `--from-stdin --releases <symlink>` の場合は終了コード `2` でフェイルクローズします。
- `releases.toml` が存在しない場合は `NOTE` を出力し、`Scope` / `unmodeled` に未モデル化範囲を明示します。

### 公式サイト拡張・宣言的 DSFL 日本語入門（PR #390・#392）

- 公式サイト（`site/`）に、記録済み反例のステップ再生デモ（`#replay-deploy`、`#replay-charge`、境界でのフォーカス移動やアクセシビリティ対応を含む）と評価サマリー（`#eval`）を追加しました。
- 宣言的 DSFL の日本語入門 [docs/domain-dsl.ja.md](domain-dsl.ja.md) を追加し、`docs/dsfl-adoption.ja.md`、`docs/guard.en.md`、`docs/rust-port-status.md`、`README*.md`、`skills/xiryu/SKILL.md` を同期しました。

## 更新時の互換性

- 既存の CLI コマンド、終了コード、`xiryu-evidence/v1`・`xiryu-diff/v1`・`xiryu-contract-report/v1` のスキーマ、`action.yml`・`contract/action.yml` の契約は後方互換です。
- `xiryu --version` の出力は `xiryu 0.12.0` になります。
- `action.yml` および `contract/action.yml` は `version: v0.12.0` を指定して利用できます（SQL `guard` パックの Python 不要実行は `v0.12.0` 以降、`v0.11.0` 以前は Python 3.11+ が必要）。
- `xiryu check --domain sql_migration` や `xiryu domain check sql_migration` などの委譲コマンドは引き続き Python 3.11+ が必要です。
