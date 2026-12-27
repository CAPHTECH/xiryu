# 2 層統一 DSFL アーキテクチャ設計提案

- **作成日**: 2026-12-27
- **対象リポジトリ / HEAD**: `xiryu` (`HEAD ffdd2d4`, `v0.13.0`)
- **対象 Issue / マイルストーン**: Issue #427（Part 1: 設計提案ドラフト） / Milestone #49（#421〜#427）
- **関連文書**: [translator-assurance.md](translator-assurance.md), [DECL_MODEL_GAP.md](../../xiryu-proof/DECL_MODEL_GAP.md), [MODEL_GAP.md](../../xiryu-proof/MODEL_GAP.md), [TT_MODEL_GAP.md](../../xiryu-proof/TT_MODEL_GAP.md), [domain-dsl.en.md](../domain-dsl.en.md), [declarative-dsfl.en.md](../declarative-dsfl.en.md), [README.md](../../README.md)
- **性質**: 設計提案および評価計画（本実装・TCB・既存仕様の変更なし）

### 表記ルール（事実・推論・未確認の分離）
本提案では、[translator-assurance.md](translator-assurance.md) の表記規約に準拠し、確度を明確に区別する。

- **無印（事実）**: 本作業中にリポジトリ（`HEAD ffdd2d4`）のファイル読解またはコマンド実行で直接確認した内容。
- **`[R]`（推論）**: 確認済みコード・契約・文書からの論理的推論。近傍および §10 の一覧表に「根拠」と「外れる条件」を明記する。
- **`[U]`（未確認）**: 本提案作成時点でコード実装・GitHub Issue 本文照合・実測を行っていない見積もりや未検証事項。近傍および §10 の一覧表に「根拠」と「外れる条件」を明記する。

---

## 1. 背景・問題構造

### 1.1 現行の DSFL 二重構造と Python DSFL が `meta`/`refine`/`prove` 未対応である理由

`HEAD ffdd2d4`（`v0.13.0`）時点の `xiryu` は、次の 2 種類の DSFL を併存させている（[domain-dsl.en.md](../domain-dsl.en.md), [declarative-dsfl.en.md](../declarative-dsfl.en.md), [README.md](../../README.md) `cli-coverage` 表）。

1. **宣言的 DSFL（`.toml` + `.dsl` — 標準推奨）**: Rust ワークスペースの共有フロントエンド `xiryu-decl-ir` が TOML スキーマ・`include`・マクロ・`.dsl` を `DeclarativeSpec` へ解析し、相互に依存しない 2 つのクレート `xiryu-decl-xry`（Path A: `.xry` 生成）と `xiryu-decl-semantics`（Path B: 記号意味論構築）が独立に処理し、`xiryu-forge-rs/src/decl.rs` が `xiryu-kernel` 認証付きの 1-step DRAT TV と有界明示探索を行う。
2. **カスタム Python DSFL（`domains/<name>/`）**: `approval_flow`（`.aflow`）と `sql_migration`（`.sqlm`）が同梱され、7 ファイル構成の Python パッケージを `xiryu-forge/delegate.py` 経由で実行する。

この構造のため、ネイティブ `xiryu` バイナリ上で Python DSFL は次の主要コマンドに**非対応**（exit 2 で拒否）となっている。

| コマンド | 宣言的 `.toml` DSFL | Python DSFL（`domains/<name>/`） | 確認根拠 |
| :--- | :---: | :---: | :--- |
| `check --domain` / `domain verify` | native | delegated（Python 経由） | [README.md](../../README.md) `cli-coverage` 表, `xiryu-forge-rs/src/cli/mod.rs:392-393` |
| `meta --domain` | native | **非対応（exit 2）** | `xiryu-forge-rs/src/cli/mod.rs:1749-1753` |
| `prove --domain` | native | **非対応（exit 2）** | `xiryu-forge-rs/src/tt_bridge.rs:3140` |
| `structure --domain` | native | **非対応（exit 2）** | `xiryu-forge-rs/src/cli/structure_audit.rs:246` |
| `ambiguity --domain` | native | **非対応（exit 2）** | `xiryu-forge-rs/src/cli/ambiguity.rs:229` |
| `contract check`（manifest 内 `domain`） | native | **非対応（exit 2）** | `xiryu-forge-rs/src/cli/contract/manifest.rs:355-357` |
| `refine --domain` / `diff` / `capability` / `judgment` | native | **非対応（宣言的 DSFL のみ前提）** `[R]` | [README.md](../../README.md) `cli-coverage` 表（297-301 行目） |

> `meta` / `prove` / `structure` / `ambiguity` / `contract` が Python DSFL を拒否する構造的理由は明確である。Python DSFL の `translator.py` は `.xry` テキストを出力するブラックボックスであり、ネイティブ Rust エンジンが要求する構造化 AST（`xiryu-decl-ir::DeclarativeSpec` — 変数種別・スコープ・マクロ・シンボリック read/write 等）を公開しない。結果として、`decl_meta.rs`（3,122 行）・`tt_bridge.rs`（4,361 行）・`structure_audit.rs`・`ambiguity.rs`・`refine_cmd.rs` の各解析器はすべて `xiryu-decl-ir` 上に実装されており、Python DSFL は恩恵を受けられない（`[R]`: 各 CLI モジュールの拒否実装と `README.md` `cli-coverage` 表に基づく。外れる条件: Python 側にこれら全解析器を別実装する場合だが、保守二重化を招く）。

また `sql_migration` については、すでに `xiryu guard` 用に物理分離された Rust ネイティブ実装 `xiryu-forge-rs/src/sql_migration/`（`translator.rs` 2,467 行と `reference.rs` 2,747 行が共有 AST/パーサ/ヘルパなし、`mod.rs` 280 行）が存在する一方で、`domains/sql_migration/` の Python パッケージも残っており、二重保守が発生している。

