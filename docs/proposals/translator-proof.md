# approval_flow 翻訳器の全入力での正しさを Lean で証明する設計案

- **作成日**: 2026-12-06
- **対象**: `main` `04804bd`（`domains/approval_flow/`、`xiryu-forge/domain_engine.py`、`xiryu-forge/domain_tv.py`、`xiryu-proof/`）
- **関連文書**: [translator-assurance.md](translator-assurance.md)（前回の提案。案 1 として `xiryu-tt` での証明を不採用にした）、[domain-dsl.en.md](../domain-dsl.en.md) §3.1、[approval_flow/spec.md](../../domains/approval_flow/spec.md)、[MODEL_GAP.md](../../xiryu-proof/MODEL_GAP.md)
- **性質**: 設計案。実装も小実験もしていない（この環境に Lean が入っていない。§7）

表記: 無印は、本案を書く際にファイルを読んで確かめたこと。`[R]` は推論（根拠と外れる条件を添える）。`[U]` は未確認。

---

## 1. 目的と、今の保証との差

**目的**: 「`.aflow` のどの入力でも、翻訳結果の `.xry` の BMC 判定と最短違反深さが、`.aflow` の意味どおりの判定と一致する」を、入力ごとの検査ではなく、1 回の証明で示す。

今の保証は、前回の提案で想定していたより強い。この差を先に書いておく。

- **入力ごとの照合はすでにある。** `check --domain` は各入力について、translator の `.xry` と `reference.py` の `semantics()` が 1 ステップで同値であることを SAT + DRAT で証明している（`domain_tv.py`、domain-dsl.en.md §3.1）。予算内なら、明示状態探索（`evaluate()`）の判定とも照合する。つまり、translator の不具合のうち、`semantics()` と同じ向きに誤らないものは、関門の標本の外にある入力でも捕まる。
- **残っている弱点は「2 つの読み方が同じように誤ること」。** translator（802 行）と `reference.py`（1491 行。`semantics()` と `evaluate()` を含む）は、どちらも AI が `spec.md` の自然言語を読んで書いた Python である。両方が同じ読み違いをすると、どの検査も通る（spec.md「Guarantee Scope」の最終文、domain-dsl.en.md §3.1「What TV does not cover」）。参照探索が予算を超えたときの判定（`Assurance: translator+semantics`）は、この 2 つの一致だけに頼る。

**証明で変わること**: 照合の相手が「1491 行の Python で書かれた、もう 1 つの読み方」から「短い形式的な定義（Lean）と、機械で検査された証明」に変わる。

**証明でも変わらないこと**: その形式的な定義が `spec.md` と人の意図どおりかどうかは、証明では示せない。読み違いの危険は消えず、**人が読んで確かめられる短い定義 1 か所に集まる**。これが本案の効果の上限である。

## 2. 証明の形

### 2.1 定理（Lean 4 の擬似コード。コンパイルしていない）

```lean
-- Aflow.lean : .aflow の意味（信頼する。人が読む）
structure Spec  -- states, initial, roles, users, records, flags, counters, assume, deny, transitions, 性質, horizon
def Spec.WF     (p : Spec) : Prop               -- spec.md の制約（上限・名前の重複・set/clear の同時指定の禁止など）
def Spec.Init   (p : Spec) : St p → Prop
def Spec.Assume (p : Spec) : St p → Prop
def Spec.Step   (p : Spec) : St p → St p → Prop -- ある (transition, user) が有効で、その効果を適用する
def Spec.Bad    (p : Spec) : St p → Prop        -- forbid_state / forbid_flag / require_before / separate の和
def Spec.ViolAt (p : Spec) (d : Nat) : Prop     -- 深さ d の経路で、全状態が Assume を満たし、最後が Bad

-- Xry.lean : .xry（mode bmc）の意味（信頼する。bmc_compiler と突き合わせる。§5）
-- Translate.lean : 翻訳（信頼しない。証明で縛る）
def translate : Spec → Xry.Spec

-- Correct.lean
theorem translate_correct (p : Spec) (h : p.WF) :
    (translate p).steps = p.horizon ∧
    ∀ d, d ≤ p.horizon → ((translate p).ViolAt d ↔ p.ViolAt d)
```

