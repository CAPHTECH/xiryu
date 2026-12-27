# 2 層統一 DSFL アーキテクチャ設計提案

- **作成日**: 2026-12-27
- **基準 HEAD / 実装状態**: `feat/milestone-49-unified-dsfl` (`bd9b588`, `v0.13.0` + Milestone #49 `#421`〜`#426` 実装済み；Part 1 起草基準は `ffdd2d4`)
- **対象 Issue / マイルストーン**: Issue #427（Part 1: 設計提案 / Part 2: 実測・文書整合） / Milestone #49（#421〜#427）
- **関連文書**: [translator-assurance.md](translator-assurance.md), [DECL_MODEL_GAP.md](../../xiryu-proof/DECL_MODEL_GAP.md), [MODEL_GAP.md](../../xiryu-proof/MODEL_GAP.md), [TT_MODEL_GAP.md](../../xiryu-proof/TT_MODEL_GAP.md), [domain-dsl.en.md](../domain-dsl.en.md), [declarative-dsfl.en.md](../declarative-dsfl.en.md), [frontend-plugin.en.md](../frontend-plugin.en.md), [README.md](../../README.md)
- **性質**: 設計提案および実測結果の記録（本ファイルと軽微な文書整合修正のみ。TCB・実装コード変更なし）

### 表記ルール（事実・推論・未確認の分離）
本提案では、[translator-assurance.md](translator-assurance.md) の表記規約に準拠し、確度を明確に区別する。

- **無印（事実）**: リポジトリ（`bd9b588`）のファイル読解またはコマンド実行で直接確認した内容。
- **`[R]`（推論）**: 確認済みコード・契約・実測値からの論理的推論。近傍および §10 の一覧表に「根拠」と「外れる条件」を明記する。
- **`[U]`（未確認）**: 本提案更新時点で実装・大規模測定を行っていない見積もりや未検証事項。近傍および §10 の一覧表に「根拠」と「外れる条件」を明記する。

---

## 1. 背景・問題構造

### 1.1 従来の DSFL 二重構造と Python DSFL が `meta`/`refine`/`prove` 未対応である理由

`v0.13.0`（`ffdd2d4`）時点の `xiryu` は、次の 2 種類の DSFL を併存させていた（[domain-dsl.en.md](../domain-dsl.en.md), [declarative-dsfl.en.md](../declarative-dsfl.en.md), [README.md](../../README.md) `cli-coverage` 表）。

1. **宣言的 DSFL（`.toml` + `.dsl` — 標準推奨）**: Rust ワークスペースの共有フロントエンド `xiryu-decl-ir` が TOML スキーマ・`include`・マクロ・`.dsl` を `DeclarativeSpec` へ解析し、相互に依存しない 2 つのクレート `xiryu-decl-xry`（Path A: `.xry` 生成）と `xiryu-decl-semantics`（Path B: 記号意味論構築）が独立に処理し、`xiryu-forge-rs/src/decl.rs` が `xiryu-kernel` 認証付きの 1-step DRAT TV と有界明示探索を行う。
2. **カスタム Python DSFL（`domains/<name>/`）**: `approval_flow`（`.aflow`）と `sql_migration`（`.sqlm`）が同梱され、7 ファイル構成の Python パッケージを `xiryu-forge/delegate.py` 経由で実行する。

この構造のため、ネイティブ `xiryu` バイナリ上で Python DSFL（`approval_flow` 等；`sql_migration` は Issue #425 で 8 コマンドのネイティブ Tier 2 `VerifiedDomain` へ移行済み）は次の主要コマンドに**非対応**（exit 2 で拒否）であった。

| コマンド | 宣言的 `.toml` DSFL | `sql_migration`（`.sqlm`, #425 以降） | その他 Python DSFL（例：`approval_flow`） | 確認根拠 |
| :--- | :---: | :---: | :---: | :--- |
| `check --domain` | native | **native（Tier 2）** | delegated（Python 経由） | [README.md](../../README.md) `cli-coverage` 表, `cli/mod.rs:392-393` |
| `meta --domain` | native | **native（Tier 2）** | **非対応（exit 2）** | `cli/mod.rs:1749-1753`, `docs/domain-dsl.ja.md` §6 |
| `structure --domain` | native | **native（Tier 2）** | **非対応（exit 2）** | `cli/structure_audit.rs:246`, `docs/domain-dsl.ja.md` §6 |
| `ambiguity --domain` | native | **native（Tier 2）** | **非対応（exit 2）** | `cli/ambiguity.rs:229`, `docs/domain-dsl.ja.md` §6 |
| `refine` / `diff` / `capability` / `conformance` | native | **native（Tier 2）** | **非対応** `[R]` | [README.md](../../README.md) `cli-coverage` 表 |
| `prove --domain` | native | **非対応（exit 2）** | **非対応（exit 2）** | `tt_bridge.rs:3140`, 実測 §9.4 |
| `domain check` / `domain verify` | native | delegated（Python ゲート維持） | delegated | [README.md](../../README.md) `cli-coverage` 表 |
| `contract check`（manifest 内 `domain`） | native | 非対応（exit 2） | 非対応（exit 2） | `cli/contract/manifest.rs:355-357` |

> `meta` / `prove` / `structure` / `ambiguity` / `contract` が Python DSFL を拒否する構造的理由は明確である。Python DSFL の `translator.py` は `.xry` テキストを出力するブラックボックスであり、ネイティブ Rust エンジンが要求する構造化 AST（`xiryu-decl-ir::DeclarativeSpec` — 変数種別・スコープ・マクロ・シンボリック read/write 等）を公開しない。結果として、`decl_meta.rs`（3,122 行）・`tt_bridge.rs`（4,361 行）・`structure_audit.rs`・`ambiguity.rs`・`refine_cmd.rs` の各解析器はすべて `xiryu-decl-ir` 上に実装されており、Python DSFL は恩恵を受けられない（`[R]`: 各 CLI モジュールの拒否実装と `README.md` `cli-coverage` 表に基づく。外れる条件: Python 側にこれら全解析器を別実装する場合だが、保守二重化を招く）。

### 1.2 単なる `.dsl` 2 段ロワリングで起きる 6 つの落とし穴

「Python DSFL や外部フロントエンドが、単にテキストの `.dsl` を吐き出して既存の `xiryu-decl-ir` へ流すだけ」という素朴な 2 段ロワリングを採用すると、次の 6 つの問題が生じる（`[R]`: 既存 `decl_meta.rs`・`annotations.rs`・`evidence.rs`・`DECL_MODEL_GAP.md`・`domain-dsl.en.md` の挙動からの推論。外れる条件は §10 に示す）。

1. **`meta` ノイズの爆発**: 自動展開された補助変数・補助アクション・防御ガードがユーザ宣言と同列に `decl_meta.rs` の変異監査へかかる。その結果、実際には削除できない構造上の補助コードに対する冗長性・ガード弱化の偽指摘が増え、本当の欠陥が埋もれる（`[R]`；§9.2 の実測で `synthetic` 除外により `survived=1 (exit 1)` が `survived=0 (exit 0)` へ収束することを確認済み）。
2. **原典位置・診断情報の喪失**: 構文エラー・反例・監査レポートが生成後の `.dsl` 行番号や合成アクション名で報告されると、利用者が編集した原典（SQL / 業務仕様 / 設定ファイル）へ逆引きできない（`[R]`）。
3. **翻訳保証の誤認（偽の 2 経路保証）**: 外部フロントエンドから `.dsl` への変換が 1 経路しかないのに、後段の `xiryu-decl-xry` ↔ `xiryu-decl-semantics` の 1-step DRAT TV が合格しただけで `Assurance: declarative+tv+explore` とだけ表示されると、前段の誤変換が見逃されたまま「全体が 2 経路検証済み」と過信される（`[R]`）。
4. **PC の整数インデックス化による名義安定性・差分性の崩壊**: 逐次手順を `int pc 0..M` のような数値インデックスに潰して展開すると、途中に 1 ステップを挿入・削除しただけで後続ステップの番号と遷移対応が一斉にずれ、`diff` / `refine` / `trace` / レビュー差分が壊れる（`[R]`）。
5. **非サンドボックス実行と環境依存の残存**: 外部フロントエンドや AI 生成 Python をローカル非サンドボックスで実行し続ける限り（[domain-dsl.en.md](../domain-dsl.en.md) §2・§3、[frontend-plugin.en.md](../frontend-plugin.en.md)）、意図的・偶発的な I/O・副作用・非決定性を構造的に隔離できない（`[R]`）。
6. **二重保守の温存（または TCB 肥大化への圧力）**: ネイティブ宣言的 DSFL と別経路の言語実装を並立させ続けると新機能のたびに二重移植が必要になる。逆に自由形式フロントエンドの正当性証明を `xiryu-tt` へ持ち込もうとすると、最小 TCB 方針が崩壊する（`[R]`、`xiryu-tt.rs` の項構文に基づく）。

---

## 2. 2 層統一アーキテクチャ

### 2.1 設計原則：上位ハブ `DeclarativeSpec` と 2 つの信頼階層

前節の 6 つの落とし穴に対処するため、**`xiryu-decl-ir::DeclarativeSpec` を上位ハブ（narrow waist）** とし、入力側の信頼階層を明示的に **Tier 1（Trusted Frontend）** と **Tier 2（Verified 2-Path）** の 2 層へ分離した。

```mermaid
flowchart TD
    subgraph Tier1["Tier 1: Trusted Frontend（単一経路・未検証変換）"]
        EXT_IN["ドメイン固有入力（外部構文）"]
        WASM["xiryu-frontend/v1 (mode=tier1)\nJSON-over-stdio（非サンドボックス）\n※外部 Wasm ホストで隔離推奨"]
        EXT_DSL["生成 .dsl + 注釈\n#: x.frontend.origin: name\n#: x.meta.role: synthetic\n#: x.meta.group: id\n#: src: file:line"]
        EXT_IN --> WASM --> EXT_DSL
    end

    subgraph Hub["上位ハブ: xiryu-decl-ir"]
        TOML["宣言的 .toml + .dsl\n（sequence ブロック / [steps.*] / #: 注釈）"]
        IR["DeclarativeSpec IR\n（SequenceDef / Annotation 保持）"]
        EXT_DSL --> IR
        TOML --> IR
    end

    subgraph Tier2A["Tier 2a (Declarative 2-Path): Post-IR 検証"]
        PA["Path A: xiryu-decl-xry\n(.xry 生成)"]
        PB["Path B: xiryu-decl-semantics\n(BSemantics 構築)"]
        TV1["1-step DRAT TV (tv.rs)"]
        IR --> PA
        IR --> PB
        PA --> TV1
        PB --> TV1
    end

    subgraph Tier2B["Tier 2b (Direct VerifiedDomain 2-Path): #423/#425/#426"]
        SRC["ドメイン固有入力（.sqlm / plugin tier2）"]
        SA["Path A: sql_migration::translator\nまたは tier2_translator"]
        SB["Path B: sql_migration::reference\nまたは tier2_reference"]
        TV2["1-step DRAT TV (tv.rs)"]
        SRC --> SA
        SRC --> SB
        SA --> TV2
        SB --> TV2
    end

    TOOLS["統一解析・検証面\ncheck / meta / refine / diff / structure\ncapability / ambiguity / conformance"]
    IR --> TOOLS
    TV2 --> TOOLS

    KERNEL["xiryu-kernel (TCB, 無変更)\nDRAT 証明書検証 / UNSAT 保証"]
    TV1 --> KERNEL
    TV2 --> KERNEL
    PA --> KERNEL
    SA --> KERNEL
```

### 2.2 4 つの実装済み構成要素（Milestone #49）

1. **上位ハブ `DeclarativeSpec`（`xiryu-forge-rs/crates/xiryu-decl-ir`）**
   - ゼロ外部依存の独立クレートとして分離され、`xiryu-decl-xry`（Path A）と `xiryu-decl-semantics`（Path B）は `xiryu-decl-ir` にのみ依存し、相互には一切依存しない。
2. **`#:` 注釈拡張規約（Issue #421 実装済み）**
   - 既存の `xiryu-forge-rs/src/annotations.rs` の `x.<ns>.<key>:` 拡張枠に、`#: x.meta.role: user|synthetic`、`#: x.meta.group: <id>`、`#: x.frontend.origin: <name>`、`#: src: <file>:<line>` を統合。
   - `decl_meta.rs` は既定で `synthetic` ターゲットを除外し（`--include-synthetic` で再包含）、`x.meta.group` でグルーピングし、`#: src:` を出力へ表示する。`evidence.rs` は `x.frontend.origin` を Tier 1 として明示開示する。
3. **名前付き `sequence` ブロックと `[steps.*]` 多段マクロ（Issue #422 / #424 実装済み）**
   - `sequence <name> { step <label>: ... }`（`[features] sequences = true`）は整数 PC ではなくステップ名 `enum`（`<name>.pc = at_<label1> | ... | done`）で表現され、Path A / Path B が独立にロワリングして 1-step DRAT TV で一致を確認する。
   - `[steps.<macro>]` は `apply <call_label>: <macro>(<args>)` で展開され、`group_id = "step_macro:<seq>:<top_call_label>"` と `role = "user" | "synthetic"` を付与する。`domain check` が `Drop` / `Mutate` 観測可能性ゲートを強制する（`db_migration`・`cluster` 組み込みテンプレートで確認済み）。
4. **Tier 2 `VerifiedDomain` と `xiryu-frontend/v1`（Issue #423 / #425 / #426 実装済み）**
   - `VerifiedDomain` レジストリ（#423）により、入力構文の段階から 2 経路を分離できるネイティブドメイン（#425 の `sql_migration` `.sqlm`）および外部 2 実行ファイルプラグイン（#426 の `--frontend-plugin tier2.toml`）を、`check`・`meta`・`refine`・`diff`・`structure`・`capability`・`ambiguity`・`conformance` の 8 コマンドへ統合（`prove` は拒否 exit 2）。
   - `xiryu-frontend/v1`（#426）はゼロ外部依存の JSON-over-stdio プロトコルで、`mode = "tier1"` と `mode = "tier2"` を厳密に分離し、毎サブプロセス起動前に非サンドボックス警告を stderr へ出力する。

---

## 3. 4 フェーズのロードマップと Issue 対応（#421〜#427）

`feat/milestone-49-unified-dsfl`（`bd9b588`）上で `#421`〜`#426` がすべて実装・統合済みである（`main` 未マージ）。

| フェーズ | Issue | 主な役割 | 主コミット SHA（`feat/milestone-49-unified-dsfl`） | 主な依存・受け入れ確認 |
| :--- | :--- | :--- | :--- | :--- |
| **Phase 1: 基盤境界整備** | **#421** | 生成 `.dsl` 起源・合成注釈（`x.meta.role`, `x.meta.group`, `x.frontend.origin`, `#: src:`）、`decl_meta.rs` ノイズ制御、`evidence.rs` Tier 1 開示 | `6ae0c74` (A) / `a48c78c` (B) / `82eb2a4` (C) | `meta_origin_conformance` 18/18, `meta_origin_wiring` 7/7 |
| **Phase 1: 基盤境界整備** | **#422** | 名前付き `sequence` ブロック（`enum` PC, Path A/B 独立 1-step DRAT TV, `DECL_MODEL_GAP.md` 行 G6） | `8c9d635` (A) / `48eb19e` / `02009c4` (B) / `4c9dac4` (C) | `sequence_tv` 7/7, `sequence_e2e` 4/4 |
| **Phase 2: 統一抽象とマクロ** | **#423** | Tier 2 `VerifiedDomain` レジストリ・直接 1-step DRAT TV・`native_verified_domain` 証跡契約 | `7c7c1bc` (A) / `59b4fb4` / `a5ac259` (B) / `ccfab69` (C) | `verified_domain_conformance` 10/10, `verified_domain_wiring` 5/5 |
| **Phase 2: 統一抽象とマクロ** | **#424** | `[steps.*]` 多段ステップ展開マクロ・観測可能性ゲート・`db_migration`/`cluster` テンプレート対応 | `38173aa` (A) / `e64f5ab` (B) / `35eb9b4` (C) | `step_macro_conformance` 10/10, `step_macro_wiring` 6/6, `domain check db_migration`/`cluster` exit 0 |
| **Phase 3: 移行統合** | **#425** | 組み込み Tier 2 ネイティブ `VerifiedDomain` `sql_migration`（`.sqlm`）の 8 コマンド統合（`prove` は exit 2） | `fdfcb41` (A) / `afeb5e9` / `b2f1f57` (B) / `d123b91` (C) | `sql_migration_domain_conformance` 8/8, `sql_migration_domain_wiring` 4/4 |
| **Phase 3: 外部プラグイン隔離境界** | **#426** | `xiryu-frontend/v1` JSON-over-stdio 外部プラグインプロトコル（Tier 1 / Tier 2 分離、非サンドボックス警告、サンプル `examples/plugins/`） | `850e8da` (A) / `e260526` (B) / `bd9b588` (C) | `frontend_plugin_conformance` 12/12, `frontend_plugin_wiring` 6/6 |
| **Phase 4: 設計文書・実測統合** | **#427** | Part 1: 提案ドラフト、Part 2: 実測記録と文書整合監査 | `9525acf` (Part 1) / 本コミット (Part 2) | §9 実測記録、`test_skill_contract.py`・`test_cli_coverage.py` 通過 |

> 統合後のテスト結果（ボード #110 報告）: `cargo test --workspace` **517 passed, 0 failed, 0 ignored**、`python3 tests/run_tests.py --smoke` **935/935 (`skipped=0`)**。

---

## 4. Tier 1 vs Tier 2 の `Assurance` / `Scope` / `unmodeled` 境界表

以下は `bd9b588` の `xiryu check --json --evidence` 実出力（§9.1）および `xiryu-forge-rs/src/decl.rs:2810-2822`・`evidence.rs:101-108, 380-394, 430-444, 787-800` から直接確認した実際の出力契約である。

| 階層 | 経路の特徴 | 対象例 | 実測 `surface` / `Assurance` 表示 | `Scope` 種別 | 何が検査・証明されるか | 実測 `unmodeled` / 信頼仮定 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Tier 1: Trusted Frontend**（`x.frontend.origin` あり / `plugin mode="tier1"`） | 外部フロントエンド（単一経路）が `.dsl` + `#: x.frontend.origin: <name>` を生成し `xiryu-decl-ir` へ渡す | `examples/declarative/generated_meta_origin.dsl`、`--frontend-plugin examples/plugins/tier1.toml` | `surface: "declarative_dsfl"`<br>`declarative+tv+explore (...); external frontend origin: <origin> (lowering to .dsl is NOT independently translation-validated; trusted boundary)` | `unbounded_proof` / `bounded_check` / `single_trace` / `no_verdict` | **`.dsl` 以降のみ**: Post-IR の Path A ↔ Path B 1-step DRAT TV、`xiryu-kernel` 認証済みソルバ検証、予算内の明示探索一致 | `a mistake in the shared declarative frontend (both sides come from one parse); front-end lowering from <origin> to .dsl is NOT independently translation-validated (trusted boundary)`（`evidence.external_frontend`、`plugin` 経由では `evidence.frontend_plugin.sandboxed: false`） |
| **Tier 2a: Verified 2-Path（Declarative）** | 利用者またはテンプレートが `.toml` + `.dsl` を直接供給。`xiryu-decl-ir` を共有しつつ Path A / Path B が独立展開 | 組み込み 7 テンプレート、`sequence_flow.toml` + `sequence_safe.dsl`、`[steps.*]` マクロ | `surface: "declarative_dsfl"`<br>`declarative+tv+explore` または `declarative+tv` | 同上 | Post-IR の Path A（`xiryu-decl-xry`）↔ Path B（`xiryu-decl-semantics`）の 1-step DRAT TV（`xiryu-kernel` 認証）、ソルバ検証、予算内の明示探索一致 | `a mistake in the shared declarative frontend (both sides come from one parse)`（`shared_declarative_frontend_unproved`）。多ステップ展開（`cnf.rs`）は最小 Bool 断片除き Lean モデル外 |
| **Tier 2b: Verified 2-Path（Native / Plugin `mode="tier2"`）** | 入力構文の段階から物理分離された 2 経路（別モジュールまたは別実行ファイル）が Path A / Path B を構築 | `sql_migration`（`.sqlm`, #425）、`--frontend-plugin examples/plugins/tier2.toml`（#426） | `surface: "native_verified_domain"`<br>`native_domain+tv+explore` または `native_domain+tv` | `bounded_check` / `single_trace` 等 | **入力テキストからの** 2 独立経路（Path A ↔ Path B）の直接 1-step DRAT TV（`xiryu-kernel` 認証、単一経路フォールバックなし）および検証・探索一致 | `residual correlated-misreading risk between native domain Path A and Path B for <domain> (DRAT TV checks Path A == Path B on the parsed semantics, not against external runtime/specification intent)`（`native_domain_correlated_misreading_risk`） |

> Tier 1 と Tier 2 の混在は `TIER CONFLICT`（exit 2）で fail-closed 拒否される（`skills/xiryu/references/interpreting-results.md:56`）。

---

## 5. `prove`（`xiryu-tt`）を拡張しない判断根拠と最小 TCB の維持

### 5.1 現行リポジトリで確認した上限と規模

| 対象 | 実測値 / 定数値（`bd9b588`） | 確認箇所 |
| :--- | :--- | :--- |
| `xiryu-kernel/src/main.rs`（DRAT 検査器） | **609 行**、外部依存ゼロ | `wc -l`, `xiryu-kernel/Cargo.toml` |
| `xiryu-kernel/src/bin/xiryu-tt.rs`（依存型検査器） | **2,164 行**、外部依存ゼロ | `wc -l`, `xiryu-kernel/Cargo.toml` |
| `xiryu-tt` の項構文 | `Type`, `Var`, `Pi`, `Lam`, `App`, `Nat`, `Zero`, `Succ`, `NatRec`, `Eq`, `Refl`, `EqRec` のみ（一般帰納型・`List`・`String`・AST 型なし） | `xiryu-kernel/src/bin/xiryu-tt.rs:21-35` |
| `xiryu-tt` の数値リテラル上限 | `MAX_NAT_LITERAL = 1024` | `xiryu-kernel/src/bin/xiryu-tt.rs:49` |
| `prove`（`tt_bridge.rs`）Bool / 有界 `Nat` / 総ケース上限 | `MAX_BOOL_PARAMS = 6`, `MAX_NAT_BOUND = 16`, `MAX_TOTAL_CASES = 256` | `xiryu-forge-rs/src/tt_bridge.rs:23, 24, 27` |
| `prove`（`tt_bridge.rs`）その他上限 | `MAX_NAT_LITERAL = 64`, `MAX_PEANO_VALUE = 1024`, `MAX_FORMULA_DEPTH = 64`, `MAX_AST_NODES = 4096` | `xiryu-forge-rs/src/tt_bridge.rs:25, 26, 28, 29` |

### 5.2 拡張しない理由と実測確認

1. **表現力と TCB 最小性の衝突**: 翻訳器全体を `xiryu-tt` で証明するには一般帰納型・全域再帰検査・多相データ型等の追加が必要になり、2,164 行の TCB バイナリが数倍規模へ膨らむ（`[R]`: `xiryu-tt.rs:21-35` に基づく。外れる条件: `Nat` 符号化のみで完結する極小の固定ビット変換だけを対象とする場合）。
2. **Lean / Kani 検証資産の維持コスト**: `xiryu-tt` を変更すると `XiryuTTSoundness.lean`・[TT_MODEL_GAP.md](../../xiryu-proof/TT_MODEL_GAP.md)・`tt_difftest.py`・Kani ハーネスすべての再検証が必要になる。
3. **実測確認（§9.4）**: `xiryu prove --domain sql_migration --equiv true true` および `xiryu prove --frontend-plugin examples/plugins/tier2.toml --equiv true true` はいずれもプラグインを起動せず exit `2` で拒否されることを確認済み。
4. **結論**: `prove`（`xiryu-tt`）は **`Bool ≤ 6`、有界 `Nat ≤ 16`、総ケース `≤ 256`** の現行境界を維持し、DSFL 統一の翻訳保証は `xiryu-kernel` 無変更の 1-step DRAT TV に委ねる。

---

## 6. `xiryu-proof/DECL_MODEL_GAP.md` の Lean 境界との関係

[DECL_MODEL_GAP.md](../../xiryu-proof/DECL_MODEL_GAP.md) の Lean 4.36.0 証明境界（標準公理 `{propext, Classical.choice, Quot.sound}` のみ、`sorry` なし）と、Milestone #49 実装後の関係は次の通りである。

| 層 | Lean で証明済み（事実） | 実行時チェック / 有限テスト | #421〜#426 との関係（未証明・仮定） |
| :--- | :--- | :--- | :--- |
| **Stage 0: 入力・意図** | なし | なし | 原典入力や業務要件とモデルの忠実性（Gap A）は**仮定**。 |
| **Stage 1: 共有フロントエンド（`xiryu-decl-ir`）** | **未証明（証明対象外）** | ユニット/統合テスト、実行時エラー検査 | #421 の `#:` 注釈拡張、#422 の `sequence` 構文解析、#424 の `[steps.*]` 展開、および #426 Tier 1 外部フロントエンドはすべて `FragSpec` より前段であり**未証明（仮定）**。 |
| **Stage 2a: `.xry` テキスト往復** | `neg_raw`（`foldNot`）と Bool `make_unchanged_bool_ast`（`makeUnchanged`）のみ | 35 仕様の Lean↔Rust 完全 CNF 一致（有限テスト） | `emit_xry` の文字列印字と `parse_xry_spec` の字句/構文解析は未証明。 |
| **Stage 2b: CNF コンパイル（`cnf.rs`）** | 最小 Bool 安全断片 `FragSpec` の `compileDeclStep1_sem_iff`、`XiryuDeclBMC.lean`（疎割当モデルの有界 Bool 合成）、`XiryuDeclFinite.lean`（1-hot 有限値表現） | 35 仕様完全一致、3,008 状態対、故障注入校正 | 複数 `forbid` 合成、`induction`、`ltl` / `ltl_complete`、`fair` / `stutter`、算術・型付き遷移合成、コンテナ、`havoc`、シンボリック read/write、Rust 実装との形式的精緻化は**未証明**。 |
| **Stage 3: Path B & 1-step TV** | 最小 Bool 断片のフレーム等価性（`pathB_actionRel_iff`） | 実行ごとの `xiryu-kernel` 認証付き 1-step DRAT TV | **`DECL_MODEL_GAP.md` 行 G6（確認済み）**: #422 の名前付き `sequence` ブロック（`SequenceDef`、`enum` PC `seq_<len>_<name>_pc`、ステップアクション `sq_<len>_<name>__<label>`）は**最小 Bool `FragSpec` の外**。実行時の 1-step DRAT TV と `tests/sequence_tv.rs` の故障注入テストで担保する。 |
| **Stage 4–5: ソルバ & TCB** | `XiryuSoundness.lean`（`verifyImpl_sound`, `watchedRup_sound` 等） | CaDiCaL は非信頼。UNSAT は `xiryu-kernel` が DRAT 検証 | [MODEL_GAP.md](../../xiryu-proof/MODEL_GAP.md) の残余ギャップ。 |

**過大主張の禁止**: `#:` 注釈、`sequence`、`[steps.*]`、`VerifiedDomain`、`xiryu-frontend/v1` のいずれも Lean 証明対象外である。

---

## 7. ゼロ外部クレート依存ポリシーと `xiryu-frontend/v1` JSON-over-stdio 設計

### 7.1 ゼロ外部依存の維持（事実）

`xiryu-forge-rs/Cargo.toml`、3 つのワークスペースクレート（`xiryu-decl-ir`, `xiryu-decl-xry`, `xiryu-decl-semantics`）、および `xiryu-kernel/Cargo.toml` はすべて外部クレート依存 **ゼロ** である（`serde` や Wasm ランタイムは不使用；自前 `xiryu-forge-rs/src/json.rs` を使用）。

### 7.2 実装された `xiryu-frontend/v1` 契約と外付け隔離

| 選択肢 | ゼロ外部依存 | ビルド / 供給網影響 | サンドボックス隔離 | 言語自由度 |
| :--- | :---: | :--- | :--- | :--- |
| **内蔵 Wasm ランタイム**（例：`wasmtime` / `wasmer`） | **崩壊** | 依存ツリー拡大・オフラインビルド悪化 `[R]` | 強（同一プロセス内で完結） | Wasm コンパイル可能言語 |
| **`xiryu-frontend/v1` JSON-over-stdio + 外付け Wasm ホスト（採用・実装済み）** | **維持** | 依存追加ゼロ | **外付けホスト依存**（`xiryu` 自体は OS サンドボックスも Wasm ランタイムも持たず、起動ごとに警告を出力） | 任意 |

- 実装詳細（[frontend-plugin.en.md](../frontend-plugin.en.md)）:
  - 厳格 UTF-8 JSON（重複キー、孤立サロゲート、非有限数値、深さ `max_json_depth` / ノード数 `max_json_nodes` 超過を exit 2 で拒否）。
  - プロセスグループ / Job Object 単位の `timeout_ms`・`max_stdout_bytes`・`max_stderr_bytes` 制限と kill/reap。
  - Tier 2 は `translator` と `reference` が異なる `argv` であることを必須とし、直接 1-step DRAT TV を実行（不一致 exit 2、カーネル拒否 exit 4）。
- **未検証事項（`[U]`）**: 実際の外付け Wasm ホスト（`wasmtime` CLI 等）をラッパとして噛ませた場合の起動コスト・メモリ上限挙動は本環境で未計測（§9.4 参照）。

---

## 8. 既存 Python DSFL からの移行指針（即時削除はしない）

| 既存要素 | 現行ステータス（`bd9b588`） | 移行先・方針 | 残課題・未確認事項 |
| :--- | :--- | :--- | :--- |
| **`domains/approval_flow/`**（`.aflow`, `domain.json`: `bool_vars 16, int_vars 3, int_max 10, enum_vars 5, enum_values 16, horizon 12, transitions 15`） | Python DSFL のまま維持（未削除） | 宣言的 **`workflow`** テンプレート（`.toml` + #422 `sequence` + #421 `#:` 注釈）への段階的移行を推奨 `[R]` | `require_before` 解釈・複数カウンタ・既存 `.aflow` コーパスとの完全パリティ検証は未実施 `[U]`。 |
| **`domains/sql_migration/`**（`.sqlm`, `domain.json`: `bool_vars 31, int_vars 1, int_max 10, enum_vars 1, enum_values 5, horizon 10, transitions 12`） | **8 コマンドが Rust Tier 2 へ移行済み（#425）**。`domain check` / `domain verify` は Python ゲートへ委譲維持 | Python 不要の直接 2 経路 + 1-step DRAT TV（`native_domain+tv(+explore)`）を維持。即時削除しない | `domain check sql_migration` 等の受け入れゲート自体の Rust 化可否、および `contract check` 接続は未検討 `[U]`。 |
| **`xiryu domain new`** | `--declarative` はネイティブ `.toml` 生成、無指定は Python DSFL の 2 回 LLM 生成 + `delegate.py` ゲート | 宣言的 `.toml` 生成（`--declarative`）をデフォルト推奨とし、自由構文のみ Tier 1/2 `xiryu-frontend/v1` プラグインへ誘導 `[R]` | CLI デフォルト切替時期と後方互換設計は未定 `[U]`。 |

---

## 9. 実測評価（Part 2 実測記録）

- **計測環境**: `x86_64` Linux, `AMD Ryzen 9 9955HX 16-Core Processor` (32 threads)
- **バイナリ**: `xiryu-forge-rs/target/release/xiryu`（`bd9b588`, `cargo build --release` 0 warnings）、`XIRYU_CADICAL=/home/rizumita/.local/bin/cadical`、`XIRYU_KERNEL=/home/rizumita/workspace/xiryu/xiryu-kernel/target/release/xiryu-kernel`
- **計測方法**: 各コマンド **1 回ウォームアップ + 7 回計測** の壁時計時間（プロセス起動〜終了、`time.perf_counter()`、中央値 / 最小 / 最大 ms）。単一マシン上の実測値であり、他環境への一般化は保証しない。

### 9.1 1-step DRAT TV を含むエンドツーエンド実行時間

| 対象ケース | 実行コマンド（主要引数） | exit | `status` | `surface` / `assurance` | TV 義務数 | 中央値 ms | 最小–最大 ms |
| :--- | :--- | :---: | :--- | :--- | ---: | ---: | :---: |
| `sequence_safe` | `check --domain examples/declarative/sequence_flow.toml --json --evidence examples/declarative/sequence_safe.dsl` | 0 | `VERIFIED` | `declarative_dsfl` / `declarative+tv+explore` | 6 | **11.2** | 10.7–11.5 |
| `sequence_liveness` | `check --domain examples/declarative/sequence_flow.toml --json --evidence examples/declarative/sequence_liveness.dsl` | 0 | `VERIFIED` | `declarative_dsfl` / `declarative+tv+explore` | 8 | **14.4** | 13.8–15.2 |
| `db_migration` `[steps.expand_and_switch]` | 一時 `.toml`（`extends = "db_migration"`, `sequences = true`）+ `apply m: expand_and_switch(...)` | 0 | `VERIFIED` | `declarative_dsfl` / `declarative+tv+explore` | 6 | **12.0** | 11.8–12.8 |
| `db_migration` 手書き `sequence` 対照 | 同上一時 `.toml` + 3 `step` 明示記述 | 0 | `VERIFIED` | `declarative_dsfl` / `declarative+tv+explore` | 6 | **11.8** | 11.5–12.4 |
| `cluster` `[steps.drain_and_upgrade]` | 一時 `.toml`（`extends = "cluster"`, `sequences = true`）+ `apply u: drain_and_upgrade(...)` | 0 | `VERIFIED` | `declarative_dsfl` / `declarative+tv+explore` | 6 | **11.4** | 11.1–12.3 |
| `db_migration` `expand_contract_safe.dsl` | `check --domain db_migration --json --evidence examples/db/expand_contract_safe.dsl` | 0 | `VERIFIED` | `declarative_dsfl` / `declarative+tv+explore` | 20 | **18.9** | 18.4–19.5 |
| `sql_migration` `expand_contract_safe.sqlm` | `check --domain sql_migration --json --evidence examples/db/expand_contract_safe.sqlm` | 0 | `VERIFIED` | `native_verified_domain` / `native_domain+tv+explore` | 21 | **185.5** | 181.0–201.3 |
| `sql_migration` `postgres_lock_unsafe.sqlm` | `check --domain sql_migration --json --evidence examples/db/postgres_lock_unsafe.sqlm` | 1 | `VIOLATION` | `native_verified_domain` / `native_domain+tv+explore` | 8 | **13.2** | 12.6–13.9 |
| `sql_migration` `rollback_expand_only_safe.sqlm` | `check --domain sql_migration --json --evidence examples/db/rollback_expand_only_safe.sqlm` | 0 | `VERIFIED` | `native_verified_domain` / `native_domain+tv+explore` | 11 | **19.1** | 18.6–20.0 |
| `sql_migration` `rollback_after_drop_unsafe.sqlm` | `check --domain sql_migration --json --evidence examples/db/rollback_after_drop_unsafe.sqlm` | 1 | `VIOLATION` | `native_verified_domain` / `native_domain+tv+explore` | 11 | **16.3** | 15.9–17.5 |
| `generated_meta_origin.dsl`（Tier 1 注釈） | `check --domain workflow --json --evidence examples/declarative/generated_meta_origin.dsl` | 0 | `VERIFIED` | `declarative_dsfl` / `declarative+tv+explore`（+ origin 開示） | 7 | **12.2** | 11.2–17.7 |
| `frontend-plugin` Tier 1 `sample.kv` | `check --frontend-plugin examples/plugins/tier1.toml --json --evidence examples/plugins/sample.kv` | 0 | `VERIFIED` | `declarative_dsfl` / `declarative+tv+explore`（+ origin 開示） | 4 | **28.7** | 28.2–39.1 |
| `frontend-plugin` Tier 2 `sample.kv` | `check --frontend-plugin examples/plugins/tier2.toml --json --evidence examples/plugins/sample.kv` | 0 | `VERIFIED` | `native_verified_domain` / `native_domain+tv+explore` | 4 | **54.9** | 44.9–65.6 |

- `frontend-plugin` Tier 2（54.9 ms）が Tier 1（28.7 ms）より約 26 ms 遅いのは、Tier 2 が `tier2_translator.py` と `tier2_reference.py` の **2 つの Python サブプロセス**を別々に起動しているためである（`[R]`: 1 プロセス約 26 ms の Python 起動コストと整合。外れる条件: 常駐デーモンやコンパイル済みネイティブプラグインを使う場合）。

### 9.2 `meta` 合成ノイズ削減効果

| 対象 / 実行モード | exit | 実行時間（単発 ms） | `total` | `caught` | `survived` | 備考（出力抜粋） |
| :--- | :---: | ---: | ---: | ---: | ---: | :--- |
| `meta --domain workflow examples/declarative/generated_meta_origin.dsl`（既定） | **0** | 20.0 | **1** | 1 | **0** | `[meta] Filtered out 1 synthetic target(s) (pass --include-synthetic to audit them)` / グループ `route/orders:pay` (`[src: api/orders.yaml:28]`) のみ報告 |
| 同上 `--include-synthetic` | **1** | 25.1 | **2** | 1 | **1** | `settle`（`[src: gen/scaffolding.ir:90]`）の `drop when` が `survived` となりノイズで exit 1 に転落（ノイズ **1/2 = 50%** 削減） |
| `meta --domain sql_migration examples/db/expand_contract_safe.sqlm`（既定） | 0 | 361.5 | 2 | 2 | 0 | `KILLED: drop_concurrently_L30`, `KILLED: drop_not_valid_L35` (`role=user`)。`Assurance: native_domain+tv` |
| 同上 `--include-synthetic` | 0 | 345.6 | 2 | 2 | 0 | 当該 `.sqlm` には `allow_rollback` なしの合成変異 `enable_allow_rollback` が発生せず同結果 |

- 実測知見: `generated_meta_origin.dsl` では既定の `synthetic` 除外により **変異数 2 → 1（50% 減）、偽生存指摘 1 → 0（exit 1 → 0）** となった。一方、`expand_contract_safe.sqlm` のように合成変異が生成されない入力では両モードとも同一結果（手書き／通常スペックへの悪影響なし）。大規模な実生成コーパスでの平均削減率は **`[U]` 未測定**。

### 9.3 `sequence` / `[steps.*]` 記述量と差分局所性比較

| 比較対象 | 入力行数（全 / 非空非コメント） | 出力 `.xry` 行数（全 / 非空非コメント） | 備考 |
| :--- | :---: | :---: | :--- |
| `examples/declarative/sequence_safe.dsl` | 18 / **12** | 12 / **12** | `sequence tx`（2 `step`）+ `action tick` |
| 手書き `int pc 0..2` 相当（同一動作） | 11 / **11** | — | 短い例では行数差は小さいが、途中ステップ挿入で全 `pc` 定数の書き換えが必要 `[R]` |
| `db_migration` `[steps.expand_and_switch]` 呼出 | 10 / **10** | 12 / **12** | 3 ステップを 1 行 `apply m: expand_and_switch(...)` で再利用 |
| `db_migration` 3 `step` 明示 `sequence` 対照 | 12 / **12** | 12 / **12** | マクロ呼出に対し +2 行（呼出回数に比例して差が広がる `[R]`） |
| `cluster` `[steps.drain_and_upgrade]` 呼出 | 9 / **9** | 11 / **11** | 3 ステップを 1 行 `apply u: drain_and_upgrade(...)` で再利用 |
| `sequence_before.dsl` → `sequence_after.dsl`（`step audit` 途中挿入） | `diff -u`: **+6 / -4** | `diff -u`: **+7 / -5** | `tx.prepare`, `tx.commit`, `at_prepare`, `at_commit`, `done` の**識別子名が完全に保持**された（`step audit` の追加と `commit` のガード更新のみ） |

### 9.4 残る限界と未確認項目

1. **実測で確認した拒否境界**:
   - `xiryu prove --domain sql_migration --equiv true true` → exit `2`（`xiryu-tt is not extended for Tier 2 native domains`）。
   - `xiryu prove --frontend-plugin examples/plugins/tier2.toml --equiv true true` → exit `2`（プラグイン未起動）。
   - `xiryu domain check db_migration` → exit `0`（251.5 ms）。`xiryu domain check cluster` → exit `0`（249.0 ms）。
   - `xiryu check --frontend-plugin tier1.toml` / `tier2.toml` → 毎回 stderr へ `WARNING: unsandboxed external stdio plugin execution` を出力。
2. **設計上ゼロにならない限界**:
   - **共有フロントエンド**: Tier 1 / Tier 2a は `xiryu-decl-ir` を Path A/B が共有するため、`xiryu-decl-ir` 内部バグは 1-step DRAT TV で検出できない。
   - **相関誤読リスク**: Tier 2b（`sql_migration` や `tier2` プラグイン）でも両経路が同じ仕様・原典を読む限り、共通の誤読は DRAT TV を通過する（`native_domain_correlated_misreading_risk`）。
   - **Tier 1 信頼境界**: `x.frontend.origin` → `.dsl` の変換自体は TV 対象外であり、誤った `synthetic` 注釈による見落としリスクも残る。
   - **Lean 証明範囲**: `DECL_MODEL_GAP.md` 行 G6 の通り、`sequence` / `[steps.*]` / `#:` 注釈 / プラグイン境界は最小 Bool `FragSpec` 証明の外である。
   - **非サンドボックス実行**: `xiryu` 本体は Wasm ランタイムも OS サンドボックスも持たない。
3. **なお `[U]`（未測定）として残る項目**:
   - 外部 Wasm ホスト（例：`wasmtime` ラッパ）経由の `xiryu-frontend/v1` 起動・実行オーバーヘッド。
   - 大規模（数十ステップ × 多フラグ/整数）`sequence` および大規模 `.sqlm` コーパスでの TV 時間・タイムアウト上限。
   - 大規模実生成コーパスでの `meta` 平均ノイズ削減率・偽陰性率。
   - `domains/approval_flow/` ↔ 宣言的 `workflow` の全同梱例・回帰コーパスに対する完全パリティ。
   - `domain check sql_migration` 受け入れゲート自体のネイティブ Rust 化、および `xiryu contract check` の `VerifiedDomain` 対応。

---

## 10. 推論 `[R]`・未確認 `[U]` の一覧と根拠・外れる条件

| 種別 | 項目 | 根拠 | 外れる条件 |
| :--- | :--- | :--- | :--- |
| `[R]` | Python DSFL が `meta`/`prove`/`structure`/`ambiguity`/`contract` に対応できない理由は `DeclarativeSpec` 非公開にある | 各 CLI モジュールの拒否実装と `README.md` `cli-coverage` 表で確認したため。 | Python DSFL 側に同等の解析器を丸ごと別実装する場合。 |
| `[R]` | 単なる `.dsl` 2 段ロワリングの 6 つの落とし穴（`meta` ノイズ、原典位置喪失、偽 2 経路保証、整数 PC 差分崩壊、非サンドボックス、二重保守/TCB 圧） | `decl_meta.rs` の挙動、`DECL_MODEL_GAP.md` §1、`domain-dsl.en.md` §2-3、および §9.2 の実測（`synthetic` 除外で exit 1→0）に基づく。 | 自動生成を使わない極小の手書き仕様や前段自体を形式検証できる場合。 |
| `[R]` | `xiryu-tt` を翻訳器証明へ拡張すると最小 TCB 方針が崩壊する | `xiryu-tt.rs`（2,164 行）の項構文に一般帰納型がないことを直接確認したため。 | `Nat` 符号化のみで完結する極小固定ビット変換のみを扱う場合。 |
| `[R]` | `frontend-plugin` Tier 2（54.9 ms）が Tier 1（28.7 ms）より約 26 ms 遅い主因は Python プロセス 2 本起動 | Tier 2 は `tier2_translator.py` と `tier2_reference.py` を別サブプロセスで起動するため。 | 常駐プロセスやネイティブコンパイル済みプラグインを使う場合。 |
| `[R]` | `[steps.*]` は呼出回数が増えるほど記述量を圧縮し、`sequence` の `enum` PC は途中挿入時の識別子名を保つ | §9.3 の 1 呼出実測（10 行 vs 12 行）と `sequence_before.dsl` → `sequence_after.dsl` の差分確認に基づく。 | 各呼出が 1〜2 ステップのみ、または動的ループが必要な場合。 |
| `[R]` | `approval_flow` → `workflow` および `domain new --declarative` 優先が保守・品質上有利 | `workflow` は全ネイティブ解析面へ統合済みであり、非サンドボックス Python 実行を避けられるため。 | 宣言的スキーマで表現できない固有制約が残る場合。 |
| `[U]` | 外部 Wasm ホスト経由での `xiryu-frontend/v1` 起動コスト・隔離性能 | 本リポジトリに Wasm ホスト実装・計測が含まれないため。 | 外付け Wasm ホストを接続してベンチマークを実施する。 |
| `[U]` | 大規模 `sequence` / 大規模 `.sqlm` / 大規模生成 `.dsl` コーパスでの TV 時間と `meta` 平均ノイズ削減率 | §9 は同梱・最小例での実測のみのため。 | 大規模ストレステストコーパスを構築して追試する。 |
| `[U]` | `domains/approval_flow/` ↔ 宣言的 `workflow` の完全パリティ | パリティ検証スイートを未実行のため。 | 全 `.aflow` コーパスとの比較テストが通過する。 |
| `[U]` | `domain check sql_migration` ゲートの Rust 化、`contract check` の Tier 2 対応、`domain new` の既定値切替時期 | Milestone #49 のスコープ外のため。 | 別 Issue で設計・合意される。 |
