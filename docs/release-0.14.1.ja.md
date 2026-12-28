# xiryu 0.14.1

`v0.14.0` のドッグフーディングで見つかった改善点（`#437`〜`#439`）および Codex レビューによる契約ゲート強化（PR `#443` / `#444` / `#446` / `#447`）を取り込んだパッチリリースです。既存の CLI コマンド、終了コード、JSON スキーマは後方互換で、破壊的変更はありません。

## 主な追加・修正

### 宣言的マクロの `enum_value` パラメータ型（`#437` / PR `#440`）

- `[steps.*]` / `[effects.*]` / `[exprs.*]` / `[properties.*]` マクロで `type = "enum_value"` をサポートし、`selftest/v014/reports_macros.{toml,dsl}` でドッグフーディングしました。

### `xiryu-contract.toml` のネイティブ Tier 2 / 外部プラグイン対応と堅牢化（`#438` / PR `#441` / `#443` / `#444` / `#446` / `#447`）

- `xiryu-contract.toml`（`xiryu-contract/v1`）で組み込みネイティブ Tier 2 `VerifiedDomain`（`domain = "sql_migration"`）および外部 `frontend_plugin = "<manifest.toml>"` をサポートしました（`domain` と `frontend_plugin` は排他、`judgment` は宣言的 `domain` のみ、`trace_check` は core `.xry` と宣言的 `domain` のみ対応し、非対応の組み合わせは exit `2` でフェイルクローズ）。
- 子コマンドの `[xiryu] WARNING:`（未サンドボックス stdio プラグイン警告）を `stderr` へ転送しつつ、`--json` の `stdout` を純粋 JSON に保ちます。
- `diff` / `capability` の要約で子の `unmodeled`（残存 `correlated-misreading` リスク等）を保持してマージします。
- 選択比較まで到達した behavioral `diff`（`--base-ref`）で、ベースラインの `domain` / `frontend_plugin` 選択変更、不在・未定義、読取/構文エラー（破損 TOML や git blob 欠損）、`--literal-pathspecs` による特殊ファイル名（`:manifest.toml` 等）を正確に識別して `unmodeled` に開示します。
- ルートの `xiryu-contract.toml` に `selftest_v014_sql_migration_safe` と `selftest_v014_vspec_plugin_tier2` を追加しました。

### DX 改善とテスト隔離（`#439` / PR `#442`）

- enum 変数の単独括弧囲み（例: `(report) == bad`）およびマクロ `type = "expr"` パラメータに enum 変数を渡した場合に、既存のメッセージプレフィックスを保ったまま `type = "enum"` を使うヒントを追加しました。
- `tests/test_missing_tools.py` が `install.sh --prebuilt` 由来の隣接 `cadical` に影響されないよう、`xiryu-kernel` と `xiryu` を一時ディレクトリへコピーして検証するよう隔離しました。

### ドッグフーディング・設計負債ウォークスルー例（PR `#436` / `#445` / `#448`）

- `selftest/v014/` に v0.14.0 全機能の自己検証スイートを追加しました。
- `examples/design_debt/` に代替未来の比較による設計負債レビュー例（日本語・英語 README および relational DSFL 例）を追加しました。

## 更新時の互換性

- 既存の CLI コマンド、終了コード、`xiryu-evidence/v1`・`xiryu-diff/v1`・`xiryu-contract-report/v1`・`xiryu-guard/v1` スキーマは後方互換です。
- `xiryu --version` の出力は `xiryu 0.14.1` になります。
- `action.yml` および `contract/action.yml` は `version: v0.14.1` を指定して利用できます。