すべての深さ `d` で同値なので、判定（VERIFIED / VIOLATION / VACUOUS）と最短違反深さはどちらも一致する。VACUOUS は、初期状態が `assume` と矛盾する場合である。これは `d = 0` の場合として扱う。

### 2.2 帰納法の使い方（2 種類）

1. **構文についての帰納法（1 ステップの同値）**
   - 状態の対応 `enc : St p → Xry.Val (translate p)` を定め、全単射であることを示す。flag は bool、counter は int、state と record は enum に対応する。
   - 補題を構文の要素ごとに立てる。
     - guard: 原子の並び（`and` の連言）についての帰納法で、`Xry.eval (enc s) (trGuard g) = Aflow.eval s g` を示す。原子は flag、counter の比較、record の比較、`has_role`、`actor ==/!=`。
     - 効果: 節の並び（`set`/`clear`/`inc`/`reset`/`record`/`clear_record`）についての帰納法で示す。変更しない変数は値を保つ（frame）ことも含める。
     - action: deny、user ごとの展開、`inc` の上限による無効化をまとめて、`Xry.ActStep a ↔ Aflow.TransStep t u` を示す。
   - 合わせて `Xry.Step (enc s) (enc s') ↔ Aflow.Step s s'` を示す。Init、Assume、Bad も同じ形で示す。
2. **経路の長さについての帰納法（多ステップ）**
   - 1 の対応から、長さ `d` の経路どうしが `enc` で 1 対 1 に対応することを、`d` についての帰納法で示す。
   - これは、domain-dsl.en.md §3.1 の「1 ステップの同値とホライズンが等しければ、BMC の判定も最短違反深さも一致する」という議論を、定理として書いたものである。

今の TV は、1 を入力ごとに SAT で確かめている。本案は 1 を全入力について 1 回だけ証明し、2 も証明に含める。

### 2.3 名前の扱い

`.xry` の名前（`flg_<f>`、`act_<len(t)>_<t>__<u>` など）は、`Xry.Spec` を構造化された構文木にして、定理の外に出す。テキストに出力する部分で「名前が衝突しない」ことを別の補題にする。spec.md は単射であることを主張している（`provably injective over (t, u)`）。`[R]` 文字列についての証明は、自動化が効きにくい。定理の本体に入れると、行数が大きく増えると見込む。外れる条件: Lean core の `String` の補題で、すぐに閉じる場合。

## 3. 構成と、何を信頼するか

| 部品 | 置き場所（案） | 信頼 | 確かめ方 |
|---|---|---|---|
| Lean のカーネル | toolchain `v4.36.0`（`xiryu-proof/lean-toolchain` と同じ） | 信頼する | 既存の `XiryuSoundness.lean` と同じ扱い |
| `Aflow.lean`（意味の定義） | `domains/approval_flow/proof/` | **信頼する。本案で最も重要** | 人が `spec.md` と読み比べる。Lean で書いた評価器を、`reference.py` の `evaluate()` と関門の標本で突き合わせる（§4） |
| `Xry.lean`（`.xry` の意味） | `xiryu-proof/` か共通の場所 | 信頼する | `bmc_compiler` と差分テストで比べる。既存の `tests/differential/` の生成器を使い回す（§5） |
| 定理の文 | `Correct.lean` の先頭 | 信頼する | 人が読む。`sorry` を禁止し、公理を `propext`/`Quot.sound`/`Classical.choice` に限る。`XiryuSoundness.lean` の `#assert_std_axioms` と同じ検査をする |
| `Translate.lean` と証明 | 同上 | 信頼しない（AI が書いてよい） | Lean のカーネルが検査する |
| 構文解析器（`.aflow` → `Spec`） | 同上 | 証明しない | 今の TV（独立した構文解析器を持つ `semantics()` との照合）を残す。正規形に出力し直して入力と比べる往復検査も足す（§6 P5） |
| Lean のコンパイラ（実行用のコード生成） | toolchain | 信頼する（`[R]` 検証されていない） | 今の TV と参照探索が、実行結果を入力ごとに照合し続ける |