### 1.2 単なる `.dsl` 2 段ロワリングで起きる 6 つの落とし穴

「Python DSFL や外部フロントエンドが、単にテキストの `.dsl` を吐き出して既存の `xiryu-decl-ir` へ流すだけ」という素朴な 2 段ロワリングを採用すると、次の 6 つの問題が生じる（`[R]`: 既存 `decl_meta.rs`・`annotations.rs`・`evidence.rs`・`DECL_MODEL_GAP.md`・`domain-dsl.en.md` の挙動からの推論。外れる条件は各項目および §10 に示す）。

1. **`meta` ノイズの爆発**: 自動展開された補助変数・補助アクション・防御ガードがユーザ宣言と同列に `decl_meta.rs` の変異監査へかかる。その結果、実際には削除できない構造上の補助コードに対する冗長性・ガード弱化の偽指摘が増え、本当の欠陥が埋もれる（`[R]`）。
2. **原典位置・診断情報の喪失**: 構文エラー・反例・監査レポートが生成後の `.dsl` 行番号や合成アクション名で報告されると、利用者が編集した原典（SQL / 業務仕様 / 設定ファイル）へ逆引きできない（`[R]`）。
3. **翻訳保証の誤認（偽の 2 経路保証）**: 外部フロントエンドから `.dsl` への変換が 1 経路しかないのに、後段の `xiryu-decl-xry` ↔ `xiryu-decl-semantics` の 1-step DRAT TV が合格しただけで `Assurance: declarative+tv+explore` と表示されると、前段の誤変換が見逃されたまま「全体が 2 経路検証済み」と過信される（`[R]`: `DECL_MODEL_GAP.md` §1 が既に共有 `xiryu-decl-ir` の未検証リスクを警告している構造の拡張）。
4. **PC の整数インデックス化による名義安定性・差分性の崩壊**: 逐次手順を `int pc 0..M` のような数値インデックスに潰して展開すると、途中に 1 ステップを挿入・削除しただけで後続ステップの番号と遷移対応が一斉にずれ、`diff` / `refine` / `trace` / レビュー差分が壊れる（`[R]`）。
5. **非サンドボックス実行と環境依存の残存**: 外部フロントエンドや AI 生成 Python をローカル非サンドボックスで実行し続ける限り（[domain-dsl.en.md](../domain-dsl.en.md) §2・§3 の既知リスク）、意図的・偶発的な I/O・副作用・非決定性を構造的に隔離できない（`[R]`）。
6. **二重保守の温存（または TCB 肥大化への圧力）**: ネイティブ宣言的 DSFL と別経路の言語実装を並立させ続けると新機能のたびに二重移植が必要になる。逆に自由形式フロントエンドの正当性証明を `xiryu-tt` へ持ち込もうとすると、最小 TCB 方針が崩壊する（`[R]`、`xiryu-tt.rs` の項構文に基づく）。

---

## 2. 2 層統一アーキテクチャ

### 2.1 設計原則：上位ハブ `DeclarativeSpec` と 2 つの信頼階層

前節の 6 つの落とし穴に対処するため、**`xiryu-decl-ir::DeclarativeSpec` を上位ハブ（narrow waist）** とし、入力側の信頼階層を明示的に **Tier 1（Trusted Frontend）** と **Tier 2（Verified 2-Path）** の 2 層へ分離する。

```mermaid
flowchart TD
    subgraph Tier1["Tier 1: Trusted Frontend（単一経路・未検証変換）"]
        EXT_IN["ドメイン固有入力（外部構文）"]
        WASM["外付け Wasm ホスト / 隔離ランナー\nxiryu-frontend/v1 (JSON-over-stdio)"]
        EXT_DSL["生成 .dsl + 注釈\n#: x.frontend.origin: name\n#: x.meta.role: synthetic\n#: x.meta.group: id\n#: src: file:line"]
        EXT_IN --> WASM --> EXT_DSL
    end

    subgraph Hub["上位ハブ: xiryu-decl-ir"]
        TOML["宣言的 .toml + .dsl\n（sequence ブロック / #: 注釈含む）"]
        IR["DeclarativeSpec IR\n（SequenceDef / Annotation 保持）"]
        EXT_DSL --> IR
        TOML --> IR
    end

    subgraph Tier2A["Tier 2 (Declarative 2-Path): Post-IR 検証"]
        PA["Path A: xiryu-decl-xry\n(.xry 生成)"]
        PB["Path B: xiryu-decl-semantics\n(BSemantics 構築)"]
        TV1["1-step DRAT TV (tv.rs)"]
        IR --> PA
        IR --> PB
        PA --> TV1
        PB --> TV1
    end

    subgraph Tier2B["Tier 2 (Direct Parser-Isolated 2-Path): 例 sql_migration"]
        SQLM[".sqlm 入力"]
        SA["sql_migration/translator.rs\n(Path A)"]
        SB["sql_migration/reference.rs\n(Path B: 独立パーサ)"]
        TV2["1-step DRAT TV (tv.rs)"]
        SQLM --> SA
        SQLM --> SB
        SA --> TV2
        SB --> TV2
    end

    TOOLS["統一解析・検証面\nmeta / refine / prove / structure\nambiguity / diff / capability / contract"]
    IR --> TOOLS

    KERNEL["xiryu-kernel (TCB, 無変更)\nDRAT 証明書検証 / UNSAT 保証"]
    TV1 --> KERNEL
    TV2 --> KERNEL
    PA --> KERNEL
    SA --> KERNEL
```

### 2.2 3 つの主要構成要素

