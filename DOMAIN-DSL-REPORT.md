# xiryu-domain-dsl 実装・改修・検証レポート

- Worktree: `/home/rizumita/workspace/xiryu-domain-dsl` (branch `feature/domain-dsl`, base `81806a6`)
- Main worktree (`/home/rizumita/workspace/xiryu`): 無変更 (`git status -s` 空)
- Trusted Kernel / Core Compiler (`xiryu-kernel/`, `xiryu-proof/`, `xiryu-forge/bmc_compiler.py`): 無変更 (`git diff 81806a6 -- xiryu-kernel/ xiryu-proof/ xiryu-forge/bmc_compiler.py` 空)

---

## 1. レビュー指摘（B1〜B5）への改修内容

1. **B1（信頼できる根拠を改ざん可能なファイルに置かない）**
   - `domains/approval_flow/.gate.json` を廃止・削除し、`.gate.json` を読み書きして合格を免除する仕組みを完全に撤廃しました。
   - `domain verify` / `check --domain` は、**同一実行内で毎回ライブに関門を実行**（固定シード 100 件＋毎回新規ランダムシード 50 件＋同梱 12 例＋`faults.py` 全 14 故障）し、その関門を通過したメモリ上の `translator.py` スナップショットそのものを使って対象仕様を変換・検証します（約 3.4 秒）。
   - 関門不合格・静的検査エラー時は `[xiryu] ERROR: ...` を出力して **終了コード `2`** で拒否し、決して `0` (`VERIFIED`) を返しません。

2. **B2（生成器の全域カバー・全 6 故障追加・回帰例追加）**
   - `domains/approval_flow/generator.py` を全面強化し、`horizon` 0〜12 および省略（既定 5）、深さ 0 違反、経路途中で枝を刈る非自明 `assume` と複数 `assume`、遷移 `role` と異なる `role` への `deny`、複数項目の `inc` / `clear` / `reset` / `set`、3 atom 以上の遷移ガードと 2 atom 以上の性質ガード、同一ターゲットへの複数 `require_before`、`counter max` 1 と 6〜10、flag 0 個および 5 個以上、state 7 個以上、最後の状態から出る遷移、遷移 0 本、コメント行・空行・スペースなし演算子 (`c<1`)・予約語風識別子をすべて生成するようにしました。
   - レビューで指摘された 6 故障 (`A, B, D, F, G, H`) を `domains/approval_flow/faults.py` に追加（`F9`〜`F14`、全 14 故障、各パターンは `translator.py` に完全一致 1 回）。全 14 故障が **生成器単独（`gen_mismatches > 0`）** でも検出されます。
   - `t/repro/*.aflow` 全 8 件を `domains/approval_flow/examples/`（計 12 例）および `examples/manifest.json` に回帰例として組み込みました。

3. **B3（毎回新規シード＋再現手順出力）**
   - `domain check`（およびライブ関門）は毎回 **固定シード (`--seed`, 既定 `2026`) と新規ランダムシード (`--fresh-seed`, 未指定時は `secrets.randbits(31)`) の両方** を実行し、両方のシード値を表示します。
   - 不一致時は失敗した `seed` と `index`、および再現コマンド `python3 xiryu.py domain check <name> --case <seed>:<index>` を出力し、`--case SEED:INDEX` で単一ケースを即再現できるようにしました。

4. **B4（`reference.py` フロントエンドの完全独立再実装＋発見的正規表現検査）**
   - `domains/approval_flow/reference.py` から正規表現を全廃し（`import re` なし）、`spec.md` の構文定義のみに基づく**文字単位字句解析器＋再帰下降パーサ**および明示状態 BFS 評価系として独立に書き直しました。
   - `xiryu-forge/domain_engine.py` の `check_independence` に、`translator.py` と `reference.py` が同じ正規表現リテラル文字列を `re.*` 呼び出しで共有していないかを検査する**発見的チェック**を追加し、その旨を文書に明記しました。

