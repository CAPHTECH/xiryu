# ドメイン DSL 翻訳器の正しさ保証に関する設計提案

- **作成日**: 2026-12-05
- **対象リポジトリ / HEAD**: `/home/rizumita/workspace/xiryu-domain-dsl` (branch `feature/domain-dsl`, `HEAD 9fc14b8`)
- **関連文書**: [domain-dsl.en.md](../domain-dsl.en.md), [dsl-reference.en.md](../dsl-reference.en.md), [domain_engine.py](../../xiryu-forge/domain_engine.py), [approval_flow/spec.md](../../domains/approval_flow/spec.md)
- **性質**: 設計提案および実現性小実験の報告（本実装・核の変更なし）

### 表記ルール（事実・推論・未確認の分離）
本提案では、確度を明確にするため以下を厳密に区別する。
- **無印（事実）**: 本作業中にリポジトリのファイル読解またはコマンド実行で直接確認した内容。
- **`[R]`（推論）**: 確認済みコード・実測値からの論理的推論。末尾または近傍に「根拠」と「外れる条件」を明記する。
- **`[U]`（未確認）**: 本提案作成時点でコード実装・大規模測定を行っていない見積もりや未検証事項。末尾または近傍に「根拠」と「外れる条件」を明記する。

---

## 1. 背景と問題構造の整理

### 1.1 現行防御（`HEAD 9fc14b8`）と信頼境界
現在の `xiryu` ドメイン DSL パイプラインは、信頼しない AI 生成コード（`domains/<name>/` 配下の `translator.py`, `reference.py`, `generator.py`, `faults.py`）と極小の信頼核（`xiryu-kernel`: 626 行, `xiryu-tt`: 882 行）の間に次の 3 層防御を置いている:

1. **受け入れ関門 (`domain_engine.py` のライブ実行)**: 同梱 15 例 + 固定/新規シード生成プログラムに対する `reference.py` との差分一致、59 種の `SEMANTIC_MUTANTS` によるコーパス十分性（各 `>= 3` 件）、18 種の `faults.py` 故障検出、`check_independence`（AST/正規表現重複の発見的検査）。
2. **仕様ごとの 2 重照合 (`domain_engine.py` §3)**: すべてのユーザ入力に対し、`translator.py -> .xry -> bmc_compiler -> CaDiCaL -> xiryu-kernel`（Verdict A）と、別子プロセス（既定 60s / 2048 MiB）の `reference.py` 明示状態 BFS（Verdict B）を突き合わせ、判定および `VIOLATION` 時の最短違反ステップが一致したときだけ結果を出力する。
3. **非判定終了の強制**: 信頼しないモジュールの例外・`SystemExit`・予算超過・不一致をすべて判定以外の終了コード（2/3）へ落とす（ただしローカル非サンドボックス実行における意図的な悪意コード・`os._exit`・メモリ上エンジン改ざんは対象外）。

### 1.2 現行方式で見つかった 3 つのギャップ
レビューと実測により、次の 3 つの構造的限界が確認されている:

```
  [人間の意図] ──(Gap A: 意図と定義のずれ)──> [spec.md / 形式定義]
                                                   │
                 ┌─────────(Gap B: 共通の誤読)─────┴─────┐
                 v                                       v
          [translator.py]                        [reference.py (BFS)]
                 │ (Gap C1: 未列挙バグ / 状態数の壁)        │ (>60s で INCONCLUSIVE)
                 v                                       v
              [.xry IR] ──(bmc_compiler + CaDiCaL)──> [xiryu-kernel]
```

1. **Gap C1（関門のサンプリング限界と状態数の壁）**:
   - 関門は標本検査であるため、3 回のレビューで毎回「生成コーパスや `faults.py` にない構文・文脈のバグ（`horizon` 上限、`c >= 0`、`forbid_flag` 初期状態スキップ、複数項目 `clear` 等）」がすり抜けた。
   - 仕様ごとの 2 重照合で実行時バグは防げるようになった一方、明示状態 BFS は `approval_flow` の 4 状態・`16 flags`・`2×(0..10)` カウンタ・`horizon 12` の 1 仕様で 60 秒予算を超過し **`INCONCLUSIVE`（検証不能）** になった（`docs/domain-dsl.en.md` §3 実測表）。
2. **Gap B（`spec.md` の共通読み違い）**:
   - `translator.py` と `reference.py` は同一の自然言語 `spec.md` を読むため、両者が同じ誤読をすると差分照合でも必ず一致して通過する。`domain new` は 2 回の別 LLM 呼び出しで独立性を高めているが、入力の `spec.md` 自体は共有される。
3. **Gap A（意図と定義のずれ）**:
   - 実例として `require_before flag:x y` について、`spec.md` は「`x` が true になる瞬間」意図に近い表現を含みつつ、実装は両者とも「`x ∧ ¬y` が成立するすべての到達可能状態（状態不変条件）」としていた。自然言語だけでは「最初の立上りのみ検査し後続の `clear y` を許す（edge-trigger）」のか「`x` が真である限り `y` も真を要求する（state-invariant）」のかが固定されない。

---

## 2. 保証手法 6 案の設計と分析

本節では、候補となる 5 つの独立アプローチ（案 1〜5）と、それらを組み合わせた推奨アプローチ（案 6）を検討する。