1. **上位ハブ `DeclarativeSpec`（`xiryu-forge-rs/crates/xiryu-decl-ir`）**
   - 現行リポジトリで既に `xiryu-decl-ir` はゼロ外部依存の独立クレートとして分離され、`xiryu-decl-xry`（Path A）と `xiryu-decl-semantics`（Path B）は `xiryu-decl-ir` にのみ依存し、相互には一切依存していない（各 `Cargo.toml` で確認）。
   - `meta` / `refine` / `prove` / `structure` / `ambiguity` / `diff` / `capability` / `contract` の統一ターゲットはこの上位ハブに集約する。

2. **`#:` 注釈拡張規約（Issue #421 計画）**
   - 既存の `xiryu-forge-rs/src/annotations.rs` は `#:` ブロック（`label:` / `id:` / `values:` / `ref:` / `src:` / `x.<ns>.<key>:`）をサポートしている（lines 68-84）。
   - 新規のトップレベルキーワードを増やすのではなく、既存の `x.<ns>.<key>:` 拡張枠に次の規約を載せることで、検証意味論を変えずに起源・ノイズ制御・原典位置を伝搬する（Issue #421 計画、本 `HEAD` では未実装）。
     - `#: x.meta.role: synthetic`: 展開で自動生成された補助要素を明示し、`decl_meta.rs` の既定実行でノイズ源から除外する（`--include-synthetic` で再包含可能）。不正値は fail-closed（exit 2）。
     - `#: x.meta.group: <id>`: 1 つの原典構成要素から展開された複数行・複数アクションをグルーピングする。
     - `#: x.frontend.origin: <name>`: 単一経路の外部フロントエンド起源を明示し、`evidence.rs` 側で Tier 1（フロントエンド変換は 1-step TV 対象外）として `Assurance` / `unmodeled` に正直に記録する。
     - `#: src: <file>:<line>`: 診断・反例・監査報告を原典ファイル・行番号へ結び付ける。

3. **名前付き `sequence` ブロックと直接 2 経路 1-step DRAT TV（Issue #422 計画）**
   - 逐次フローの PC を整数 `0..M` ではなくステップ名の `enum`（`<name>.pc = at_<label1> | at_<label2> | ... | done`）で表現する `sequence <name> { step <label>: ... }` を導入する（Issue #422 計画、本 `HEAD` では未実装）。
   - ステップ挿入・削除時に無関係なステップ名やアクション名（`<name>.<label>`）が変わらないため、`diff` / `refine` / `trace` の安定性が保たれる。
   - `xiryu-decl-ir` 内に明示的な `SequenceDef` / `SequenceStepDef` を残し、`xiryu-decl-xry`（Path A）と `xiryu-decl-semantics`（Path B）が独立にロワリングして `tv.rs`（`BEncoder`）＋ `xiryu-kernel` の 1-step DRAT TV で同値証明を行う。
   - 一方、`sql_migration`（`xiryu-forge-rs/src/sql_migration/`）のように**入力構文の段階から 2 つの独立パーサで分離済み**のドメインは、Tier 1（`.dsl` 1 経路生成）へ後退させず、直接 2 経路 1-step DRAT TV を維持する。

---

## 3. 4 フェーズのロードマップと Issue 対応（#421〜#426）

本提案書作成時点（`HEAD ffdd2d4`）では、#421〜#426 はいずれも `main` に未マージである。

> **範囲と確度についての注意**: 本作業環境はオフラインであり、GitHub Issue 本文を直接取得していない。`#421` と `#422` のスコープ・設計要点はスウォームボードの作業指示（#2, #3）で確認済みだが、`#423`〜`#426` の正確なタイトル・担当範囲・受け入れ条件本文との 1 対 1 対応は **`[U]`（要 GitHub Issue 原文照合）** として明示する。

| フェーズ | 対象 Issue | 役割（概要） | 主な依存関係 | 受け入れ条件概要 | 確度 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Phase 1: 基盤境界整備** | **#421** | 生成 `.dsl` の起源・合成注釈規約（`x.meta.role`, `x.meta.group`, `x.frontend.origin`, `#: src:`）、`decl_meta.rs` ノイズ制御（`--include-synthetic`）、`evidence.rs` の Tier 1 証跡分離 | なし（並列着手可） | 不正注釈は fail-closed（exit 2）。手書き `.dsl` への影響ゼロ。`x.frontend.origin` ありで Tier 1 信頼境界が `Assurance` / `unmodeled` に明示される。BoDD Phase A/B/C 通過。 | ボード #2 で確認済み（実装未マージ） |
| **Phase 1: 基盤境界整備** | **#422** | 宣言的 DSFL の名前付き `sequence` ブロック（`features.sequences`, `limits.max_sequences`/`max_sequence_steps`, `enum` PC、Path A/B 独立 1-step DRAT TV） | なし（#421 注釈規約と設計整合） | 重複名・空 sequence・入れ子・動的ループ・上限超過・不正 `<name>.pc` 参照・競合節を fail-closed 拒否。`bmc`/`induction`/`ltl`/`ltl_complete` で TV 合格し、注入故障を TV が検出。 | ボード #3 で確認済み（実装未マージ） |
| **Phase 2: Tier 1 接続・隔離** | **#423〜#426 のうち該当 Issue** `[U]` | `xiryu-frontend/v1` JSON-over-stdio 契約の定義と、外付け Wasm ホストによるサンドボックス分離（本体ゼロ外部依存の維持） | #421（`x.frontend.origin` / `#: src:` / `synthetic`） | 不正 JSON・サイズ超過・タイムアウト・未承認出力の fail-closed 処理。ゼロ外部依存維持。Tier 1 ラベル付与が強制される。 | `[U]`（正確な Issue 番号割り当て・仕様詳細は GitHub 原文確認要） |
| **Phase 3: 既存 DSFL 移行統合** | **#423〜#426 のうち該当 Issue** `[U]` | `approval_flow` → `workflow`（`sequence` + `#:` 注釈）移行経路の整備、`sql_migration` の Rust Tier 2（`src/sql_migration/`）統合、`domain new` の宣言的優先方針 | #421, #422（および Phase 2 契約） | 既存 `.aflow` / `.sqlm` のパリティ確認。`sql_migration` が直接 2 経路保証を失わないこと。即時削除しないこと。 | `[U]`（正確な Issue 番号割り当て・仕様詳細は GitHub 原文確認要） |
| **Phase 4: 検証・文書・運用指針** | **#427**（本提案）および #423〜#426 のうち最終統合 Issue `[U]` | 本設計提案書（Part 1）の確定、実測評価（Part 2）の記入、スキル・README・回帰テスト更新と移行判定 | Phase 1〜3 の実装完了 | 全実測指標を再現コマンド付きで記録（`[U]` を解消）。`tests/test_skill_contract.py`・`tests/test_cli_coverage.py`・PR スモークテスト `skipped=0`。 | #427 Part 1 は本文書で起草。Part 2 / 最終統合 Issue 番号は `[U]` |

