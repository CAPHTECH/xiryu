# xiryu-domain-dsl 実装・改修・検証レポート (Round 3: D1/D2・体系的十分性・出力変換故障対応完了)

- Worktree: `/home/rizumita/workspace/xiryu-domain-dsl` (branch `feature/domain-dsl`, base `81806a6`, Round 2 commit `4eb8809` の改修)
- Main worktree (`/home/rizumita/workspace/xiryu`): 無変更 (`git status -s` 空)
- Trusted Kernel / Core Compiler (`xiryu-kernel/`, `xiryu-proof/`, `xiryu-forge/bmc_compiler.py`): 無変更 (`git diff 81806a6 -- xiryu-kernel/ xiryu-proof/ xiryu-forge/bmc_compiler.py` 空)

---

## 1. Round 3 (D1 / D2 / 体系的十分性制約 / 失敗種別分離) の実装内容

1. **関門エンジン・失敗種別分離・`.xry` 出力変換故障 (`xiryu-forge/domain_engine.py`, `xiryu-forge/prompts/domain_forge_system.md`)**
   - `faults.py` の各故障エントリとして従来の `translator.py` 文字列置換リストに加え、翻訳済み `.xry` 出力を受け取る変換関数 `callable(xry_text) -> str` を正式サポートしました（既存 `runfaults.py` の 4 タプル戻り値互換も維持）。これにより、`translator.py` の特定行文字列と衝突せずに IR レベルの故障を定義・検証できます。
   - 関門の実行順を「構造・独立性検査 → 同梱例＆生成コーパス差分（不適合なら即 `verdict_mismatch`） → コーパス十分性（不適合なら `corpus_insufficient`） → `faults.py` パターン整合性（`fault_maintenance`） → 故障検出率（`fault_missed`）」に整理し、`report["failure_kind"]` で明確に分類しました。`"pattern matched 0 times"` 等の保守不備 (`fault_maintenance`) が故障検出や実バグ検出 (`verdict_mismatch`) に紛れることはなく、0 回一致時は関門が失敗 (`exit 1` / ライブ関門 `exit 2`) します。

2. **体系的な `SEMANTIC_MUTANTS` 拡充 (`domains/approval_flow/reference.py` — 28 種 → 59 種)**
   - 正規表現ゼロ・独立再帰下降パーサ＋BFS 評価系を保ったまま、Round 2 の 28 種 (`M01`〜`M28`) に加え、位置・文脈・深さ・境界値の 31 種 (`M29`〜`M59`) を追加しました:
     - **複数要素リストの位置変異 (`M29`〜`M45`, `first-only` / `drop-last`)**: `set` (`M29`, `M30`)、`clear` (`M31`, `M32`, D1 対象)、`inc` (`M33`, `M34`)、`reset` (`M35`, `M36`)、`deny` (`M37`, `M38`)、`assume` (`M39`, `M40`)、性質ガード（既設 `M16` + `M41`）、遷移 `when` ガード (`M42`, `M43`)、複数性質 (`M44`, `M45`)。
     - **文脈・到達深さ変異 (`M46`〜`M57`)**: ステップ 0 省略 (`forbid_state`: `M46`, `require_before state:`: `M47`)、初期状態滞在中省略 (`forbid_state`: `M48`, `forbid_flag`: `M49`, `require_before state:`: `M50`, `require_before flag:`: `M51` [D2 対象])、最終深さ `step == horizon` 省略 (`M52`〜`M55`)、自己ループ遷移無効化 (`M56`)、初期状態からの遷移無効化 (`M57`)。
     - **カウンタ境界値変異 (`M58`〜`M59`)**: `counter == 0` (`M58`) および `counter == max` (`M59`) で比較結果を反転。
   - 閾値 `MIN_SUFFICIENCY_HITS = 3` は緩和せず維持しています。

3. **D1 / D2 再現例・出力変換故障・生成器プローブ (`domains/approval_flow/`)**
   - `examples/repro_D1_multi_clear.aflow` (`clr.aflow`, `VIOLATION`) および `examples/repro_D2_rb_flag_in_initial.aflow` (`rb.aflow`, `VIOLATION`) を追加し、`examples/manifest.json` を計 15 例に拡充しました。
   - `faults.py` に出力変換 callable 故障 `F17-d1-multi-clear-first-only`（2 つ目以降の `not next.flg_*` 脱落）と `F18-d2-rb-flag-skip-initial`（`require_before flag:` に `and not wf_state==st_<initial>` 付加）を追加し、計 18 故障 (`F1`〜`F18`) としました。
   - `generator.py` に `M29`〜`M59` と `F17`/`F18` を着実に踏むターゲットプローブ（`mod == 1, 3, 4, 6, 8, 9, 10, 12`）を追加し、`--count 50 --fresh-count 25` でも `59/59` が 3 件以上に達するようにしました。
   - `tests/test_domain_dsl.py` およびドキュメント群 (`docs/domain-dsl.en.md`, `domains/approval_flow/spec.md`, `docs/architecture.en.md`, `skills/xiryu/references/domain-dsl.md`, `README.md`, `README.ja.md`) を更新しました。