5. **B5（文書とコード・保証範囲の一致）**
   - `approval_flow` (`mode bmc`) の `VERIFIED` が `horizon` ステップまでの**有界検証**であることを `docs/domain-dsl.en.md`・`skills/xiryu/references/domain-dsl.md`・`domains/approval_flow/spec.md`・`README.md`・`README.ja.md` に明記しました。
   - `--auto-steps` が `mode bmc` ドメインでは終了コード `2` になることを明記し、`skills/xiryu/references/domain-dsl.md` の誤案内を修正しました。
   - 故障検出の保証を「`faults.py` に列挙された特定の故障についてだけ」に限定して記述しました（`docs/domain-dsl.en.md` §3、`docs/architecture.en.md` 等）。
   - `domains/approval_flow/spec.md` の `require_before flag:<f1> <f2>` の記述を実装どおりの到達状態条件に揃え、`assume` が到達不能化により違反を隠しうる警告（`.xry` の `rule` と同様）を追記しました。
   - 関門および `domain new` が AI 生成 Python (`translator.py` / `reference.py` / `generator.py` / `faults.py`) をサンドボックスなしでローカル実行すること、`domain new` が書き込み直後に関門を自動実行することを警告表示と文書に明記しました。

---

## 2. B1・B2 修正前後の校正比較

### B1: `.gate.json` 改ざん＋`translator.py` 破壊 (`bad.aflow` に対する検証)
- **修正前 (`53e3fc5`)**: `translator.py` の `forbid wf_state==st_{st}` を `forbid false` に改ざんし、`.gate.json` の `files_sha256` を `compute_domain_hashes` で書き換えると、`verify_domain_spec` / `check --domain` が **`VERIFIED VERIFIED UP TO 4 STEPS (BMC)` (exit 0)** を返した。
- **修正後**: 同じ改ざん・偽 `.gate.json` 作成に対して、`python3 xiryu.py check --domain ... bad.aflow` は **exit `2`** (`[xiryu] ERROR: domain '...' failed live acceptance gate: example repro_A_horizon_7.aflow: oracle=VIOLATION, pipeline=VERIFIED`) で拒否し、単体テスト `test_b1_forged_gate_receipt_and_tampered_translator_always_refused` も合格。

### B2: `t/runfaults.py`（レビュー役 8 故障 `A..H` の検出数比較）

| 故障 | 修正前 (`53e3fc5`) | 修正後 |
| :--- | :---: | :---: |
| `A-horizon-cap6` | `0`（見逃し） | **`7`** (`seed=2026 idx=7`) |
| `B-deny-ignores-role` | `0`（見逃し） | **`7`** (`seed=2026 idx=11`) |
| `C-inc-bound-off-by-one` | `2` | **`8`** (`seed=2026 idx=55`) |
| `D-assume-init-only` | `0`（見逃し） | **`9`** (`seed=2026 idx=15`) |
| `E-assume-as-forbid` | `11` | **`40`** (`seed=2026 idx=10`) |
| `F-multi-inc-first-only` | `0`（見逃し） | **`6`** (`seed=2026 idx=5`) |
| `G-require-before-dedup-per-target` | `0`（見逃し） | **`3`** (`seed=2026 idx=36`) |
| `H-forbid-guard-first-atom-only` | `0`（見逃し） | **`5`** (`seed=2026 idx=24`) |

---

## 3. ゲート結果 (`python3 xiryu.py domain check approval_flow`)

- **終了コード**: `0` (`PASSED`)
- **使用シード・生成件数**: `fixed_seed=2026 (n=150)`, `fresh_seed=949628635 (n=100)`, 計 `250` 件（**不一致 0 件**）
- **生成結果内訳**: `SPEC ERROR=10, VACUOUS=35, VERIFIED=126, VIOLATION=79`
- **同梱例 (`examples/manifest.json`, 12/12 一致)**: `safe_workflow`, `unsafe_pay_without_approval`, `deny_blocks_bypass`, `vacuous_assumption` + `repro_{A,B,C,D,F,G,H,assume_hides_violation}`
- **全 14 故障検出結果（すべて `gen >= 3`）**:
  - `F1-drop-when-guard`: `17` (`gen=17 ex=0`)
  - `F2-drop-deny-role`: `4` (`gen=3 ex=1`)
  - `F3-drop-set-flag`: `18` (`gen=16 ex=2`)
  - `F4-drop-clear-flag`: `3` (`gen=3 ex=0`)
  - `F5-inc-no-add`: `12` (`gen=10 ex=2`)
  - `F6-flip-require-before`: `30` (`gen=27 ex=3`)
  - `F7-cmp-lt-to-le`: `4` (`gen=4 ex=0`)
  - `F8-horizon-short`: `15` (`gen=11 ex=4`)
  - `F9-horizon-cap6`: `9` (`gen=8 ex=1`)
  - `F10-deny-ignores-role`: `9` (`gen=8 ex=1`)
  - `F11-assume-init-only`: `10` (`gen=8 ex=2`)
  - `F12-multi-inc-first-only`: `8` (`gen=7 ex=1`)
  - `F13-require-before-dedup-per-target`: `4` (`gen=3 ex=1`)
  - `F14-forbid-guard-first-atom-only`: `6` (`gen=5 ex=1`)