---

## 4. Tier 1 vs Tier 2 の `Assurance` / `Scope` / `unmodeled` 境界表

`HEAD ffdd2d4` の `xiryu-forge-rs/src/decl.rs`（2810-2822 行目）および `xiryu-forge-rs/src/evidence.rs`（101-108, 380-394, 430-444, 787-800 行目）で確認した現行の契約を基準に、提案する 2 層（うち Tier 2 は 2 サブタイプ）の境界を定義する。

| 階層 | 経路の特徴 | 対象例 | `Assurance` 表示（現行 / 提案） | `Scope` 種別（`evidence.rs:scope_kind_for`） | 何が検査・証明されるか | `unmodeled` / 信頼仮定（明記必須） |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Tier 1: Trusted Frontend**（`x.frontend.origin` あり） | 外部フロントエンド（単一経路）が `.dsl` + `#: x.frontend.origin: <name>` を生成し、`xiryu-decl-ir` へ渡す | 将来の `xiryu-frontend/v1` 経由フロントエンド、`domain new` の外部生成フロントエンド | **提案**: `declarative+tv+explore`（または `declarative+tv`）とは明確に区別し、前段 `<origin>` が未検証（trusted frontend）である旨を表示 `[U]`（正確な文言は #421 実装で確定） | `mode` に応じ `unbounded_proof`（`induction`/`ltl_complete`）、`bounded_check`（`bmc`/`ltl`）、`single_trace`（`VIOLATION`）、`no_verdict` | **`.dsl` 以降のみ**: Post-IR の Path A ↔ Path B 1-step DRAT TV、`xiryu-kernel` 認証済みソルバ検証、予算内の明示探索一致 | **`<origin>` → `.dsl` 変換自体は 1-step DRAT TV の対象外（単一経路の信頼境界）**。`xiryu-decl-ir` 共有フロントエンド（`shared_declarative_frontend_unproved`）。`spec_models_real_system`。`xiryu-kernel` TCB。 |
| **Tier 2a: Verified 2-Path（Declarative）**（`x.frontend.origin` なし） | 利用者または宣言的テンプレートが `.toml` + `.dsl` を直接供給。`xiryu-decl-ir` を共有したうえで Path A / Path B が独立展開 | 組み込み 7 テンプレート（`workflow`, `state_machine`, `protocol`, `security_protocol`, `cluster`, `config_policy`, `db_migration`）、#422 `sequence` 含むカスタム `.toml` | **現行確認済み**:<br>`declarative+tv+explore`（TV 合格 + 明示探索一致）<br>`declarative+tv`（TV 合格、明示探索スキップ/予算超過） | 同上（`unbounded_proof` / `bounded_check` / `single_trace` / `no_verdict`） | Post-IR の Path A（`xiryu-decl-xry`）↔ Path B（`xiryu-decl-semantics`）の 1-step DRAT TV（`xiryu-kernel` 認証）、ソルバ検証、予算内の明示探索一致 | **`xiryu-decl-ir`（TOML ロード・`include`・マクロ・`#:` 注釈・`sequence` 展開・`.dsl` パーサ）は Path A/B 共有のため 1-step TV で検出不能**（`shared_declarative_frontend_unproved`）。多ステップ展開（`cnf.rs`）は Lean モデル外（最小 Bool 断片除く）。 |
| **Tier 2b: Verified 2-Path（Direct Parser-Isolated）** | 入力構文の段階から物理分離された 2 パーサ・2 ロワラーがそれぞれ Path A / Path B を構築 | `xiryu-forge-rs/src/sql_migration/`（`translator.rs` ↔ `reference.rs`、`xiryu guard` で使用中） | 現行は `guard` 内で `1-step translation validated (<N> obligations kernel-checked)` を記録（`sql_migration/mod.rs:160`） | `bounded_check`（`mode bmc`, `horizon` 以内）または `single_trace`（`VIOLATION`） | **入力テキストからの** 2 独立経路（Path A ↔ Path B）の 1-step DRAT TV（`xiryu-kernel` 認証）および DRAT 認証付き BMC | 共通の仕様書（`spec.md`）の誤読・意図とのずれ（Gap A/B）。`sql_extract` 等の前処理や `-- xiryu:` プラグマの信頼仮定（[domain-dsl.en.md](../domain-dsl.en.md) §2）。多ステップ展開（`cnf.rs`）。 |

> **原則**: Tier 1 の出力を Tier 2a / 2b と同じ信頼ラベルで表示してはならない。`x.frontend.origin` が存在する場合は `contract`（`xiryu-forge-rs/src/cli/contract/mod.rs`・`sarif.rs`）や `xiryu-evidence/v1` の `unmodeled` にもそのまま伝搬させる必要がある。