### 案 1: `xiryu-tt` による翻訳器自体の正当性証明（CompCert 型）
- **構想**: `translator.py` に相当する翻訳アルゴリズムと、DSL 構文木・`.xry` 構文木・操作的意味論を `.xrytt` にエンコードし、「任意入力 $p$ に対して $\llbracket \text{translate}(p) \rrbracket_{\text{.xry}} = \llbracket p \rrbracket_{\text{DSL}}$」を `xiryu-tt` で 1 度証明する。
- **現状のリポジトリに対する技術的評価（事実）**: `xiryu-kernel/src/bin/xiryu-tt.rs`（882 行）が実装する型理論は `Type u`, `Pi`, `Lam`, `App`, `Nat`, `Zero`, `Succ`, `NatRec`, `Eq`, `Refl`, `EqRec` のみであり、一般帰納型（`List`, `String`, AST バリアント、`Option`, 有限写像）や全域再帰検査、多相データ型を持たない。また `MAX_NAT_LITERAL = 1024` のリテラル上限と非累積宇宙を持ち、深い項ではスタックオーバーフローで中断する。加えて Python 実行系で動く `translator.py` と `.xrytt` 証明対象の対応（抽出・実行橋渡し）自体が存在しない。
- **結論（採用しない理由）**: 現行 `xiryu-tt` の表現力を大幅に超えるため、実行可能な翻訳器全体の証明には `xiryu-tt.rs` へ一般帰納型・パターンマッチ・抽出器等を追加して TCB を数倍に肥大させる必要があり、「最小・ゼロ依存の核」方針と衝突する（`[R]`: `xiryu-tt.rs` の項構文定義 lines 6-20 に基づく。なお、将来的に `xiryu-tt` を大きく拡張すれば形式化自体は不可能ではないため絶対的不可能ではない）。さらに仮に証明できても、`xiryu-tt` 内に書いた DSL 意味論そのものが人間の意図・`spec.md` とずれていれば防げない（Gap A/B が残る）。

### 案 2: 検証済み小書き換え規則への制限（宣言的 DSL 定義 + 共有コンビネータ lowering）
- **構想**: AI に自由な Python コード（`translator.py` 461 行）を書かせるのをやめ、**宣言的スキーマ**（状態変数宣言・RBAC 条件・遷移ガード/代入・禁止/順序性質を約 10 種の固定コンビネータへの写像として JSON/YAML 等約 30〜50 行で記述）だけを生成させる。実際の `.xry` 生成はリポジトリが持つ単一の共有エンジン（generic combinator lowerer）が担う。
- **評価**:
  - 複数項目 `clear` の 2 番目落とし（D1）や、`forbid` に勝手に初期状態除外を混ぜる（D2）といった **Python 実装時の不注意なコーディングバグ** の余地がほぼ消える。
  - 共有パーサ＋共有 lowerer が TCB（または重要共有コード）になり、新機能のたびに共有エンジンの拡張が要る点、および「スキーマ選択ミス」（例：`require_before` に `state_invariant` ではなく `edge_trigger` を選んでしまう、`[R]`：実験 2 で確認したような補助変数追加時の `.xry` 自動フレーム干渉バグ等）は残る点が弱み。