---

## 4. 必須検証コマンド実行結果（CaDiCaL 有効・skip 0 件）

`export PATH=/tmp/claude-1000/s/239836389636/scratchpad/cadical/root/usr/bin:$PATH` の下で実行。

| コマンド | 終了コード | 結果概要 |
| :--- | :---: | :--- |
| `cd xiryu-kernel && cargo build && XIRYU_REQUIRE_CADICAL=1 cargo test` | `0` | 65 件全合格（unit 4 + `kernel_cli` 35 + `tt_cli` 26、0 skipped） |
| `python3 -m unittest discover -s tests -v` | `0` | **159 件**全合格（`49.518s`、**0 skipped**、`test_domain_dsl.py` 9 件含む） |
| `python3 -m unittest discover -s tests/differential -v` | `0` | **16 件**全合格（`63.501s`） |
| `python3 tests/differential/run_diff.py --count 10000 --seed 2026` | `0` | `runtime=49.8s`、`match=8520` + 既知 `OK-*` 分類、不一致 **0 件** |
| `python3 tests/differential/calibrate.py` | `0` | `seed=3 count=2000` (`runtime=73.5s`)、`baseline mismatches=0`、全 35 故障 `DETECTED` |
| `python3 xiryu.py domain check approval_flow` | `0` | 250/250 生成 + 12/12 例一致、14/14 故障検出 |
| `WT=/home/rizumita/workspace/xiryu-domain-dsl python3 /tmp/claude-1000/s/239836389636/scratchpad/rev-dom/t/fuzz.py 3000` | `0` | `VACUOUS->VACUOUS: 277`, `VERIFIED->VERIFIED: 2076`, `VIOLATION->VIOLATION: 647`、**`mismatches: 0`** |
| `WT=/home/rizumita/workspace/xiryu-domain-dsl python3 /tmp/claude-1000/s/239836389636/scratchpad/rev-dom/t/runfaults.py` | `0` | レビュー役 8 故障 `A..H` すべて検出（`7, 7, 8, 9, 40, 6, 3, 5`） |
| ライブ `domain verify` 時間計測 (`safe_workflow.aflow`) | `0` | `real 3.421s`（ライブ関門 `100+50` 件 + 14 故障 + `VERIFIED UP TO 5 STEPS (BMC)`） |

---

## 5. 主要変更・追加ファイル一覧
- `xiryu-forge/domain_engine.py`, `xiryu-forge/domain_forge.py`, `xiryu-forge/prompts/domain_forge_system.md`, `xiryu.py`
- `domains/approval_flow/` (`spec.md`, `translator.py`, `reference.py`, `generator.py`, `faults.py`, `examples/manifest.json` + 12 例 `.aflow` ファイル、`.gate.json` 削除)
- `tests/test_domain_dsl.py`
- `docs/domain-dsl.en.md`, `docs/architecture.en.md`, `skills/xiryu/SKILL.md`, `skills/xiryu/references/domain-dsl.md`, `README.md`, `README.ja.md`
- `DOMAIN-DSL-REPORT.md`

---

## 6. 未検証の点と保証限界
1. `domain new` について、ローカルの偽 LLM スクリプトを用いた生成〜警告表示〜関門実行〜拒否/受理はテスト済みですが、**外部の実商用 LLM CLI (`claude -p` 等) とのライブ結合**は未検証です。
2. 独立性検査（AST import/call + 正規表現リテラル重複チェック）は**発見的手法**であり、`spec.md` の概念的な解釈違いが `translator.py` と `reference.py` の両方に入った場合は検出できません。
3. 関門通過は `translator.py` の全入力に対する正しさの証明ではなく、`generator.py`・同梱例・`faults.py` に列挙された故障集合に対する有界な経験的検査にとどまります。