---

## 5. `prove`（`xiryu-tt`）を拡張しない判断根拠と最小 TCB の維持

### 5.1 現行リポジトリで確認した上限と規模

`HEAD ffdd2d4` で直接確認した `xiryu-kernel` と `tt_bridge.rs` の数値は次の通りである。

| 対象 | 実測値 / 定数値（`HEAD ffdd2d4`） | 確認箇所 |
| :--- | :--- | :--- |
| `xiryu-kernel/src/main.rs`（DRAT 検査器） | **609 行**、外部依存ゼロ | `wc -l`, `xiryu-kernel/Cargo.toml` |
| `xiryu-kernel/src/bin/xiryu-tt.rs`（依存型検査器） | **2,164 行**、外部依存ゼロ | `wc -l`, `xiryu-kernel/Cargo.toml` |
| `xiryu-tt` の項構文 | `Type`, `Var`, `Pi`, `Lam`, `App`, `Nat`, `Zero`, `Succ`, `NatRec`, `Eq`, `Refl`, `EqRec` のみ（一般帰納型・`List`・`String`・AST 型なし） | `xiryu-kernel/src/bin/xiryu-tt.rs:21-35` |
| `xiryu-tt` の数値リテラル上限 | `MAX_NAT_LITERAL = 1024` | `xiryu-kernel/src/bin/xiryu-tt.rs:49` |
| `prove`（`tt_bridge.rs`）Bool パラメータ上限 | `MAX_BOOL_PARAMS = 6` | `xiryu-forge-rs/src/tt_bridge.rs:23` |
| `prove`（`tt_bridge.rs`）有界 `Nat` 上限 | `MAX_NAT_BOUND = 16` | `xiryu-forge-rs/src/tt_bridge.rs:24` |
| `prove`（`tt_bridge.rs`）`Nat` リテラル上限 | `MAX_NAT_LITERAL = 64` | `xiryu-forge-rs/src/tt_bridge.rs:25` |
| `prove`（`tt_bridge.rs`）Peano 値上限 | `MAX_PEANO_VALUE = 1024` | `xiryu-forge-rs/src/tt_bridge.rs:26` |
| `prove`（`tt_bridge.rs`）総ケース数上限 | `MAX_TOTAL_CASES = 256` | `xiryu-forge-rs/src/tt_bridge.rs:27` |
| `prove`（`tt_bridge.rs`）式深さ / ノード上限 | `MAX_FORMULA_DEPTH = 64`, `MAX_AST_NODES = 4096` | `xiryu-forge-rs/src/tt_bridge.rs:28-29` |

> **過去文書との差分メモ**: [translator-assurance.md](translator-assurance.md)（2026-12-05、`HEAD 9fc14b8`）には `xiryu-kernel`: 626 行 / `xiryu-tt`: 882 行と記録されている。現行 `HEAD ffdd2d4` では DRAT 側が 609 行、`xiryu-tt` 側が Kani 対応等を経て 2,164 行へ変化している。それでも「最小 TCB・一般帰納型を持たない」性質は変わらない。

### 5.2 拡張しない理由

1. **表現力と TCB 最小性の衝突**: 翻訳器全体（`.dsl` / `.sqlm` 構文木、`DeclarativeSpec`、`SequenceDef`、`.xry` 構文木、意味論、抽出）を `xiryu-tt` で証明するには、一般帰納型・全域再帰検査・多相データ型等を `xiryu-tt.rs` へ追加する必要があり、すでに 2,164 行ある TCB バイナリが数倍規模へ膨らむ（`[R]`: `xiryu-tt.rs:21-35` の項構文定義に基づく。外れる条件: すべてを `Nat` ゲーデル数へ符号化する極めて小さな固定ビット変換のみを扱う場合だが、証明サイズと保守性が破綻する）。
2. **Lean / Kani 検証資産の維持コスト**: `xiryu-tt` を変更すると `xiryu-proof/XiryuTTSoundness.lean`・[TT_MODEL_GAP.md](../../xiryu-proof/TT_MODEL_GAP.md)・`tt_difftest.py`・Kani ハーネスのすべてを再検証・再証明する義務が生じる（`AGENTS.md` の TCB 変更規則）。
3. **1-step DRAT TV との役割分担**: 翻訳の正しさについては、既存の **609 行の `xiryu-kernel` を 1 行も変更せず** に実行ごとの 1-step DRAT TV で機械検証できる。
4. **結論**: `prove`（`xiryu-tt`）は **`Bool ≤ 6`、有界 `Nat ≤ 16`、総ケース `≤ 256`** という現行境界のまま「宣言的 DSFL 上の局所等式・含意の依存型証明」に特化させ、DSFL 統一のために `xiryu-tt` や `xiryu-kernel` を拡張しない。

---

## 6. `xiryu-proof/DECL_MODEL_GAP.md` の Lean 境界との関係

[DECL_MODEL_GAP.md](../../xiryu-proof/DECL_MODEL_GAP.md) に記録された Lean 4.36.0 の形式証明境界（標準公理 `{propext, Classical.choice, Quot.sound}` のみ、`sorry` なし）と、本提案の 2 層統一アーキテクチャの関係は次の通りである。

