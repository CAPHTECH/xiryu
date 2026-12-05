# xiryu（犀龍）

**Untrusted AI（龍）がプロジェクト専用の形式検証ツール・証明を生成し、外部依存ゼロの極小カーネル（犀）が機械監査するハイブリッド形式検証基盤。**

[English README](README.md) | [Architecture (EN)](docs/architecture.en.md) | [DSL Reference (EN)](docs/dsl-reference.en.md) | [AI Agent Skill](skills/xiryu/SKILL.md)

---

## 名前の由来

安曇野の民話（泉小太郎伝説）に登場する **犀龍** に由来します。
* **犀（Rhino / `xiryu-kernel` & `xiryu-tt`）:** 外部依存ゼロ・各数百行（`xiryu-kernel` 約280行、`xiryu-tt` 約380行）のRust単一バイナリで構成された、堅牢で全行監査可能な極小検証カーネル（TCB）。
* **龍（Dragon / `xiryu-forge`）:** 対象プロジェクトの要件定義やドメインに合わせて変幻自在にDSL・エンコーダ・証明項を動的生成するAIフロントエンド。

生成と検証を分離する（**de Bruijn 基準** を AI に適用する）ことで、信頼できない AI の出力から数学的な確実性を引き出します。

---

## 対応している形式手法（v0.3）

| 機能 | エンジン | できること |
| :--- | :--- | :--- |
| **静的制約検証** | `xiryu-kernel` (DRAT) | RBAC権限ルール、ビジネスルールの矛盾・禁止状態検証 |
| **有界モデル検査（BMC）** | `xiryu-kernel` (DRAT) | 状態遷移・業務フローの $K$ ステップ以内のバグ探索・反例トレース出力 |
| **k-帰納法（k-Induction）** | `xiryu-kernel` (DRAT) | 初期状態から**無限ステップ先まで**の安全性証明（`enum` / `int` 対応） |
| **線形時相論理（LTL）** | `xiryu-kernel` (DRAT) | Lassoループ検出による活性（Liveness: `eventually`, `always_eventually`）検証 |
| **メタ検証（Mutation Testing）** | `xiryu-forge/mutator.py` | ルールを意図的に欠損させ、検証器の甘さ・偽陰性を自動検知 |
| **依存型による定理証明** | `xiryu-tt` (Dependent Types) | 自然数の数学的帰納法・等号書き換えによる演繹的定理証明 |

---

## クイックスタート

### 前提環境
* Rust (`cargo`)
* Python 3.10+
* CaDiCaL SATソルバ（macOS では `brew install cadical`、Debian/Ubuntu では `sudo apt install cadical`）
  * xiryu はソルバを、まず環境変数 `XIRYU_CADICAL` から、次に `PATH` 上の `cadical` から探します
    （例: `export XIRYU_CADICAL=/opt/cadical/bin/cadical`）。見つからない場合は1行のエラーを出して終了コード2で終了します。

### 1. 極小カーネル（犀）のビルド

```bash
cd xiryu-kernel
cargo build
cd ..
```

### 2. 各種検証の実行

```bash
# 1. 静的RBAC検証
python3 xiryu.py check examples/poc_rbac/policy.xry

# 2. 業務フローの有界モデル検査 (BMC)
python3 xiryu.py check examples/poc_approval/approval.xry

# 3. リトライ上限の無限ステップ安全証明 (k-Induction)
python3 xiryu.py check examples/poc_retry/retry_limit.xry

# 4. 時相論理 (LTL) によるライブロック検出（意図的にバグを含む仕様: VIOLATION・終了コード1が正しい結果）
python3 xiryu.py check examples/poc_ltl/liveness_approval.xry

# 5. メタ検証（ルール欠損ミューテーションテスト）
python3 xiryu.py meta examples/poc_approval/approval.xry

# 6. 依存型カーネルによる数学的帰納法の定理証明 (add n 0 = n)
python3 xiryu.py prove examples/poc_theorem/add_zero.xrytt

# 7. 自然言語の要件定義書(.md)から .xry を自動生成して検証
python3 xiryu.py forge examples/poc_approval/requirements.md -o out.xry --llm-cmd "claude -p"
```

### 3. テストの実行

テストは Python 標準ライブラリ（`unittest`）だけを使います。先にカーネルをビルドしてから、リポジトリのルートで実行します。

```bash
python3 -m unittest discover -s tests -v
```

CaDiCaL が `XIRYU_CADICAL` と `PATH` のどちらからも見つからない場合、CaDiCaL を使うテストはメッセージ付きでスキップされます。`cargo build` 前は、カーネルを使うテストがスキップされます。`forge` のテストはローカルの偽 LLM スクリプトを使い、実際の LLM は呼びません。

---

## xiryu 自身の検証（Chain of Trust）

1. **アーキテクチャの自己検証:** `python3 xiryu.py check examples/self_verify/xiryu_arch.xry`
2. **Rust実装のメモリ安全性・有界健全性（Kani）:** `cd xiryu-kernel && cargo kani`
3. **アルゴリズム健全性の数学的証明（Lean 4 / sorry なし）:** `lean xiryu-proof/XiryuSoundness.lean`

---

## AIエージェントからの利用

`skills/xiryu/` に Claude Code 等の AI エージェント向けスキル定義（`SKILL.md` とリファレンス）を同梱しています。`.claude/skills/xiryu` へ配置するだけで、AIエージェントが自律的に要件定義の形式検証や定理証明を実行できます。
