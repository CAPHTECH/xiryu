# xiryu（犀龍）

**Untrusted AI（龍）がプロジェクト専用の形式検証ツール・証明を生成し、外部依存ゼロの極小カーネル（犀）が機械監査するハイブリッド形式検証基盤。**

[English README](README.md) | [Architecture (EN)](docs/architecture.en.md) | [DSL Reference (EN)](docs/dsl-reference.en.md) | [AI Agent Skill](skills/xiryu/SKILL.md)

---

## 名前の由来

安曇野の民話（泉小太郎伝説）に登場する **犀龍** に由来します。
* **犀（Rhino / `xiryu-kernel` & `xiryu-tt`）:** 外部依存ゼロ・各数百行のRust製の極小検証カーネル（TCB）。全行を人が監査できる大きさです。行数（`wc -l`、コメントと空行を含む）は、`xiryu-kernel/src/main.rs` が626行で、そのうちチェッカ本体は約314行（1〜314行目）、残りは Kani のハーネスと単体テストです。`xiryu-kernel/src/bin/xiryu-tt.rs` は441行です（テストは `xiryu-kernel/tests/` にあり、この数に含みません）。形式的に検査しているのは DRAT カーネルの一部だけで、`xiryu-tt` には形式的な証明がありません（[xiryu 自身の検証](#xiryu-自身の検証chain-of-trust) を参照）。
* **龍（Dragon / `xiryu-forge`）:** 対象プロジェクトの要件定義やドメインに合わせて変幻自在にDSL・エンコーダ・証明項を動的生成するAIフロントエンド。

生成と検証を分離する（**de Bruijn 基準** を AI に適用する）ことで、信頼できない AI の出力から数学的な確実性を引き出します。

---

## 対応している形式手法（v0.3）

| 機能 | エンジン | できること |
| :--- | :--- | :--- |
| **静的制約検証** | `xiryu-kernel` (DRAT) | RBAC権限ルール、ビジネスルールの矛盾・禁止状態検証 |
| **有界モデル検査（BMC）** | `xiryu-kernel` (DRAT) | 状態遷移・業務フローの $K$ ステップ以内のバグ探索（深さ $0..K$ をすべて検査）・最短の深さの反例トレース出力 |
| **k-帰納法（k-Induction）** | `xiryu-kernel` (DRAT) | 初期状態から**無限ステップ先まで**の安全性証明（`enum` / `int` は one-hot 展開）。帰納ステップが失敗した場合は証明とも違反ともせず `INCONCLUSIVE` と報告 |
| **線形時相論理（LTL）** | `xiryu-kernel` (DRAT) | 活性（`eventually`, `always_eventually`）の**有界**検査: 遷移 $N$ 回以内の Lasso 型反例を探索する。$N$ 以内に Lasso がないことは活性の完全な証明ではない。見つかった Lasso は常にちょうど $N$ 回の遷移を持つ（指定した上限での1回の問い合わせ）。最短とは限らない |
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

`xiryu.py` のどのコマンドを使う前にも、これを実行してください。`xiryu.py` が使うのは `xiryu-kernel/target/debug/` の
デバッグビルドだけです（`--release` でビルドしただけでは足りません）。見つからない場合は1行の `[xiryu] ERROR` を出して終了コード2で終了します。
ソースを更新したら、そのたびにビルドし直してください。xiryu は各カーネルに証明書や証明を渡す前に、実行ごとに1回プロトコルを問い合わせます
（`xiryu-kernel --protocol` はちょうど `xiryu-kernel protocol 2`、`xiryu-tt --protocol` はちょうど `xiryu-tt protocol 1` を出力し、終了コード0）。
古いソースからビルドしたバイナリは別の応答をします（パスしか受け付けない旧カーネルは使い方を表示します）。その場合 xiryu は結果を読まずに
`[xiryu] ERROR: kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build` を出して終了コード2で終了します。

### 2. 各種検証の実行

```bash
# 1. 静的RBAC検証                  -> VERIFIED, Detail: VERIFIED UP TO 0 STEPS (BMC), 終了コード 0
python3 xiryu.py check examples/poc_rbac/policy.xry

# 2. 業務フローの有界モデル検査 (BMC) -> VERIFIED, Detail: VERIFIED UP TO 3 STEPS (BMC), 終了コード 0
python3 xiryu.py check examples/poc_approval/approval.xry

# 3. リトライ上限の無限ステップ安全証明 (k-Induction) -> VERIFIED, Detail: INFINITE-STEP VERIFIED (k-Induction), 終了コード 0
python3 xiryu.py check examples/poc_retry/retry_limit.xry

# 4. 時相論理 (LTL) によるライブロック検出（意図的にバグを含む仕様） -> VIOLATION と Lasso 型トレース, 終了コード 1
python3 xiryu.py check examples/poc_ltl/liveness_approval.xry

# 5. メタ検証（ルール欠損ミューテーションテスト） -> "[meta] PASS (caught)" が 5 行, 終了コード 0
python3 xiryu.py meta examples/poc_approval/approval.xry

# 6. 依存型カーネルによる数学的帰納法の定理証明 (add n 0 = n) -> VERIFIED (ALL THEOREMS QED), 終了コード 0
python3 xiryu.py prove examples/poc_theorem/add_zero.xrytt

# 7. 自然言語の要件定義書(.md)から .xry を自動生成して検証（実際の LLM を呼ぶ。終了コードは check と同じ）
python3 xiryu.py forge examples/poc_approval/requirements.md -o out.xry --llm-cmd "claude -p"
```

### 結果と終了コード

終了コードだけでなく、状態の行（`[xiryu] Result: ...`）を読んでください。

| コマンド | 状態 | 終了コード | 意味 |
| :--- | :--- | :---: | :--- |
| `check`, `forge` | `VERIFIED` | 0 | すべての UNSAT 証明書を `xiryu-kernel` が受理した。範囲は `Detail:` 行に出る: `VERIFIED UP TO N STEPS (BMC)` = 遷移 N 回以内に禁止状態へ到達しない。`INFINITE-STEP VERIFIED (k-Induction)` = 任意の深さで到達しない。`NO LASSO WITHIN N STEPS (bounded LTL)` = 遷移 N 回以内の Lasso 型反例がない（有界であり、活性の完全な証明ではない）。 |
| | `VIOLATION` | 1 | `init` から始まる反例トレース（ソルバのモデル。使う前に、すべての CNF 変数にちょうど1回値が割り当てられ、すべての節を満たすことを確かめるが、カーネルは検査しない）。BMC と k-帰納法のトレースは、違反する最短の深さで終わる。LTL のトレースはちょうど N 回の遷移を持ち（指定した上限。最短の Lasso とは限らない）、最後のステップは `[LOOP START]` のステップと等しい。 |
| | `SPEC ERROR` | 2 | `.xry` が不正。stderr に `[xiryu] SPEC ERROR: <メッセージ>` を1行出し、何も検証しない（`forge` では代わりに `[forge] Generated .xry is invalid: <メッセージ>`）。 |
| | `ERROR` | 2 | CaDiCaL やカーネルがない、入力ファイルを読めない、またはツールの失敗: CaDiCaL を起動できない、10/20 以外の終了コード、UTF-8 でない出力、欠けた・矛盾した・節を偽にするモデルでの SAT、証明ファイルのない UNSAT。カーネルを起動できない、シグナルで終了した、想定外の終了コード。stderr に `[xiryu] ERROR: <メッセージ>` を1行出し、`Result:` 行は出さない。`forge` は、要求ファイルを読めない、`-o` のファイルに書けない、`--llm-cmd` が空または分割できない、LLM コマンドが見つからない・失敗した・UTF-8 でない出力を返した（stdout と stderr のどちらでも）場合も同じ行を出す。 |
| | `INCONCLUSIVE` | 3 | k-帰納法のみ。`init` から `steps` 回以内の違反はない（カーネル検証済み）が、帰納ステップが失敗した。表示されるトレースは帰納法の反例（CTI）で、Step 0 は到達不能な状態かもしれない。その状態を除く補助の `forbid` 不変条件を足すか、`steps` を増やす。 |
| | `VACUOUS` | 3 | `init` と `rule` の制約が矛盾している（Step 0 での UNSAT をカーネルが検証済み）。このため VERIFIED は無意味になる。 |
| | `REJECTED` | 4 | ソルバの UNSAT 証明書（検証フェーズまたは矛盾チェック）を `xiryu-kernel` が拒否した: 証明が UNSAT を示さない、または証明や CNF を構文解析できない（カーネルの終了コード 1 または 2）。どちらの結論も出ない。 |
| `meta` | `[meta] ...` の各行 | 0 / 1 / 2 | 0: 元の仕様が VERIFIED で、すべてのミュータントが `VIOLATION`（`PASS (caught)`）。1: 元の仕様が VERIFIED でない（`FAIL`）、またはミュータントが VERIFIED のまま（`WARN`）か `UNDECIDED`（INCONCLUSIVE / VACUOUS / REJECTED / SPEC ERROR。検出扱いにしない）。2: SPEC ERROR / ERROR。 |
| `prove` | `VERIFIED` | 0 | すべての `(def ...)` が `xiryu-tt` で型検査に通った。 |
| | `REJECTED` | 1 | 型検査に通らない def がある、またはファイルを構文解析できない（`prove` では REJECTED が通常の否定の答えなので 1）。 |
| | `ERROR` | 2 | `xiryu-tt` がない、ファイルを読めない、または `xiryu-tt` がシグナルで終了した・0 と 1 以外の終了コードで終わった。 |

コマンドライン引数の誤り（argparse）も終了コード 2 です。

入力ファイルはちょうど1回だけ読み、結果はその読んだバイト列についてのものです。`check`、`meta`、`prove` はパイプでも動きます（`... | python3 xiryu.py prove /dev/stdin`）。`meta` は同じスナップショットを検証し、そこからミュータントを作ります。`prove` は読んだバイト列の読み取り専用コピーを `xiryu-tt` に渡します。UNSAT の主張ごとに、ランナーはメモリ上に保持したコンパイル済み CNF のバイト列をカーネルの標準入力に渡します（`xiryu-kernel - proof.drat`）。渡すのは、そのバイナリが `--protocol` の問い合わせに正しく答えた後だけです（パスしか受け付けない旧カーネルは、代わりに `-` という名前のファイルを開いてしまいます）。式としてファイルを開き直すことはないので、ソルバの入力ファイルや他のファイルを書き換えても検証対象は変わりません。DRAT 証明は、ソルバの終了後にカーネルが読むファイルのままです。証明はもともと信頼しない入力で、書き換えられても拒否されるだけで、充足可能な CNF が通ることはありません。残る信頼の前提は次のとおりです。`xiryu-kernel/target/debug/` のカーネルと、CNF をコンパイルして渡す Python のランナーが改ざんされていないこと（CaDiCaL は同じユーザーで動き、隔離していません）。また `.xry` から CNF への変換（Python、信頼しない層）は検証されず、カーネルが受理した証明が示すのは「この CNF が UNSAT」であることだけです。`forge` は生成した仕様を、検証したテキストそのものの UTF-8 バイト列として `-o` に書きます。

### 3. テストの実行

テストは Python 標準ライブラリ（`unittest`）だけを使います。先にカーネルをビルドしてから、リポジトリのルートで実行します。

```bash
python3 -m unittest discover -s tests -v
```

CaDiCaL が `XIRYU_CADICAL` と `PATH` のどちらからも見つからない場合、CaDiCaL を使うテストはメッセージ付きでスキップされます。`cargo build` 前は、カーネルを使うテストがスキップされます。`forge` のテストはローカルの偽 LLM スクリプトを使い、実際の LLM は呼びません。

Rust のカーネルには、別に単体テストと CLI テストがあります（追加の依存はありません）。

```bash
cd xiryu-kernel
cargo test
```

`cargo test` のうち CaDiCaL との往復テストは、CaDiCaL が見つからなければ `SKIP:` のメッセージを出してスキップされます。`XIRYU_REQUIRE_CADICAL=1` を設定すると、スキップせず失敗にします。

---

## xiryu 自身の検証（Chain of Trust）

1. **アーキテクチャの自己検証:** `python3 xiryu.py check examples/self_verify/xiryu_arch.xry`（VERIFIED UP TO 2 STEPS。信頼の連鎖を抽象化したモデルで、`meta` はすべての `rule`/`trans` 行の欠損を検出する）
2. **RUP 検査の中核の有界検査（Kani）:** `cd xiryu-kernel && cargo kani`
   （Kani 0.68.0 / CBMC 6.11.0 で実行。導入は `cargo install --locked kani-verifier && cargo kani setup`）。
   3つのハーネスが検査するのは `is_rup`（証明の1ステップを単位伝播で確かめる関数）だけで、範囲も小さく限っています。
   * `prove_is_rup_safety_and_bounded_soundness`: 変数3個、2リテラルの節2個、2リテラルの目標節。
     `is_rup` が受理したら、節をすべて満たすどの割り当てでも目標節が成り立つ。
   * `prove_is_rup_sound_3v_3c_2l`: 同じ性質を、変数3個、2リテラル以下の節3個、2リテラル以下の目標節で確かめる。
   * `prove_is_rup_no_panic_arbitrary_literals`: 変数3個で、リテラルは任意の `i32`（0 と `i32::MIN` を含む）。
     パニックや範囲外アクセスが起きず、範囲外のリテラルを含む目標節は受理されない。

   Kani は、これらのハーネスが通るコードでのパニックと算術オーバーフローも検査します。`verify()`（追加・削除のループ）、
   CNF/DRAT のパーサ、`main`、`xiryu-tt` は**対象外**で、これらはテスト（`cargo test`）だけで確かめています。
   メモリ: 何も付けない `cargo kani` はハーネスを1つずつ実行します。そのまま使ってください（`-j` を付けない）。
   並列に実行したときは最大で約82 GBのメモリを使いました。1つずつの実行は、仮想メモリ25 GBの制限の下で約3分でした。
3. **健全性の数学的証明（Lean 4 / sorry なし）:** `cd xiryu-proof && lean XiryuSoundness.lean`
   （ツールチェーンは `xiryu-proof/lean-toolchain` で `leanprover/lean4:v4.36.0` に固定。elan を使う場合は、固定が効くようにこのディレクトリで実行する）。
   証明しているのは、抽象的な DRAT/RUP チェッカの健全性（正しい証明があれば CNF は UNSAT）と、実装レベルのアルゴリズムを
   Lean で書いたモデルの健全性です。CNF/DRAT のパーサと `.xry` コンパイラは対象外で、Lean のモデルと Rust のコードの対応は
   形式化されていません（[`xiryu-proof/MODEL_GAP.md`](xiryu-proof/MODEL_GAP.md) を参照）。

`xiryu-kernel` は DRAT 証明を RUP ステップだけで検査し、RAT ステップには対応していません。これは完全性の制約（RAT が必要な正しい証明は
`REJECTED` になる）であり、健全性には影響しません。テストスイートでは、xiryu の CNF に対する CaDiCaL の証明はすべて受理されています。

---

## AIエージェントからの利用

`skills/xiryu/` に Claude Code 等の AI エージェント向けスキル定義（`SKILL.md` とリファレンス）を同梱しています。`.claude/skills/xiryu` へ配置するだけで、AIエージェントが自律的に要件定義の形式検証や定理証明を実行できます。

---

## ライセンス

[Apache License, Version 2.0](LICENSE) の下で提供します。