| 層 | Lean で証明済み（事実） | 実行時チェック / 有限テスト | 本提案で追加・変更する要素との関係（未証明・仮定） |
| :--- | :--- | :--- | :--- |
| **Stage 0: 入力・意図** | なし | なし | 原典入力や業務要件とモデルの忠実性（Gap A）は**仮定**。 |
| **Stage 1: 共有フロントエンド（`xiryu-decl-ir`）** | **未証明（証明対象外）** | ユニット/統合テスト、実行時エラー検査 | **#421 の `#:` 注釈拡張、#422 の `sequence` 構文解析・展開、および Tier 1 外部フロントエンドはすべて `FragSpec` より前段**であり、Lean 証明の**対象外（仮定）**。 |
| **Stage 2a: `.xry` テキスト往復** | `neg_raw`（`foldNot`）と Bool `make_unchanged_bool_ast`（`makeUnchanged`）のみ | 35 仕様の Lean↔Rust 完全 CNF 一致（有限テスト） | `emit_xry` の文字列印字と `parse_xry_spec` の字句/構文解析は未証明。 |
| **Stage 2b: CNF コンパイル（`cnf.rs`）** | 最小 Bool 安全断片 `FragSpec` に対する `compileDeclStep1_sem_iff`（1-step 双方向意味保存）、`XiryuDeclBMC.lean`（疎割当モデルの有界 Bool 合成）、`XiryuDeclFinite.lean`（1-hot 有限値表現） | 35 仕様完全一致、3,008 状態対、`bounded_bool_traces_and_shifted_bad_time`、`finite_blocks_at_each_time`、故障注入校正 | 複数 `forbid` の合成、`induction`、`ltl` / `ltl_complete`、`fair` / `stutter`、算術・型付き遷移合成、コンテナ、`havoc`、シンボリック read/write、Rust 実装との形式的精緻化は**未証明**。 |
| **Stage 3: Path B & 1-step TV** | 最小 Bool 断片のフレーム等価性（`pathB_actionRel_iff`） | 実行ごとの `xiryu-kernel` 認証付き 1-step DRAT TV | #422 の `sequence` が導入する `enum` PC 遷移は `FragSpec`（Bool のみ）の**外**。実行時の 1-step DRAT TV と `XiryuDeclFinite.lean` の有限値表現テストに依拠する。`explore.rs` 自体は未証明。 |
| **Stage 4–5: ソルバ & TCB** | `XiryuSoundness.lean`（`verifyImpl_sound`, `watchedRup_sound` 等） | CaDiCaL は非信頼。UNSAT は `xiryu-kernel` が DRAT 検証 | [MODEL_GAP.md](../../xiryu-proof/MODEL_GAP.md) の残余ギャップ（DIMACS/DRAT パーサ、`i32` 境界、非形式的 Rust↔Lean ギャップ、Kani 境界）。 |

**過大主張の禁止**: 本アーキテクチャを導入しても、**「`#:` 注釈や `sequence` や Tier 1 フロントエンドが Lean で証明された」とは言えない**。Lean 定理が保証するのは `FragSpec`（`xiryu-decl-ir` 後段の最小 Bool 安全断片）・有界 Bool 合成モデル・有限値 1-hot 符号化モデルのみである。

---

## 7. ゼロ外部クレート依存ポリシーと `xiryu-frontend/v1` JSON-over-stdio 設計

### 7.1 現行のゼロ外部依存ポリシー（事実）

以下のすべての `Cargo.toml` において、外部クレート依存は **ゼロ** である（ワークスペース内の path 依存のみ）。

- `xiryu-forge-rs/Cargo.toml`（`# Zero external dependencies: fast offline builds and minimal supply-chain surface.`）
- `xiryu-forge-rs/crates/xiryu-decl-ir/Cargo.toml`
- `xiryu-forge-rs/crates/xiryu-decl-xry/Cargo.toml`
- `xiryu-forge-rs/crates/xiryu-decl-semantics/Cargo.toml`
- `xiryu-kernel/Cargo.toml`（`# Trusted Computing Base: zero external dependencies`）

また `xiryu-forge-rs/src/json.rs` に自前 JSON パーサ／シリアライザが既に備わっており、`conformance` コマンドには stdio 経由で外部ドライバと通信する既存パターンがある（[README.md](../../README.md) `cli-coverage` 表 306 行目）。

### 7.2 なぜ Wasm ランタイムを内蔵せず `xiryu-frontend/v1` JSON-over-stdio にするか

| 選択肢 | ゼロ外部依存 | ビルド / 供給網影響 | サンドボックス隔離 | 言語自由度 |
| :--- | :---: | :--- | :--- | :--- |
| **内蔵 Wasm ランタイム**（例：`wasmtime` / `wasmer` クレート組込） | **崩壊** | 大規模な依存ツリー・オフラインビルド悪化・供給網攻撃面の拡大 `[R]` | 強（同一プロセス内で完結） | Wasm コンパイル可能言語 |
| **`xiryu-frontend/v1` JSON-over-stdio + 外付け Wasm ホスト（採用方針）** | **維持** | 依存追加ゼロ。`xiryu-forge-rs/src/json.rs` を再利用可能 `[R]` | 強（**外付け Wasm ホスト**がメモリ・CPU・FS・NW 遮断を強制）。ただしホスト未利用時は隔離されない | 任意（Wasm モジュールでも他プロセスでも可） |

- **判断根拠（`[R]`）**: `xiryu` 本体（および `xiryu-kernel`）の「高速オフラインビルド・最小サプライチェーン攻撃面」というリポジトリ不変条件を維持するため、Wasm 実行エンジンを Rust ワークスペースへ直接依存させない。代わりに、`xiryu` 本体は軽量な `xiryu-frontend/v1` JSON-over-stdio 契約だけを話し、セキュリティ隔離は**外付け Wasm ホスト**（またはコンテナ・OS サンドボックス等の外部ランナー）へ委譲する（外れる条件: 外部ホスト配布が運用上不可能になり、かつ依存追加ポリシー自体をプロジェクトとして変更する合意が得られた場合）。
- **未実装事項（`[U]`）**: `xiryu-frontend/v1` の正確なメッセージスキーマ、バイト数・入れ子・タイムアウト上限、エラーコード、および外付け Wasm ホストのオーバーヘッドと配布形態は現時点で未実装・未検証である。