---

## 2. Round 3 修正前後の十分性・未登録バグ校正・故障検出

### (a) Round 2 (`4eb8809`) コーパスに対する十分性検査の不足（修正前 vs 修正後）
- **修正前 (`4eb8809` の `generator.py` + 13 例、59 変異で評価)**:
  `python3 xiryu.py domain check approval_flow --count 150 --seed 2026 --fresh-seed 777 --fresh-count 50` を実行したところ、`failure_kind=corpus_insufficient` で**不合格**となり、D1・D2 に対応する欠損を含む 14 変異が `< 3` 件として特定されました:
  - `M29-pos-set-first-only (0/3)`, `M30-pos-set-drop-last (0/3)`, **`M31-pos-clear-first-only (0/3)`**, **`M32-pos-clear-drop-last (0/3)`**, `M35-pos-reset-first-only (0/3)`, `M36-pos-reset-drop-last (0/3)`, `M37-pos-deny-first-only (0/3)`, `M38-pos-deny-drop-last (0/3)`, `M42-pos-tr-guard-first-only (2/3)`, `M43-pos-tr-guard-drop-last (0/3)`, `M49-ctx-ff-skip-in-initial (0/3)`, **`M51-ctx-rb-flag-skip-in-initial (1/3)`**, `M54-ctx-rb-state-skip-final-depth (1/3)`, `M55-ctx-rb-flag-skip-final-depth (0/3)`
- **修正後 (`python3 xiryu.py domain check approval_flow`: `fixed_seed=2026 n=150`, `fresh_seed=1118820873 n=100`, 15 例)**:
  59/59 変異すべて合格（`min_hits=10`、`Generated verdicts (0 mismatches): SPEC ERROR=10, VACUOUS=8, VERIFIED=98, VIOLATION=134`）。全 59 変異のヒット数:
  - `M01-tr-drop-when`: `29`, `M02-tr-drop-set`: `67`, `M03-tr-drop-clear`: `21`, `M04-tr-drop-inc`: `41`, `M05-tr-drop-reset`: `21`, `M06-tr-drop-inc-bound`: `12`
  - `M07-deny-drop`: `21`, `M08-deny-ignore-role`: `13`, `M09-assume-drop`: `28`, `M10-assume-init-only`: `19`
  - `M11-prop-drop-forbid-state`: `88`, `M12-prop-drop-forbid-flag`: `12`, `M13-prop-drop-require-before`: `41`, `M14-prop-drop-forbid-state-guard`: `28`, `M15-prop-drop-forbid-flag-guard`: `20`, `M16-prop-forbid-guard-first-atom`: `12`
  - `M17-cmp-eq-to-le`: `26`, `M18-cmp-ne-always-true`: `10`, `M19-cmp-lt-to-le`: `10`, `M20-cmp-le-to-lt`: `11`, `M21-cmp-gt-to-ge`: `11`, `M22-cmp-ge-to-gt`: `10`
  - `M23-horizon-short`: `92`, `M24-init-state-free`: `68`, `M25-init-flag-free`: `37`, `M26-init-counter-free`: `22`, `M27-frame-flag-drop`: `28`, `M28-frame-counter-drop`: `10`
  - `M29-pos-set-first-only`: `11`, `M30-pos-set-drop-last`: `11`, `M31-pos-clear-first-only`: `11`, `M32-pos-clear-drop-last`: `11`, `M33-pos-inc-first-only`: `21`, `M34-pos-inc-drop-last`: `21`
  - `M35-pos-reset-first-only`: `10`, `M36-pos-reset-drop-last`: `10`, `M37-pos-deny-first-only`: `10`, `M38-pos-deny-drop-last`: `10`, `M39-pos-assume-first-only`: `16`, `M40-pos-assume-drop-last`: `16`
  - `M41-pos-prop-guard-drop-last`: `12`, `M42-pos-tr-guard-first-only`: `12`, `M43-pos-tr-guard-drop-last`: `10`, `M44-pos-props-first-only`: `16`, `M45-pos-props-drop-last`: `13`
  - `M46-ctx-fs-skip-depth0`: `16`, `M47-ctx-rb-state-skip-depth0`: `18`, `M48-ctx-fs-skip-in-initial`: `16`, `M49-ctx-ff-skip-in-initial`: `10`, `M50-ctx-rb-state-skip-in-initial`: `18`, `M51-ctx-rb-flag-skip-in-initial`: `11`
  - `M52-ctx-fs-skip-final-depth`: `74`, `M53-ctx-ff-skip-final-depth`: `10`, `M54-ctx-rb-state-skip-final-depth`: `21`, `M55-ctx-rb-flag-skip-final-depth`: `10`, `M56-ctx-tr-disable-self-loop`: `48`, `M57-ctx-tr-disable-from-initial`: `108`
  - `M58-val-cmp-flip-at-zero`: `63`, `M59-val-cmp-flip-at-max`: `28`