xiryu の方針（信頼しない生成側と、小さな信頼核）に合う。証明は AI が書いてよく、カーネルが検査する。人が読むのは `Aflow.lean`、`Xry.lean`、定理の文だけでよい。`[U]` この 3 つの行数は試作で測る（§6 P0）。

## 4. xiryu への組み込み

- **`domain.json` で宣言する**（案）: `"translator_proof": {"lean_root": "proof/", "theorem": "translate_correct", "exe": "aflow-translate"}`。宣言したドメインでは、Lean から作った実行ファイルが translator.py の代わりに `.xry` を出す。
- **関門に足す検査**（HMAC cache の鍵に、Lean のソースと toolchain を含める）:
  1. `lake build` が通る。
  2. `sorry` がない。公理が標準の 3 つだけ。
  3. 定理の文が、宣言どおりのハッシュと一致する（定理をこっそり弱めることを防ぐ）。
  4. Lean の評価器と `reference.py` の `evaluate()` が、関門の全標本で判定と深さを一致させる。これで `Aflow.lean` の読み違いを、もう 1 つの読み方との不一致として捕まえる。
- **関門で不要になるもの**: translator の故障注入（`faults.py` のうち translator 向けのもの）と、translator と reference の標本照合のうち translator の不具合を探す役割。証明が代わりを務める。`SEMANTIC_MUTANTS` による標本の十分性の検査は残す。これは 4 の照合の強さを保つためである。
- **仕様ごとの照合**: TV と参照探索は残す。どちらも安い（同梱例で TV は 1 件 0.01〜0.04 秒。§3.1 の実測）。構文解析器と Lean のコンパイラは証明の外にあるので、これらの照合で補う。
- **Assurance の表示**（案）: 参照探索が予算を超えたとき、今は `translator+semantics`（2 実装の一致）と出す。証明があるドメインでは `translator-proved (Aflow.lean)` と出す。判定の根拠が「`Aflow.lean` が正しいこと」に移ったことを、表示で明示する。

## 5. 証明しても残るもの

1. **`Aflow.lean` 自体の読み違い。** 上で書いたとおり、証明では防げない。`evaluate()` との照合で捕まるのは、2 つの読み方が食い違う場合だけである。
2. **`Xry.lean` と `bmc_compiler` のずれ。** `XiryuSoundness.lean` と Rust の kernel の関係（MODEL_GAP.md）と同じ型の隙間である。差分テストは標本による検査にとどまる。
3. **構文解析器。** 例: 複数項目の `clear` の 2 番目を落とすような誤りは、`Spec` に入る前に起きる。往復検査と今の TV で補うが、証明はされない。
4. **Lean のコンパイラと実行時。** 証明の対象は Lean の定義で、実際に動くのはコンパイルされたコードである。
5. **`bmc_compiler` 以降**（`.xry` → CNF → CaDiCaL → `xiryu-kernel`）。今と変わらない。
6. **意図的な悪意**（ドメインのコードをサンドボックスなしで実行すること）。今と変わらない。

## 6. 段階的な導入と止める条件