---

## 8. 既存 Python DSFL からの移行指針（即時削除はしない）

既存の Python DSFL や利用者の `.aflow` / `.sqlm` ワークフロー、および回帰テスト資産を壊さないため、**即時削除は行わない**。対象ごとの移行方針を次表に定める。

| 既存要素（`HEAD ffdd2d4`） | 移行先（目標） | 理由・得られる効果 | 残課題・未確認事項 |
| :--- | :--- | :--- | :--- |
| **`domains/approval_flow/`**（`.aflow`, `domain.json`: `bool_vars 16, int_vars 3, int_max 10, enum_vars 5, enum_values 16, horizon 12, transitions 15`） | 宣言的 **`workflow`** テンプレート（`.toml` + #422 `sequence` + #421 `#:` 注釈） | 宣言的 IR に統一され、`meta` / `refine` / `prove` / `structure` / `ambiguity` / `contract` がネイティブ利用可能になる `[R]` | `require_before` の意味解釈・複数カウンタ/制約・既存 `.aflow` サンプルとの完全パリティ検証は未実施 `[U]`。 |
| **`domains/sql_migration/`**（`.sqlm`, `domain.json`: `bool_vars 31, int_vars 1, int_max 10, enum_vars 1, enum_values 5, horizon 10, transitions 12`） | **Rust Tier 2**（`xiryu-forge-rs/src/sql_migration/` の `translator.rs` ↔ `reference.rs`） | 既に物理分離された 2 経路 + 1-step DRAT TV が `xiryu guard` で稼働済み。`.dsl` 1 経路（Tier 1）へ落とさず、**直接 2 経路保証と Python 不要の高速実行を維持**できる | `check --domain sql_migration` 等の CLI 経路をネイティブ Rust 側へ切り替えた際の Python 参照実装との完全パリティ、および `meta`/`refine` 等の接続可否は未確認 `[U]`。 |
| **`xiryu domain new`**（現行：無指定で Python DSFL の 2 回 LLM 生成 + `delegate.py` ゲート、`--declarative` でネイティブ `.toml` 生成） | **宣言的 `.toml`（`--declarative`）をデフォルト推奨**。自由構文が必要な場合のみ Tier 1（`xiryu-frontend/v1`）または例外的な Python DSFL | AI が 30〜100 行の宣言的スキーマを生成する方が 7 ファイルの Python パッケージより誤りにくく、非サンドボックス Python 実行も避けられる `[R]`（[translator-assurance.md](translator-assurance.md) §6 参照） | CLI のデフォルト挙動変更時期と後方互換フラグの設計は未定 `[U]`。 |

### 段階的非推奨化ゲート（即時削除しない手順）

1. **パリティ検証**: 既存同梱例・回帰コーパスすべてで旧 Python DSFL と移行先の判定・反例深さ・エラー拒否（fail-closed）が一致することを確認する。
2. **併存と案内**: 両経路を併存させたまま、ドキュメント・スキル・警告メッセージで移行先を案内する。
3. **削除判断**: 十分な移行期間と利用者影響確認を経たうえで初めて別 Issue にて非推奨化・削除を判断する（Milestone #49 内では即時削除しない）。

---

## 9. 実測評価（すべて `[U]` 未測定プレースホルダ）

本提案書は Part 1（設計ドラフト）であり、**以下の実測項目はすべて未測定（`[U]`）** である。Part 2（実装完了後の計測更新）で再現コマンド・コミット SHA・実行環境・生データとともに記入し、`[U]` を解消する。

> **参考値の区別**: [translator-assurance.md](translator-assurance.md) §4.1 には、旧 Python `approval_flow` に対するスクラッチ実験値（`16f_2c10_4s` で 0.365s、`16f_4c10_16s` で 0.906s）が記録されている。これらは**本提案の #421/#422 実装に対する実測値ではない**ため、以下の表では根拠データとして流用せず、すべて `[U]` とする。

| 評価項目 | 評価指標 | 計測対象・手順（予定） | ベースライン比較対象 | 実測値（現時点） | 残る限界・注意点 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1. 1-step DRAT TV 時間** | 総時間（ms/s）、義務数、最大 CNF（変数数 / 節数）、`xiryu-kernel` 検証時間、タイムアウト有無 | `sequence` ブロック有無 × 小/中/大（例：4 / 8 / 16 ステップ、フラグ・整数組合せ）、および `sql_migration` Rust Tier 2 の同梱・大規模 `.sqlm` を release ビルドで複数回実行し中央値・最大値を記録 | `sequence` 不使用の手書き `.dsl`、および旧 Python `domains/sql_migration/`（`delegate.py` 経由） | **`[U]` 未測定** | 複雑な多変数算術や数百アクションを含む遷移では単一責務 CNF でも DRAT 検証時間が伸びる可能性。 |
| **2. `meta` ノイズ削減率** | `meta` 総指摘数、冗長性 / ガード弱化指摘数、`synthetic` 除外による削減率（`1 - 除外後 / 全件`）、注入欠陥の検出維持率、監査時間 | `#: x.meta.role: synthetic` と `#: x.meta.group:` を付与した生成 `.dsl` コーパスで、`xiryu meta --domain ...` をデフォルト実行 vs `--include-synthetic` 実行で比較。意図的に欠陥を注入した対照ケースで真陽性が落ちないことも確認 | `--include-synthetic` 有効時（除外なし） | **`[U]` 未測定** | 誤って本当に検証すべき要素へ `synthetic` を付けた場合、欠陥が隠れるリスク（Tier 1 側の注釈誤りは防げない）。 |
| **3. `sequence` / `[steps.*]` 記述量比較** | 行数、バイト数、アクション数、1 ステップ途中挿入時の `git diff` 変更行数（差分局所性） | 同一シナリオ（例：`approval_flow` 相当フロー、rolling deploy、多段決済フロー）を (a) 手書き `int pc` + `action`、(b) `[steps.*]` 相当の個別展開、(c) 名前付き `sequence` ブロックで記述し比較 | (a) 手書き `int pc`、(b) `[steps.*]` 展開 | **`[U]` 未測定** | 動的なループや再帰・入れ子フローは `sequence` 対象外のため記述量比較の母集団から外れる。 |
| **4. 残る限界・運用コスト** | JSON-over-stdio 往復オーバーヘッド（ms）、Wasm ホスト起動コスト、大規模仕様での `explore.rs` 予算超過頻度、`xiryu-decl-ir` 共有フロントエンドの欠陥露出 | `xiryu-frontend/v1` プロトタイプ + 外付け Wasm ホストおよび既存回帰コーパスで計測。境界プローブ / 故障注入で共有フロントエンドの未検出ケースを整理 | 直接 `.dsl` 読み込み（Tier 2a）、Rust 直接 `sql_migration`（Tier 2b） | **`[U]` 未測定** | 本アーキテクチャでも「共有 `xiryu-decl-ir` バグ」「Tier 1 変換バグ」「`cnf.rs` 多ステップ展開バグ」「業務意図とモデルのずれ（Gap A）」は原理的にゼロにならない。 |

