# xiryu 0.14.0

統一・次世代 DSFL アーキテクチャ（Milestone #49: Issue `#421`〜`#427`、PR `#432`）をすべて完了し、生成 `.dsl` の由来・合成メタデータ規約、宣言的名前付き `sequence` ブロックと `[steps.*]` 型付きステップマクロ、Rust ネイティブ Tier 2 `VerifiedDomain` 共通基盤と `sql_migration`（`.sqlm`）の 8 コマンド全面統合（ゼロ Python）、およびゼロ外部依存の外部フロントエンド stdio プラグイン機構（`xiryu-frontend/v1`）を追加しました。既存のコマンド、終了コード、スキーマは後方互換で、破壊的変更はありません。

## 主な追加機能・改善

### 生成 `.dsl` 規約・`meta` ノイズ制御・Tier 1 証跡（`#421`）

- 宣言的 `.dsl` で `#: x.meta.role: user|synthetic`、`#: x.meta.group: <token>`、`#: x.frontend.origin: <token>` をサポートし、不正値や重複は `ANNOTATION ERROR`（exit `2`）でフェイルクローズします。
- `meta --domain` は既定で `synthetic` アクションを弱化・強化・到達性検査の対象から除外します（`--include-synthetic` で含められます）。
- `x.frontend.origin` が存在する場合は `evidence.external_frontend`（`translation_validated: false`、`external_frontend_lowering_unproved`）として Tier 1 信頼境界を明示します。

### 宣言的名前付き `sequence` と `[steps.*]` 型付きステップマクロ（`#422`・`#424`）

- **名前付き `sequence` ブロック（`#422`）**: 逐次ワークフローを宣言的 DSFL で簡潔に記述でき、Path A（`.xry` 生成）と Path B（`BSemantics` 独立参照）および 1 ステップ DRAT TV を通じて `check` / `meta` / `refine` / `diff` / `structure` / `capability` / `ambiguity` / `trace check` で一貫して扱えます。
- **`[steps.*]` 型付きステップマクロ（`#424`）**: 束縛変数の α-変換や引数検証・展開予算の上限を備えた型付きステップマクロを追加し、重複する遷移記述を安全に再利用できます。

### Rust ネイティブ Tier 2 `VerifiedDomain` 基盤と `sql_migration` 統合（`#423`・`#425`）

- **共通トレイト・レジストリ（`#423`）**: 生ドメインソースを Path A（`DeclarativeSpec`/`.xry`）と独立な Path B（`BSemantics`）へ直接下降し、1 ステップ DRAT TV を通す `VerifiedDomain` 基盤を追加しました。`check` / `meta` / `refine` / `diff` / `structure` / `capability` / `ambiguity` / `conformance` の 8 コマンドに対応し、`prove --domain <native>` は exit `2` で明示拒否します。
- **`sql_migration`（`.sqlm`）のネイティブ登録（`#425`）**: 組み込み `sql_migration` を `default_verified_domain_registry()` に登録し、上記 8 コマンドが Python なしで動作します（`domain check sql_migration` / `domain verify sql_migration` は引き続き `domains/sql_migration/` へ委譲）。

### 外部フロントエンド stdio プラグイン（`#426`）

- ゼロ外部依存の `xiryu-frontend/v1` プロトコル（`--frontend-plugin MANIFEST.toml`）を追加し、独自構文を `check` / `meta` / `refine` / `diff` / `structure` / `capability` / `ambiguity` へ接続できます（`prove --frontend-plugin` は子プロセスを起動せず exit `2` で拒否）。
- Tier 1（単一 `command`）は `external_frontend` を開示し、Tier 2（異なる `translator` / `reference` `argv`）は直接 1 ステップ DRAT TV を必須とし、不一致時は `DOMAIN MISMATCH`（exit `2`）でフェイルクローズします。
- 実行は非サンドボックスのため、起動ごとに stderr へ `[xiryu] WARNING: unsandboxed external stdio plugin execution (<role>): ...` を出力します。

### 統一設計提案・移行指針・総合評価（`#427`）

- `docs/proposals/unified-dsfl-architecture.ja.md` および `docs/frontend-plugin.en.md` を整備し、移行指針・信頼境界・既知の制限を文書化しました。

## 更新時の互換性

- 既存の CLI コマンド、終了コード、`xiryu-evidence/v1`・`xiryu-diff/v1`・`xiryu-contract-report/v1`・`xiryu-guard/v1` スキーマは後方互換です。
- `xiryu --version` の出力は `xiryu 0.14.0` になります。
- `action.yml` および `contract/action.yml` は `version: v0.14.0` を指定して利用できます。