| 段階 | 内容 | 進む条件 / 止める条件 |
|---|---|---|
| **P0 試作**（要承認: Lean toolchain の取得はネットワークからのダウンロード） | 部分言語（states、flags、guard の flag 原子、`set`/`clear`。user、counter、record なし）で、§2.1 の定理を `sorry` なしで最後まで証明する。行数と検査時間を測る | 進む: 部分言語で定理が閉じ、構文 1 要素あたりの補題の行数の見込みが立つ。**止める**: frame の補題や経路の帰納法が core の自動化（`simp`/`omega`/`decide`）で閉じず、行数の見込みが立たない |
| **P1 意味の定義** | `Aflow.lean` を全言語に広げ、Lean の評価器を作る。関門の標本で `evaluate()` と比べる。人が `spec.md` と読み比べる | 進む: 全標本で一致し、人の確認が済む。不一致が出たら、どちらの読み方が正しいかを人が決める（ここで見つかる読み違いは、証明がなくても価値がある） |
| **P2 翻訳と証明** | `Translate.lean` と全言語での証明。実行ファイルを作り、標本で translator.py の出力と TV で比べる | 進む: 定理が閉じ、TV が全標本で通る |
| **P3 `.xry` の意味の照合** | `Xry.lean` の評価器と `bmc_compiler` を、`tests/differential/` の生成器で比べる | 進む: 不一致 0 件。故障注入で、照合が効いていることを校正する |
| **P4 組み込み** | §4 の `domain.json`、関門、Assurance の表示、文書 | 進む: 全テストが通り、同梱 70 仕様の判定が今と一致する |
| **P5 構文解析器** | 正規形の出力と往復検査。余力があれば、構文解析器の証明 | 任意 |

P1 の照合だけでも、`spec.md` の読み違いを見つけられる。P2 以降が止まっても、P1 の成果は残る。

## 7. 未確認 `[U]` と推論 `[R]`

- `[U]` **規模**。`Aflow.lean` と `Xry.lean` と定理の文で数百行、証明全体で数千行という見込み。根拠は弱く、比べられる実例は `XiryuSoundness.lean`（496 行、DRAT 検査器の健全性）しかない。P0 で測る。外れる条件: 自動化が効いて大きく減る場合と、user ごとの展開や名前の単射性で大きく増える場合。
- `[U]` **Lean がこの環境で動くか**。`lean`、`lake`、`elan` はどれも PATH にない（`which` で確認）。P0 にはダウンロードが要る。
- `[R]` **Mathlib を使わず core だけで書ける**。根拠: 既存の `XiryuSoundness.lean` が core だけで書かれている（ファイル先頭の注記）。`omega` と `decide` は core にあると認識している（`[U]` この版では確かめていない）。外れる条件: 有限写像や `Fin` の補題が core に足りない場合。そのときは自前で書くか、依存を増やすかを判断する。
- `[R]` **ドメインごとに証明が要る**。根拠: `translate` と `Aflow.lean` はドメインに固有である。共通にできるのは `Xry.lean` と、frame や one-hot の補題である。今後ドメインが増えるなら、共通の中間表現（有限の変数に対する guarded command）から `.xry` への変換を 1 回だけ証明し、各ドメインはその中間表現への翻訳だけを証明する形に分けられる。まず approval_flow で作り、共通部分は後から切り出す。
- `[R]` **補助の状態変数を持つドメインにも広げられる**。今の TV は、補助の状態変数（例: `edge_trigger` の監視ビット）があると「適用不可」になる。証明なら、全単射の代わりに模倣関係（simulation）を置けば扱える。根拠: §2.2 の `enc` を関係に一般化するだけで、経路の帰納法の形は変わらない。外れる条件: 補助変数の更新が `.aflow` の状態から一意に決まらない場合。

## 8. 採らなかった案

- **`xiryu-tt` で証明する**: 前回の提案の案 1 と同じ理由で採らない。帰納型、パターンマッチ、抽出がなく、信頼核を大きく広げることになる。
- **Coq / Isabelle / Dafny / F\***: できるが、リポジトリはすでに Lean 4 を固定して使っている。Lean にすれば、信頼する証明系を 1 つに保てる。
- **TV を残して証明はしない**（現状維持）: 費用は最小である。読み違いの危険は 2 つの Python 実装の一致に頼ったまま残る。P1 の「Lean で意味を書き、`evaluate()` と照合する」部分だけを先にやる、という中間案もある。