### (b) D1/D2 再現変異と `faults.py` 未登録の新規翻訳器バグ 6 件の校正（全件 `verdict_mismatch`）
以下 8 件を `translator.py` に個別に注入し（`count=100, seed=2026, fresh_count=50`）、`failure_kind == "verdict_mismatch"`（判定食い違い、かつ `fault_maintenance` に拠らないこと）で不合格になることを確認しました:

| ID / 区分 | 注入した故障内容 | `failure_kind` | 検出した検査と不一致内容 |
| :--- | :--- | :--- | :--- |
| `U1-pos-multi-clear-drop-last` **(D1 再現)** | 複数 `clear` の末尾項目を落とす | `verdict_mismatch` | **同梱例** `repro_D1_multi_clear.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 3 STEPS (BMC))` |
| `U2-ctx-rb-flag-skip-initial` **(D2 再現)** | `require_before flag:` に初期状態除外を足す | `verdict_mismatch` | **同梱例** `repro_D2_rb_flag_in_initial.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 2 STEPS (BMC))` |
| `U3-pos-set-drop-last` *(未登録・位置)* | 複数 `set` の末尾フラグを落とす | `verdict_mismatch` | **同梱例** `repro_D1_multi_clear.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 3 STEPS (BMC))` |
| `U4-pos-reset-drop-last` *(未登録・位置)* | 複数 `reset` の末尾カウンタを落とす | `verdict_mismatch` | **生成 (`seed=2026:3`)**: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 3 STEPS (BMC))` |
| `U5-ctx-ff-skip-in-initial` *(未登録・文脈)* | `forbid_flag` を初期状態滞在中に検査しない | `verdict_mismatch` | **生成 (`seed=2026:9`)**: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 1 STEPS (BMC))` |
| `U6-ctx-tr-disable-self-loop` *(未登録・文脈)* | 自己ループ遷移 (`src == dst`) を無効化する | `verdict_mismatch` | **同梱例** `repro_D1_multi_clear.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 3 STEPS (BMC))` |
| `U7-val-cmp-flip-at-zero` *(未登録・境界値)* | `counter == 0` 比較に `counter > 0` を要求する | `verdict_mismatch` | **同梱例** `repro_reset_required.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 5 STEPS (BMC))` |
| `U8-init-counter-omitted` *(未登録・初期値)* | `init cnt_<name>==0` を省略する | `verdict_mismatch` | **生成 (`seed=2026:18`)**: `oracle=VERIFIED, pipeline=VIOLATION` |

（あわせて `tests/test_domain_dsl.py::test_gate_self_calibrates_against_translator_and_fault_defects` にて、`F_NOOP` は `fault_missed`、未一致パターン `F_STALE` および 3 件未満は `fault_maintenance`、`reset` 除去コーパスは `corpus_insufficient` を返すことを検証済み。）