### 案 3: 翻訳ごとの 1-step 記号的翻訳検証（Per-Instance SAT + DRAT Translation Validation）
- **構想**: 翻訳器が任意の入力 $P$ を `.xry` テキスト $Q$ へ変換した**その都度**、$Q$ を `bmc_compiler.parse_spec` で 1 ステップ AST に戻したもの（Side A）と、DSL の形式定義/参照意味論を直接 1 ステップ論理式へ展開したもの（Side B）の **状態空間全射および 1 ステップ意味等価性** を SAT（CaDiCaL）＋ DRAT（`xiryu-kernel`）で機械証明する。具体的には:
  1. **構造・全単射検査**: モード・`horizon`・宣言状態変数（`wf_state`, `flg_*`, `cnt_*`）の 1 対 1 対応と不要変数の不在を確認。
  2. **4 つの 1 ステップ証明責務（`xiryu-kernel` 変更ゼロ）**:
     - $\text{Domain}(s) \implies (\text{Init}_A(s) \leftrightarrow \text{Init}_B(s))$
     - $\text{Domain}(s) \implies (\text{Rule}_A(s) \leftrightarrow \text{Rule}_B(s))$
     - $\text{Domain}(s) \land \text{Domain}(s') \implies (\text{Trans}_A(s, s') \leftrightarrow \text{Trans}_B(s, s'))$
     - $\text{Domain}(s) \implies (\text{Bad}_A(s) \leftrightarrow \text{Bad}_B(s))$
  - 等価性の否定（$z_A \oplus z_B$）を CaDiCaL に渡し、**UNSAT（DRAT 証明書を `xiryu-kernel - <drat>` で検証）** ならば 1 ステップ意味論が全状態・全遷移について一致したことが証明される。SAT なら具体的な反例 $(s, s')$ を出して `DOMAIN MISMATCH` で拒否する。
- **重要な設計上の発見（実験 1 で実測）**:
  - $\text{Trans}_A$ を「全アクションの巨大論理和 $\bigvee_i (G_i \land E_i)$」のまま単一の CNF として比較（モノリシック CEC）すると、`16 flags + 2×(0..10) counters`（39 アクション）で `3548` 変数 / `13491` 節になり、CaDiCaL の DRAT 証明が `xiryu-kernel` で **3.0 秒タイムアウト** した。
  - 一方、アクション名対応（`act_<name>` ↔ `<name>`）とトップレベル `trans` 不在を確認したうえで **アクションごとの 1 対 1 同値証明** $\forall \tau.\ (A_\tau \leftrightarrow B_\tau)$ に分解する（命題合同律により $\bigvee_\tau A_\tau \equiv \bigvee_\tau B_\tau$ が従う）と、最大 CNF は `180` 変数 / `615` 節に縮み、42 責務すべての CaDiCaL + `xiryu-kernel` DRAT 検証が **0.365 秒** で完了した。
- **限界**:
  - 翻訳先が**補助状態変数**（例：`edge_trigger` 用の 1-bit モニタラッチ `var rb_viol` 等）を導入する場合、単純な変数 1 対 1 同値では足りずシミュレーション関係 $R(s_B, s_A)$ の誘導証明が必要になる（`[R]`: 根拠＝状態射影 $\exists a.\ R(s_B, s_A)$ が単一ステップ論理式の CNF 否定だけでは 2 量化子になるため。ただし 1-bit 決定性モニタのような決定性更新 $a' = f(s, s', a)$ かつ初期値固定であれば $(a' \leftrightarrow f)$ と到達可能不変条件の組に帰着できる場合もある `[U]`）。
  - また **Side B と `translator` が同じ `spec.md` 誤読を共有していると DRAT 付きで UNSAT が通ってしまう**（実験 1 の Honesty Check で確認済み）。

### 案 4: 参照実装の記号化（独立記号モデル検査器：独立 SAT-BMC / SMT / BDD）
- **構想**: 現在の `reference.py`（明示状態 BFS）を、別実装の記号モデル検査器（例：Python 製 Z3 呼び出し、BDD パッケージ、または完全独立の純 Python 記号 BMC + SAT ソルバ）に置き換えて、ステップ $0..\text{horizon}$ 全体を展開し Verdict と最短深さを照合する。
- **評価**:
  - 補助変数を含む意味論も含め $10^{10}$ 状態超の壁を越えられる。
  - しかし:
    1. **外部ソルバ（Z3 / BDD 等）を使う場合は TCB（実質信頼対象）が増える**（DRAT 証明書を `xiryu-kernel` でチェックしない限り「2 本が同じ間違ったソルバ結果」リスクを負う）。逆に `xiryu-kernel` を使おうとすると **第 2 の完全な記号 BMC→CNF エンコーダ** をドメインごとまたは共通で書くことになり、事実上 `bmc_compiler` を丸ごと二重実装・保守する重さになる。
    2. AI にドメインごとに「独立の正しい記号モデル検査器」を誤りなく書かせる難度は、明示 BFS を書かせるより大幅に高い（`[R]`: 根拠＝Tseitin 変換・フレーム条件・整数符号化・時間展開の同時実装は `bmc_compiler.py` 自体が 1630 行あること、および `tests/differential/` が 35 種の故障で校正せざるを得なかったことから明らか。外れる条件＝小規模で単純な bool/enum のみの DSL なら独立純 Python BMC も数十行で書ける可能性）。
    3. 独立記号実装であっても **`spec.md` の共通読み違い（Gap B）と意図とのずれ（Gap A）には無力**。

### 案 5: 2 本を超える多重実装（3+ N-Version）＋人手コードレビュー
- **構想**: `translator.py` と `reference.py` に加え第 3 の実装（例：別プロンプト・別モデル生成の参照実装）を追加し、さらに人手でコードや `spec.md` をレビューする。
- **評価**:
  - Knight & Leveson の研究でも知られている通り、同一仕様書・類似知識背景から独立に書かれた N-Version プログラムには**相関故障（共通の誤読・境界条件落とし）**が残り（`[R]`/`[U]`: 根拠＝すでに `approval_flow` で `translator.py` と `reference.py` が別セッションで生成されたにもかかわらず `require_before flag` の解釈を揃って誤った実例があるため。外れる条件＝仕様自体を別人が別の表現形式で書いて渡す場合は相関が減る）、実装・保守・LLM 生成コストが 1.5〜2 倍に増えるだけで状態数の壁（明示 BFS なら >60s）も解消しない。

### 案 6（推奨・複合案）: 「宣言的最小意味定義 ＋ 1-step SAT/DRAT 翻訳検証（TV）＋ 境界意味確認プローブ」
3 つのギャップ（Gap A・B・C1）には性質の異なる原因があるため、単一の銀の弾丸ではなく役割分担した 3 部品を最小構成で組み合わせる:

1. **宣言的最小意味定義（Single Formal Definition — Gap B の低減 + 自由 Python 削減）**:
   - 人間が 2 分で精読できる **約 30〜50 行の形式スキーマ**（状態宣言、RBAC 規則、遷移節の意味、性質パターンと意味モード選択値）をドメインの唯一の正（Single Source of Truth）とする。自然言語 `spec.md` は解説に格下げし、AI が自然言語から自由実装して読み違える余地を構造的に断つ。
   - 典型ドメインは共有の **宣言的コンビネータ基盤（案 2）** から `.xry` を生成し、どうしても表現力が足りない例外ドメインのみ従来通りカスタム `translator.py` を許す。
2. **仕様ごとの 1-step SAT/DRAT 翻訳検証（案 3 — Gap C1 の大幅な低減 + 状態数の壁突破 + 核無変更）**:
   - すべてのドメイン実行（共有コンビネータ lowerer にもカスタム `translator.py` にも統一適用）で、その入力 $P$ から生成された `.xry` の `Init` / `Rule` / `Trans`（アクション分解） / `Bad` が **宣言的形式定義の 1 ステップ論理式と全状態で同値** であることを、別コードの 1 ステップ CNF エンコーダ + CaDiCaL + **`xiryu-kernel`（DRAT 検証・無変更）** で証明する。
   - **重要設計ポイント**: `.xry` 側（Side A）を既存の `bmc_compiler.py` で多ステップ展開・証明する流れは一切変えず、**1 ステップ同値（TV）の検証対象は「翻訳器の `.xry` 出力が DSL 形式定義の 1 ステップ意味と等しいこと」だけ** に絞る。これにより `xiryu-kernel` を 1 行も変えず、明示 BFS で 60 秒超えていた `16 flags + 2×0..10 counters`（および `4×0..10 counters`）でも 1 秒未満で機械検証できる。
   - 小〜中規模仕様（予算内）に対しては、既存の明示 BFS 照合も多ステップ動作・時間展開バグ検出の**補完**として残す（予算超過時は従来のように一律 `INCONCLUSIVE` に落とすのではなく、TV が DRAT 合格していれば `verified (1-step TV DRAT-certified; explicit BFS skipped over budget)` のように明示・区別して継続可能にする選択肢が取れる）。
3. **境界意味確認プローブ（Discriminating Semantic Probes — Gap A の可視化）**:
   - ドメイン定義・変更時に、意味の解釈が割れやすい箇所（`require_before` の `state_invariant` vs `edge_trigger`、`deny` のロール特異性、`assume` の適用ステップ、`inc` 上限の飽和 vs ブロック、初期状態からの違反可否）ごとに **2〜4 ステップの極小仕様と期待判定ペア** を生成・表示し、設計者（人間）が「この動きは `VIOLATION` か `VERIFIED` か」を確認・承認してドメインの `conformance/` に保存する。
   - 承認済みプローブはゲート実行ごとに自動検査されるため、「両方とも意図と違う意味を実装していた（Gap B/A）」を定義作成時に即座に弾ける。

---

## 3. 全 6 案の比較表

> **前提**: 現行リポジトリの `xiryu-kernel` (626 行), `xiryu-tt` (882 行), `bmc_compiler.py` (1630 行), `domain_engine.py` (1622 行) を基準とする。推定規模・コストの `[R]`/`[U]` 根拠は §6 にまとめた。

| 観点 | 案 1: `xiryu-tt` 証明 | 案 2: 宣言的規則 + 共有 lowering | 案 3: 1-step SAT/DRAT TV | 案 4: 独立記号モデル検査器 | 案 5: 3+ N-Version + レビュー | **案 6 (推奨): 宣言的定義 + 1-step TV + 境界プローブ** |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **何を保証するか** | 証明対象アルゴリズムが形式仕様に適合すること（全入力） | 固定コンビネータ組合せでのみ翻訳されること（手書きバグ抑止） | 実行した入力 $P$ について `.xry` の 1 ステップ遷移系が定義と全状態で同値（DRAT 証明付） | 多ステップ到達性を含めた Verdi/Verdict の別経路確認 | 単独実装の偶然の実装ミス低減 | **実行入力 $P$ の 1 ステップ意味忠実性 (DRAT)** ＋ **解釈分岐点の人間合意** ＋ **定型構文バグ排除** |
| **`spec.md` 読み違い (Gap B) に効くか** | ×（`xiryu-tt` 内に誤った意味論を書けば通る） | △（`spec.md` からスキーマへの写像誤りは残る） | ×（実験 1 で実証：両者が誤読共有なら DRAT 付で通過） | ×（全実装が同じ `spec.md` を読む限り同源誤読） | △（異モデルでも相関誤読は残る） | **○（低減。根絶ではない）**（短い形式スキーマへ集約して二重解釈の余地を減らし、TV で翻訳をスキーマに縛る。スキーマ自体の誤り、および `spec.md`→スキーマの誤読は残る） |
| **意図と定義のずれ (Gap A) に効くか** | × | × | × | × | △（人手レビュー次第、見落としやすい） | **○（低減。根絶ではない）**（境界プローブの具体的反例/承認で「瞬間 vs 状態」等のズレを露出。プローブしていない意味のずれは残る） |
| **信頼する部分 (TCB) の増加と小核方針** | **大増**（`xiryu-tt` に帰納型・抽出追加要 `[R]`、小核崩壊） | **増加**（共有 lowering エンジン ~300 行が事実上の TCB に近づく） | **核変更ゼロ**。ただし Side B の 1-step CNF エンコーダが検査側の非 TCB 信頼点になる | **大増**（外部ソルバ非 DRAT 時）または **重二重化**（第 2 CNF コンパイラ） | なし（比較器のみ、ただし状態数増で機能せず） | **核変更ゼロ**（`xiryu-kernel` のみ）。共有 lowering のバグも Side B 1-step TV で相互監視（**共通原因を避ける独立エンコード維持が必要**） |
| **状態数の壁を越えられるか** | ○（全入力証明） | △（ lowering は速いが現行 BFS 照合を外せば照合なしになる） | **◎**（16 flags + 4×0..10 counters で **0.91s** 実測） | **◎**（記号探索） | ×（明示探索を含む限り >60s で停止） | **◎**（TV により 16 flags + 2〜4 counters でも **0.36〜0.91s** で検証） |
| **AI が DSL ごとに作るもの・作りやすさ・誤りやすさ** | 型定義+実装+巨大証明項（現行核では実質作れない `[R]`） | **~40 行の JSON スキーマ**＋例（非常に作りやすく誤りにくい `[R]`） | Side B 用 1-step ルール生成器または共通スキーマ適用（独立パーサミスに注意） | 独立記号エンコーダ/ソルバコード（中〜高難度、誤りやすい `[R]`） | 3 本以上の独立コード（高コスト、冗長、誤りやすい） | **~40 行の宣言的スキーマ**＋境界プローブ承認（作りやすくレビュー負荷最小 `[R]`） |
| **repo 実装規模見積もり `[U]`** | 核 +2,000〜5,000 行規模の別設計レベル | 共有エンジン ~300〜450 行 + テスト ~200 行 | 共有 TV 基盤 ~350〜500 行 + ドメイン ~150 行 | ~600〜1,200 行（独立 BMC/SMT 層） | 各ドメイン +500 行 × 系統 | **計 ~650〜950 行**（プローブ ~200、TV ~350、宣言的基盤 ~300）を 3 段階導入 |
| **誤った `VERIFIED` が出うる具体的条件** | 1. 抽出時の Python↔`.xrytt` ギャップ<br>2. 形式化した意味論自体が意図と相違<br>3. 深い項による `xiryu-tt` クラッシュ（非 accept だが検証不能） | 1. 共有コンビネータ自体のバグ（例：`Action` 内フレーム無効化）<br>2. スキーマへの意味モード設定ミス（`state_invariant` vs `edge_trigger`） | 1. 1-step TV 用 Side B が `translator` と**同じ誤読**を共有<br>2. 補助変数あり DSL で TV 非適用/射影漏れ<br>3. `bmc_compiler` の多ステップ展開（ステップ `0..N`）のバグ | 1. 独立記号検査器と `translator` が同じ `spec.md` を誤読<br>2. 非 DRAT ソルバのバグ<br>3. 両者が別々のバグで偶然 `VERIFIED` 一致 | 1. 全員が同じ仕様誤読（相関故障）<br>2. 大規模仕様で明示探索が予算超過し運用側で検査をバイパスした場合 | 1. 境界プローブが見落とした**未プローブ意味論**の意図ずれ<br>2. 宣言スキーマ→Side B の論理式定義と Side A 下ろし実装で**同一の誤った意味仕様**を共有<br>3. `bmc_compiler` 側の時間展開バグ（`tests/differential/` 外の境界）<br>4. ローカル非サンドボックス環境での悪意コード実行（エンジン改ざん） |

---

## 4. 小実験の結果（コマンドと実測値）

リポジトリ内のコードを一切改変せず、`/tmp/claude-1000/s/239836389636/scratchpad/agy-assurance/` にて 2 つの実験を実施した。

### 4.1 実験 1: 単一仕様ごとの 1-step SAT/DRAT 翻訳検証 (`exp1_tv.py`)

- **目的**: `xiryu-kernel` 無変更のまま、1 ステップ $(s, s')$ の同値性証明（`Init`, `Rule`, `Trans`, `Bad`）が `16 flags + 2×0..10 counters` の大規模仕様で現実的な速度で動くか、また単体仕様上で既知/未登録バグを即座に検出できるか、そして「同じ誤読の共有」を見抜けるかを検証する。
- **検証方法**: Side A は `approval_flow/translator.py -> bmc_compiler.parse_spec -> bmc_compiler._CNFEmitter`、Side B は `exp1_tv.py` 内の独立純 Python Tseitin CNF 符号化（`IndepCNF`）から生成し、CaDiCaL (`--no-binary`) が返した UNSAT の DRAT 証明をすべて `xiryu-kernel - <proof.drat>` で機械検証した。
- **注意（追記）**: この実験の Side B は、意味の組み立てに翻訳器自身の構文解析 `aflow_translator.parse_flow_spec` を使っている。したがって構文解析（フロントエンド）のバグは Side A と Side B で共有され、この実験の TV では原理的に検出できない。下の故障検出結果はすべて lowering（`.xry` 生成）側の故障である。本実装（`xiryu-forge/domain_tv.py`、`reference.py` の `semantics()`）では Side B を `reference.py` 独自の字句解析・再帰下降構文解析から組み立て、翻訳器の構文解析に入れた故障 4 種を単一仕様で検出することを `tests/test_domain_tv.py::TVParserFaultTest` で確認している（同じ故障は、Side B に翻訳器の構文解析を使うと TV を通過することも同テストで示した）。
- **実行コマンド**:
  ```bash
  export PATH=/tmp/claude-1000/s/239836389636/scratchpad/cadical/root/usr/bin:$PATH
  python3 /tmp/claude-1000/s/239836389636/scratchpad/agy-assurance/exp1_tv.py
  ```
- **実測結果（標準出力抜粋）**:
  ```text
  === Per-action congruence TV ===
  [PASS-CHECK] ex/safe_workflow: ok=True total=20.8ms obligations=8 statuses={'UNSAT_VERIFIED'} max_cnf=(38v/100c)
  [PASS-CHECK] ex/deny_blocks_bypass: ok=True total=11.1ms obligations=6 statuses={'UNSAT_VERIFIED'} max_cnf=(13v/29c)
  [PASS-CHECK] ex/repro_D1_multi_clear: ok=True total=11.0ms obligations=6 statuses={'UNSAT_VERIFIED'} max_cnf=(22v/51c)
  [PASS-CHECK] ex/repro_D2_rb_flag_in_initial: ok=True total=9.0ms obligations=5 statuses={'UNSAT_VERIFIED'} max_cnf=(14v/27c)
  [PASS-CHECK] large/16f_2c10_4s: ok=True total=364.6ms obligations=42 statuses={'UNSAT_VERIFIED'} max_cnf=(180v/615c)
  [PASS-CHECK] large/16f_4c10_16s: ok=True total=906.2ms obligations=46 statuses={'UNSAT_VERIFIED'} max_cnf=(423v/1434c)

  === Monolithic Trans CEC check on large/16f_2c10_4s (3s timeout) ===
  [MONO-CHECK] ok=False total=3509.8ms | Init:UNSAT_VERIFIED(44v/161c,2ms,ok), Rule:UNSAT_VERIFIED(163v/500c,7ms,ok), Trans(mono):TIMEOUT(3548v/13491c,3493ms,kernel>3.0s), Bad:UNSAT_VERIFIED(47v/135c,4ms,ok)

  === Fault detection on large/16f_2c10_4s (no generator or BFS) ===
  [FAULT-CHECK] F10-deny-ignores-role: ok=False sat_count=1 first_sat=['Trans(set_f0)(1.5ms)'] total=351.0ms
  [FAULT-CHECK] F2-drop-deny-role: ok=False sat_count=1 first_sat=['Trans(bypass_r1)(1.7ms)'] total=366.3ms
  [FAULT-CHECK] D2-rb-flag-skip-initial: ok=False sat_count=1 first_sat=['Bad(1.3ms)'] total=359.1ms
  [FAULT-CHECK] D1-multi-clear-drop-last: ok=False sat_count=1 first_sat=['Trans(multi_clr)(1.7ms)'] total=356.9ms
  [FAULT-CHECK] U-ge-zero-false: ok=False sat_count=3 first_sat=['Trans(inc_c0)(2.1ms)', 'Trans(inc_c1)(2.2ms)'] total=347.2ms

  [HONESTY-CHECK] shared state_invariant: ok=True total=9.3ms
  [HONESTY-CHECK] edge_trigger vs state_invariant: ok=False Bad=SAT witness={'z_A': True, 'z_B': False, 't=0': {'wf_state': 'st_s0', 'flg_x': True, 'flg_y': False}, 't=1': {'wf_state': 'st_s0', 'flg_x': True, 'flg_y': True}}
  ```
- **実験 1 から得られた知見（事実）**:
  1. **状態数の壁の突破**: 現行の明示 BFS が >60s で `INCONCLUSIVE` になった `16 flags + 2×(0..10) counters + 4 states` でも、アクション分解型 TV は **0.365 秒**（42 責務すべて `UNSAT_VERIFIED`）、さらに大きい `16 flags + 4×(0..10) counters + 16 states` でも **0.906 秒** で完走した。
  2. **モノリシック分解の重要性**: 全 39 アクションを単一論理和 $\bigvee A_i \oplus \bigvee B_i$ で渡すと `3548` 変数 / `13491` 節の DRAT 検証で `xiryu-kernel` が 3 秒タイムアウトした。アクション名の 1 対 1 対応＋トップレベル `trans` 不在を検証してアクション単位の合同チェックへ分解することが不可欠である。
  3. **ジェネレータ不要の単体バグ検出**: 5 つの故障すべてを `large/16f_2c10_4s` 単体上で `1.3〜2.2 ms`/責務の `SAT` 反例として即座に検出できた（当然ながら、**そのユーザ仕様自体で使われていない構文** のバグはその仕様では `SAT` にならない — あくまで「その仕様に対する翻訳の正しさ」を保証する）。
  4. **誤読共有に対する限界の実証**: Side B も `state_invariant` として実装すれば `ok=True (9.3ms)` で DRAT 合格してしまう。TV 単独では Gap B/A を防げない。

### 4.2 実験 2: 宣言的最小意味定義＋境界意味確認プローブ (`exp2_declarative_probes.py`)

- **目的**: `approval_flow` の `deny` と `require_before` を約 48 行（867 bytes）の宣言的 JSON スキーマ＋汎用 lowering（約 70 行）で表し、`require_before` の 2 解釈（`state_invariant` vs `edge_trigger`）を自動で識別する 2〜3 ステップのプローブが生成・実行できるか、また実装上の罠がどこに現れるかを確かめる。
- **実行コマンド**:
  ```bash
  export PATH=/tmp/claude-1000/s/239836389636/scratchpad/cadical/root/usr/bin:$PATH
  python3 /tmp/claude-1000/s/239836389636/scratchpad/agy-assurance/exp2_declarative_probes.py
  ```
- **実測結果**:
  ```text
  DECLARATIVE_SCHEMA JSON size: 867 bytes, lines(pretty)=48

  === Discriminating Probe 1: require_before flag:x y ===
  Scenario: Step0(x=F,y=F) -[set y]-> Step1(x=F,y=T) -[set x]-> Step2(x=T,y=T) -[clear y]-> Step3(x=T,y=F)
    mode=state_invariant -> status=VIOLATION, depth=3, trace=[{'wf_state': 'st_s0', 'flg_x': False, 'flg_y': False}, {'wf_state': 'st_s0', 'flg_x': False, 'flg_y': True}, {'wf_state': 'st_s0', 'flg_x': True, 'flg_y': True}, {'wf_state': 'st_s0', 'flg_x': True, 'flg_y': False}], detail=
    mode=edge_trigger    -> status=VERIFIED, depth=None, trace=None, detail=VERIFIED UP TO 3 STEPS (BMC)

  === Discriminating Probe 2: deny <role> <transition> ===
    probe=deny_blocks_target_role          -> status=VERIFIED, detail=VERIFIED UP TO 1 STEPS (BMC)
    probe=deny_leaves_other_role_enabled   -> status=VIOLATION, detail=
  ```
- **実験 2 で偶然見つかった重要な仕様上の罠（事実）**:
  - 初回の `edge_trigger` lowering 実装では、`action` の `<effect>` 末尾に `(next.rb_viol_0 <-> (rb_viol_0 or (not flg_x and next.flg_x and not flg_y)))` を付けたところ、`bmc_compiler.py`（line 1070-1071）が「`<effect>` に `next.flg_x` が登場した」と判定して `flg_x` の自動フレーム条件 `unchanged(flg_x)` を無効化し、**Step 1 で `t1_set_y` が `flg_x` まで同時に `True` にして深さ 1 で偽の `VIOLATION` を出した**。
  - `(next.rb_viol_0 or not next.rb_viol_0)` を `action` 効果に入れて `rb_viol_0` だけを自動フレーム対象外にし、実際の更新式を `trans`（自動フレームに関与しない）へ移すことで正しく `VERIFIED UP TO 3 STEPS` になった。
  - これは **「補助状態変数を導入する拡張では lowering バグが起きやすく、境界プローブや別経路検査がないと気づきにくい」** ことの実証例でもある。

---

## 5. 推奨案の選定理由・段階的導入順序・まだ残る危険

### 5.1 推奨案（案 6）を選ぶ理由
1. **3 つのギャップすべてに別の手段が噛み合っている**: 境界プローブが Gap A（意図と定義のずれ）を人間に問い、宣言的最小定義が Gap B（`spec.md` の二重解釈）の余地を減らし、1-step SAT/DRAT TV が Gap C1（未列挙バグと状態数 $10^{10}$ 超での `INCONCLUSIVE`）を `xiryu-kernel` 無変更かつ 1 秒未満で大きく減らす。いずれも低減であり、根絶ではない（§5.3）。
2. **`xiryu` の核心哲学（極小 TCB・de Bruijn 基準）を維持できる**: `xiryu-kernel`（626 行）と `xiryu-tt`（882 行）に 1 行も手を加えず、1 ステップ同値性まで `xiryu-kernel` の DRAT 監査下に組み込める。
3. **漸進的導入が可能**: 既存の `approval_flow` や受け入れ関門・明示 BFS 照合を壊さず、フェーズごとに置き換え／上乗せできる。

### 5.2 段階的な導入順序（ロードマップ）
1. **Phase 1: 境界意味確認プローブの導入（Gap A 対策・即効性大）**
   - `domain new` 時および既存 `domains/<name>/` に `conformance/probes.json`（各構文の解釈分岐シナリオ 5〜10 件と人間の承認フラグ）を追加し、`domain check` で必須検査する。`approval_flow` の `require_before` 等、曖昧な箇所をここで確定する。
2. **Phase 2: 1-step SAT/DRAT 翻訳検証の組み込み（Gap C1 と状態数の壁突破）**
   - `domain_engine.py` に共通 1-step TV エンジンを組み込み、`check --domain` / `domain verify` で毎回の翻訳に対し `Init`/`Rule`/`Trans`(action 分解)/`Bad` の DRAT 証明を取得する。
   - 小〜中規模仕様（例：60s 予算内）は既存 BFS 照合も併用しつつ、**BFS 予算超過時は即 `INCONCLUSIVE` に落とす代わりに「1-step TV DRAT 検証済み（多ステップ明示照合は予算外のため省略）」として明示的に進めるモード** を導入できる（`[R]`: 根拠＝`16f_2c10_4s` で TV は 0.365s・BFS は >60s だったため。外れる条件＝補助状態変数を使って 1-step TV が使えない DSL）。
3. **Phase 3: 宣言的スキーマ＋共有コンビネータ lowering（Gap B 対策）**
   - 定型ドメイン（有限状態 + bool フラグ + 有界整数 + RBAC + 安全性質）については、`domain new` が自由 Python `translator.py` ではなく **30〜50 行の宣言的スキーマ** を生成し、共有 lowerer + 共有 Side B 1-step エンコーダ（lowerer とは独立コード）で処理・検証する。カスタム Python が本当に必要なドメインだけ例外許可とし、必ず Phase 2 の TV を通す。
4. **Phase 4（将来検討）**:
   - 補助状態変数（`edge_trigger` ラッチ、`ltl`/`ltl_complete` 向け LTL 変数等）を TV で扱うための決定性モニタ更新検証、およびローカル実行のサンドボックス隔離（コンテナ / seccomp 等）。

### 5.3 まだ残る危険（本設計でも保証しないこと）
1. **多ステップ展開・コアコンパイラ (`bmc_compiler.py`) のバグ**: 1-step TV は「翻訳後の `.xry` の 1 ステップ定義が DSL 定義と同値」を保証するだけで、`bmc_compiler.py` が `.xry` の `steps N` を全ステップへ正しく展開しているかまでは検査しない。この層は引き続き `tests/differential/`（10,000 件差分テスト＋ 35 故障校正）と小規模仕様での BFS 併用に依存する。
2. **補助状態変数を使う DSL への適用制約**: `edge_trigger` のモニタビットのように `.xry` 側だけに追加状態変数が入ると、単純な状態変数 1 対 1 対応の 1-step TV はそのまま適用できない（シミュレーション関係またはモニタ更新式の別途検証が必要）。
3. **共通設計ミス（定義テーブル＝Side B エンコーダのバグ）**: 宣言的スキーマを直接 1 ステップ CNF に落とす Side B 実装と共有 lowerer の両方を同じ作者が同時に書くと、案 6 でも共通のバグが混入しうる。**Side B エンコーダ（1 ステップ論理式構築）は必ず lowering コード（`.xry` テキスト生成）とは独立に実装し、`faults.py` や差分校正テストを通し続ける** 運用が必須である。
4. **境界プローブの網羅漏れと入力仕様の `assume` 誤用**: 人間が確認しない境界エッジケースにおける意図のずれ、および `.aflow` 仕様自体の誤った `assume` による偽 `VERIFIED`（[approval_flow/spec.md §Semantics](../../domains/approval_flow/spec.md)）は原理的に防げない。
5. **非サンドボックス実行環境での悪意あるドメインコード**: 提案のどの案（案 1 を除く）も Python をローカル実行する限り、`os._exit(0)` やエンジン改ざんといった悪意ある攻撃者モデルには耐えない。

---

## 6. 推論 `[R]`・未確認 `[U]` の一覧と根拠・外れる条件

| 種別 | 項目 | 根拠 | 外れる条件 |
| :--- | :--- | :--- | :--- |
| `[R]` | **案 1 (`xiryu-tt`) には大規模な核拡張が必要であり小核方針に反する** | `xiryu-tt.rs` lines 6-20 を直接読解し、`Type/Pi/Lam/App/Nat/NatRec/Eq/Refl/EqRec` のみ・一般帰納型なし・`MAX_NAT_LITERAL=1024`（line 34）を確認したため。 | ドメイン言語構文・`.xry` をすべて `Nat` ゲーデル数に符号化し極めて単純な固定ビット翻訳のみ扱う場合（ただし証明と項目数は爆発する）。 |
| `[R]` | **案 2 / 案 6 の宣言的スキーマ（~40 行）は自由 Python より AI が生成しやすく誤りにくい** | 実験 2 で `approval_flow` コア部分集合が 48 行・867 bytes の JSON で表現できた一方、手書き `translator.py` は 461 行あり過去 3 回にわたりスライスミス等の実装バグが入った実績があるため。 | 表現したいドメインが汎用コンビネータに収まらない複雑な演算・独自データ構造を要求する場合。 |
| `[R]` | **案 4（独立記号モデル検査器）のドメインごと AI 生成は誤りやすい** | `bmc_compiler.py`（1630 行）自体がフレーム条件・Tseitin 否定・整数直積等で `tests/differential/` により 35 個のバグ検出校正を必要とした歴史に基づく。 | LLM が独自実装せず既存 SMT（Z3 等）呼び出しラッパのみ書く場合（ただしこの場合はソルバが TCB に入る）。 |
| `[R]` | **案 5（3+ 多重実装）だけでは相関誤読が残り状態数の壁も越えない** | 実際に `approval_flow` で `translator.py` と `reference.py` を別セッションで書いても `require_before flag` の誤読が一致した事実、および明示 BFS が `16f+2c10` で >60s になった実測に基づく。 | 各実装が完全に異なる人間/仕様記述（別表現形式）を入力とし、かつ全実装を記号化する場合。 |
| `[U]` | **§3 比較表の実装規模見積もり（案 1: +2000〜5000 行、案 2: 300〜450 行、案 3: 350〜500 行、案 4: 600〜1200 行、案 6: 計 650〜950 行）** | 既存コード規模（`domain_engine.py` 1622 行、`bmc_compiler.py` 1630 行）およびスクラッチ実験コード規模（`exp1_tv.py` 全体 513 行／ベンチマーク除く TV 本体約 360 行、`exp2_declarative_probes.py` 全体 191 行）からの概算。 | `ltl` / `induction` モード対応・複雑な算術式・一般の補助変数シミュレーション関係まで初版に含める場合、見積もりを大きく超える。 |
| `[U]` | **将来の拡張ドメインにおける `1-step TV` の実行時間** | 実験 1 では `approval_flow`（最大 `16 states, 16 flags, 4×0..10 counters`, 46 責務で 0.906s）のみ計測。 | 単一遷移内に複雑な多変数算術（`c1 + c2 == c3` 等）や数百本のアクションが含まれるドメインではアクション単体 CNF でもソルバ/DRAT 検証時間が数秒以上に伸びうる。 |
| `[U]` | **境界プローブが人間の意図のずれをどこまで拾えるか** | 実験 2 では `require_before` と `deny` の 2 項目のみ試行。 | 人間の意図の分岐点がプローブテンプレートに想定されていない新規ドメイン語彙（例：公平性・時間経過・優先度タイブレーク等）では別途プローブ設計が必要になる。 |