---

## 10. 推論 `[R]`・未確認 `[U]` の一覧と根拠・外れる条件

| 種別 | 項目 | 根拠 | 外れる条件 |
| :--- | :--- | :--- | :--- |
| `[R]` | Python DSFL が `meta` / `refine` / `prove` 等に対応できない構造的理由は `DeclarativeSpec` 非公開にある | `cli/mod.rs:1749-1753`, `tt_bridge.rs:3140`, `structure_audit.rs:246`, `ambiguity.rs:229`, `contract/manifest.rs:355-357`, `README.md` `cli-coverage` 表で宣言的 `.toml` 限定を直接確認したため。 | Python DSFL 側にも同等の解析・変異・証明エンジンを丸ごと別実装する場合。 |
| `[R]` | 単なる `.dsl` 2 段ロワリングで 6 つの落とし穴（`meta` ノイズ、原典位置喪失、偽 2 経路保証、整数 PC の差分崩壊、非サンドボックス、二重保守/TCB 圧）が生じる | `decl_meta.rs` が宣言単位で変異を生成すること、`DECL_MODEL_GAP.md` §1 が共有フロントエンドの TV 非対象リスクを示すこと、`domain-dsl.en.md` §2-3 が非サンドボックス実行リスクを記すことから推論。 | 自動生成を一切行わない手書き `.dsl` のみや、前段変換を別途形式検証できる極小構文のみに限定する場合。 |
| `[R]` | `xiryu-tt` を翻訳器証明へ拡張すると最小 TCB 方針が崩壊する | `xiryu-kernel/src/bin/xiryu-tt.rs`（2,164 行）の項構文が `Type/Pi/Lam/App/Nat/NatRec/Eq/Refl/EqRec` のみで一般帰納型を持たないことを直接確認したため。 | `Nat` 符号化のみで完結する極小の固定ビット変換だけを証明対象とする場合。 |
| `[R]` | Wasm ランタイム内蔵より `xiryu-frontend/v1` JSON-over-stdio + 外付け Wasm ホストの方がゼロ外部依存方針に合致する | `xiryu-forge-rs/Cargo.toml` および 3 子クレート・`xiryu-kernel/Cargo.toml` がゼロ外部依存を明記し、`src/json.rs` と `conformance` stdio の既存実装があるため。 | 外部ホストの配布が禁止され、かつプロジェクトが依存追加ポリシー自体を緩和する決定をした場合。 |
| `[R]` | `approval_flow` → `workflow`、`domain new --declarative` 優先が保守・品質上有利 | `approval_flow` は `meta`/`prove`/`structure` 非対応かつ非サンドボックス Python 実行を伴う一方、宣言的 `.toml` は全ネイティブ解析面へ統合済みであり、[translator-assurance.md](translator-assurance.md) §6 でも短スキーマ生成の優位性が整理されているため。 | 宣言的スキーマ＋`sequence` で表現できない固有制約が残る場合。 |
| `[U]` | #423〜#426 の正確な Issue タイトル・番号割り当て・受け入れ条件本文 | オフライン環境のため GitHub Issue 原文を直接参照できていない（ボード #2〜#4 では #421, #422, #427 のみ確認）。 | オンライン環境で GitHub Issue #423〜#426 原文と照合・更新する。 |
| `[U]` | Tier 1 の正確な `Assurance` / `unmodeled` 出力文字列 | #421 は本 `HEAD ffdd2d4` で未マージのため。 | #421 実装（Phase A〜C）がマージされ契約が確定する。 |
| `[U]` | `xiryu-frontend/v1` のワイヤスキーマ・上限・タイムアウト・Wasm ホスト性能 | 現時点でリポジトリ内に該当実装が存在しない（`git grep xiryu-frontend` が 0 件）。 | Phase 2 の実装と計測が完了する。 |
| `[U]` | `approval_flow` ↔ `workflow`、および Python `sql_migration` ↔ Rust `sql_migration` の完全パリティ | 本作業ではパリティテストを未実行。 | Phase 3 のパリティ検証スイートが全件通過する。 |
| `[U]` | §9 の全実測指標（1-step DRAT TV 時間、`meta` ノイズ削減率、`sequence`/`[steps.*]` 記述量比較、運用コスト） | #421/#422 および Phase 2/3 が未実装のため未測定。 | #427 Part 2 で実測・記録し、`[U]` を解消する。 |