### (c) `faults.py` 全 18 故障の検出数 (`domain check approval_flow`, `250` 生成 + `15` 例)
- `F1-drop-when-guard`: `29` (`gen=29 ex=0`)
- `F2-drop-deny-role`: `21` (`gen=20 ex=1`)
- `F3-drop-set-flag`: `67` (`gen=62 ex=5`)
- `F4-drop-clear-flag`: `21` (`gen=20 ex=1`)
- `F5-inc-no-add`: `41` (`gen=38 ex=3`)
- `F6-flip-require-before`: `33` (`gen=30 ex=3`)
- `F7-cmp-lt-to-le`: `10` (`gen=10 ex=0`)
- `F8-horizon-short`: `92` (`gen=86 ex=6`)
- `F9-horizon-cap6`: `9` (`gen=8 ex=1`)
- `F10-deny-ignores-role`: `13` (`gen=12 ex=1`)
- `F11-assume-init-only`: `19` (`gen=17 ex=2`)
- `F12-multi-inc-first-only`: `21` (`gen=20 ex=1`)
- `F13-require-before-dedup-per-target`: `11` (`gen=10 ex=1`)
- `F14-forbid-guard-first-atom-only`: `12` (`gen=11 ex=1`)
- `F15-drop-single-reset`: `21` (`gen=20 ex=1`)
- `F16-reset-weak-le1`: `5` (`gen=5 ex=0`)
- `F17-d1-multi-clear-first-only` *(出力変換)*: `11` (`gen=10 ex=1`)
- `F18-d2-rb-flag-skip-initial` *(出力変換)*: `11` (`gen=10 ex=1`)

---

## 3. 必須検証コマンド・10 回連続実行結果（CaDiCaL 有効・skip 0 件）

`export PATH=/tmp/claude-1000/s/239836389636/scratchpad/cadical/root/usr/bin:$PATH` の下で最終編集後に実行。

| コマンド | 終了コード | 結果概要 |
| :--- | :---: | :--- |
| `cd xiryu-kernel && cargo build && XIRYU_REQUIRE_CADICAL=1 cargo test` | `0` | 65 件全合格（unit 4 [0.78s] + `kernel_cli` 35 [0.89s] + `tt_cli` 26 [1.12s]、0 failed / 0 ignored） |
| `python3 -m unittest discover -s tests -v` | `0` | **160 件**全合格（`46.502s`、**`OK`・0 skipped**） |
| `python3 -m unittest discover -s tests/differential -v` | `0` | **16 件**全合格（`63.824s`、`OK`） |
| `python3 tests/differential/run_diff.py --count 10000 --seed 2026` | `0` | `runtime=50.1s`、`match=8520` + 既知 `OK-*` 分類（`801+44+88+532+15`）、不一致 **0 件** |
| `python3 tests/differential/calibrate.py` | `0` | `seed=3 count=2000` (`runtime=73.4s`)、`baseline mismatches=0`、全 35 故障 `DETECTED` |
| `python3 xiryu.py domain check approval_flow` | `0` | 250/250 生成 + 15/15 例一致、59/59 十分性合格 (`min_hits=10`)、18/18 故障検出 |
| `python3 xiryu.py domain check approval_flow --count 50 --seed 2026 --fresh-count 25` | `0` | 75/75 生成 + 15/15 例一致、59/59 十分性合格 (`min_hits=3`)、18/18 故障検出 |
| `WT=/home/rizumita/workspace/xiryu-domain-dsl python3 /tmp/claude-1000/s/239836389636/scratchpad/rev-dom/t/fuzz.py 3000` | `0` | `VACUOUS->VACUOUS: 277`, `VERIFIED->VERIFIED: 2076`, `VIOLATION->VIOLATION: 647`、**`mismatches: 0`** |
| `check --domain approval_flow domains/approval_flow/examples/safe_workflow.aflow` 10 回連続 | `0` × 10 | 全 10 回 `Result: VERIFIED`、`sufficiency=59/59`・`faults=18/18`・別個の `fresh_seed`、所要時間 `1.032s`〜`1.052s`（平均 `1.043s`、各回 `1.032s, 1.051s, 1.052s, 1.043s, 1.046s, 1.040s, 1.032s, 1.033s, 1.051s, 1.046s`） |

---

## 4. 未検証の点と保証限界
1. **十分性検査 (`SEMANTIC_MUTANTS`) の限界**: 列挙された 59 個の意味変異（値・リスト位置 `first-only`/`drop-last`・文脈/初期状態/深さ・カウンタ境界）が各 3 件以上判定を変えることを保証しますが、任意の複数要素の組み合わせ固有のバグや、`SEMANTIC_MUTANTS` に列挙されていない意味論の取り違えは保証しません。
2. **独立性検査の限界**: AST import/call・正規表現共有禁止検査は発見的手法であり、`translator.py` と `reference.py` の双方で `spec.md` の仕様解釈を共有して誤った場合は検出できません。
3. **実 LLM CLI 結合**: `domain new` はローカル偽 LLM スクリプトでの生成〜警告〜関門〜拒否／受理のみ検証済みで、外部の商用 LLM CLI との実結合は未検証です。
