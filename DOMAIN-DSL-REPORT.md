# xiryu-domain-dsl 実装・改修・検証レポート (Round 2: C1 対応完了)

- Worktree: `/home/rizumita/workspace/xiryu-domain-dsl` (branch `feature/domain-dsl`, base `81806a6`)
- Main worktree (`/home/rizumita/workspace/xiryu`): 無変更 (`git status -s` 空)
- Trusted Kernel / Core Compiler (`xiryu-kernel/`, `xiryu-proof/`, `xiryu-forge/bmc_compiler.py`): 無変更 (`git diff 81806a6 -- xiryu-kernel/ xiryu-proof/ xiryu-forge/bmc_compiler.py` 空)

---

## 1. Round 2 (C1: 翻訳器非依存のコーパス十分性検査) の実装

1. **関門への十分性検査組込み (`xiryu-forge/domain_engine.py`)**
   - `reference.py` に `SEMANTIC_MUTANTS: dict[str, str]`（3 種以上）と `evaluate(text: str, mutant: str | None = None) -> dict` を必須化し、`domain check` および `domain verify` / `check --domain` のライブ関門の両方で、各意味変異につき `MIN_SUFFICIENCY_HITS = 3` 件以上の「元の `reference.py` と判定が変わるプログラム」がコーパス（固定 seed + 新規 seed + 同梱例）に含まれることを要求するようにしました。
   - 1 つでも 3 件未満の変異があれば関門を不合格（`exit 1`、`domain verify` / `check --domain` は `exit 2`）にし、不足した変異名と件数を表示します。

2. **28 種の意味変異 (`domains/approval_flow/reference.py`)**
   - 正規表現ゼロ・独立字句解析／再帰下降パーサ＋BFS 評価系を保ったまま、C1 が要求する全意味要素に対応する `M01`〜`M28` を実装しました:
     - 遷移の各節 (`M01` when / `M02` set / `M03` clear / `M04` inc / `M05` reset / `M06` inc 上限)
     - RBAC / 前提 (`M07` deny 無視 / `M08` deny ロール無視 / `M09` assume 無視 / `M10` assume を init のみに適用)
     - 性質と性質ガード (`M11` forbid_state / `M12` forbid_flag / `M13` require_before / `M14` forbid_state guard / `M15` forbid_flag guard / `M16` 性質ガード先頭 atom のみ)
     - 全 6 比較演算子 (`M17` `==`→`<=`, `M18` `!=`→真, `M19` `<`→`<=`, `M20` `<=`→`<`, `M21` `>`→`>=`, `M22` `>=`→`>`)
     - 境界・初期状態 (`M23` horizon-1 / `M24` 初期状態自由 / `M25` 初期 flag 自由 / `M26` 初期 counter 自由)
     - フレーム条件 (`M27` 未変更 flag ドリフト / `M28` 未変更 counter ドリフト)

3. **`generator.py`・`faults.py`・`examples/`・文書の強化**
   - `domains/approval_flow/generator.py` に `reset` 必須・`reset == 0` 精密判定、`inc` 上限、全 6 比較演算子の厳密境界、`forbid_flag` 違反、0 遷移 (`horizon 2`, `forbid_state s1`)、未変更変数のフレーム保存などを追加し、`M01`〜`M28` 全種が固定 `100` 件の範囲だけで余裕をもって `>= 3` 件（全 28 変異の最小ヒット数 `min_hits=10`）に達するようにしました。
   - `/tmp/.../dsl2/reset.aflow` を `domains/approval_flow/examples/repro_reset_required.aflow`（`VIOLATION`）として追加し、`examples/manifest.json` に計 13 例を登録しました。
   - `domains/approval_flow/faults.py` に C1 の 2 故障 `F15-drop-single-reset` と `F16-reset-weak-le1` を追加し、全 16 故障すべて `gen >= 5`（全体 `gen_mismatches > 0`）で検出されることを確認しました。
   - `docs/domain-dsl.en.md`, `domains/approval_flow/spec.md`, `docs/architecture.en.md`, `skills/xiryu/references/domain-dsl.md`, `README.md`, `README.ja.md`, `xiryu-forge/prompts/domain_forge_system.md` に十分性検査の保証対象・非保証対象（要素組み合わせ・未列挙意味）を明記しました。

---

## 2. C1 修正前後の比較・校正結果

### (a) `4177175` コーパスに対する翻訳器非依存・十分性検査（修正前 vs 修正後）
- **修正前 (`4177175`)**: 固定 `seed=2026 (n=150)` + `fresh_seed=777 (n=50)` + 旧 12 例で `SEMANTIC_MUTANTS` を評価すると、以下の 5 変異が 3 件未満となり**不合格**:
  - `M05-tr-drop-reset (0/3)`、`M06-tr-drop-inc-bound (2/3)`、`M18-cmp-ne-always-true (0/3)`、`M21-cmp-gt-to-ge (0/3)`、`M22-cmp-ge-to-gt (0/3)`
- **修正後**: 28/28 変異すべて合格（最小ヒット `min_hits=10`, 以下 `domain check approval_flow` での全件内訳）:
  - `M01-tr-drop-when`: `23` (`fixed=14 fresh=9 ex=0`)
  - `M02-tr-drop-set`: `28` (`fixed=16 fresh=9 ex=3`)
  - `M03-tr-drop-clear`: `10` (`fixed=6 fresh=4 ex=0`)
  - `M04-tr-drop-inc`: `31` (`fixed=18 fresh=10 ex=3`)
  - `M05-tr-drop-reset`: `11` (`fixed=6 fresh=4 ex=1`)
  - `M06-tr-drop-inc-bound`: `12` (`fixed=8 fresh=4 ex=0`)
  - `M07-deny-drop`: `11` (`fixed=6 fresh=4 ex=1`)
  - `M08-deny-ignore-role`: `17` (`fixed=10 fresh=6 ex=1`)
  - `M09-assume-drop`: `31` (`fixed=19 fresh=9 ex=3`)
  - `M10-assume-init-only`: `10` (`fixed=5 fresh=3 ex=2`)
  - `M11-prop-drop-forbid-state`: `54` (`fixed=30 fresh=19 ex=5`)
  - `M12-prop-drop-forbid-flag`: `15` (`fixed=9 fresh=6 ex=0`)
  - `M13-prop-drop-require-before`: `29` (`fixed=14 fresh=13 ex=2`)
  - `M14-prop-drop-forbid-state-guard`: `33` (`fixed=17 fresh=14 ex=2`)
  - `M15-prop-drop-forbid-flag-guard`: `22` (`fixed=14 fresh=8 ex=0`)
  - `M16-prop-forbid-guard-first-atom`: `12` (`fixed=7 fresh=4 ex=1`)
  - `M17-cmp-eq-to-le`: `28` (`fixed=17 fresh=11 ex=0`)
  - `M18-cmp-ne-always-true`: `10` (`fixed=6 fresh=4 ex=0`)
  - `M19-cmp-lt-to-le`: `12` (`fixed=6 fresh=6 ex=0`)
  - `M20-cmp-le-to-lt`: `11` (`fixed=6 fresh=5 ex=0`)
  - `M21-cmp-gt-to-ge`: `10` (`fixed=6 fresh=4 ex=0`)
  - `M22-cmp-ge-to-gt`: `11` (`fixed=6 fresh=5 ex=0`)
  - `M23-horizon-short`: `42` (`fixed=21 fresh=16 ex=5`)
  - `M24-init-state-free`: `77` (`fixed=49 fresh=24 ex=4`)
  - `M25-init-flag-free`: `52` (`fixed=28 fresh=22 ex=2`)
  - `M26-init-counter-free`: `21` (`fixed=13 fresh=8 ex=0`)
  - `M27-frame-flag-drop`: `30` (`fixed=15 fresh=12 ex=3`)
  - `M28-frame-counter-drop`: `10` (`fixed=6 fresh=4 ex=0`)

### (b) `faults.py` に未登録の新しい翻訳器バグ 6 件の校正（すべて「判定食い違い」のみで検出）
（`faults.py` の置換文字列と一切重複せず、全件 `pattern matched 0 times` ではなく実判定の不一致で失敗）

| 未登録バグ | 故障内容 | 検出した検査 | 不一致内容 |
| :--- | :--- | :--- | :--- |
| `U1-init-flag-omitted` | 初期 `init not flg_{f}` を省略 | 同梱例 (`examples`) | `repro_H_multi_atom_forbid.aflow`: `oracle=VERIFIED, pipeline=VIOLATION` |
| `U2-init-counter-omitted` | 初期 `init cnt_{cname}==0` を省略 | 生成 (固定 seed) | `seed=2026 index=18`: `oracle=VERIFIED, pipeline=VIOLATION` |
| `U3-drop-transition-src-state` | 遷移の `wf_state==st_{tr.src}` ガードを削除 | 生成 (固定 seed) | `seed=2026 index=4`: `oracle=VERIFIED, pipeline=VIOLATION` |
| `U4-drop-forbid-flag` | ガードなし `forbid_flag` 出力を省略 | 生成 (固定 seed) | `seed=2026 index=9`: `oracle=VIOLATION, pipeline=SPEC ERROR` |
| `U5-zero-transitions-unconstrained` | 0 遷移時の `trans false` を省略 | 生成 (固定 seed) | `seed=2026 index=40`: `oracle=VERIFIED, pipeline=VIOLATION` |
| `U6-drop-flag-negation` | `!<flag>` の否定 `not` を脱落 | 同梱例 (`examples`) | `repro_D_assume_midpath.aflow`: `oracle=VERIFIED, pipeline=VACUOUS` |

### (c) `faults.py` 全 16 故障の検出数 (`domain check approval_flow`, `250` 生成 + `13` 例)
- `F1-drop-when-guard`: `23` (`gen=23 ex=0`)
- `F2-drop-deny-role`: `11` (`gen=10 ex=1`)
- `F3-drop-set-flag`: `28` (`gen=25 ex=3`)
- `F4-drop-clear-flag`: `10` (`gen=10 ex=0`)
- `F5-inc-no-add`: `31` (`gen=28 ex=3`)
- `F6-flip-require-before`: `22` (`gen=19 ex=3`)
- `F7-cmp-lt-to-le`: `12` (`gen=12 ex=0`)
- `F8-horizon-short`: `42` (`gen=37 ex=5`)
- `F9-horizon-cap6`: `9` (`gen=8 ex=1`)
- `F10-deny-ignores-role`: `17` (`gen=16 ex=1`)
- `F11-assume-init-only`: `10` (`gen=8 ex=2`)
- `F12-multi-inc-first-only`: `11` (`gen=10 ex=1`)
- `F13-require-before-dedup-per-target`: `11` (`gen=10 ex=1`)
- `F14-forbid-guard-first-atom-only`: `12` (`gen=11 ex=1`)
- `F15-drop-single-reset`: `11` (`gen=10 ex=1`)
- `F16-reset-weak-le1`: `5` (`gen=5 ex=0`)

---

## 3. 必須検証コマンド・10 回連続実行結果（CaDiCaL 有効・skip 0 件）

`export PATH=/tmp/claude-1000/s/239836389636/scratchpad/cadical/root/usr/bin:$PATH` の下で実行。

| コマンド | 終了コード | 結果概要 |
| :--- | :---: | :--- |
| `cd xiryu-kernel && cargo build && XIRYU_REQUIRE_CADICAL=1 cargo test` | `0` | 65 件全合格（unit 4 + `kernel_cli` 35 + `tt_cli` 26、0 skipped） |
| `python3 -m unittest discover -s tests -v` | `0` | **160 件**全合格（`47.252s`、**0 skipped**、`test_domain_dsl.py` 10 件含む） |
| `python3 -m unittest discover -s tests/differential -v` | `0` | **16 件**全合格（`63.655s`） |
| `python3 tests/differential/run_diff.py --count 10000 --seed 2026` | `0` | `runtime=49.1s`、`match=8520` + 既知 `OK-*` 分類、不一致 **0 件** |
| `python3 tests/differential/calibrate.py` | `0` | `seed=3 count=2000` (`runtime=73.6s`)、`baseline mismatches=0`、全 35 故障 `DETECTED` |
| `python3 xiryu.py domain check approval_flow` | `0` | 250/250 生成 + 13/13 例一致、28/28 十分性合格 (`min_hits=10`)、16/16 故障検出 |
| `WT=/home/rizumita/workspace/xiryu-domain-dsl python3 /tmp/claude-1000/s/239836389636/scratchpad/rev-dom/t/fuzz.py 3000` | `0` | `VACUOUS->VACUOUS: 277`, `VERIFIED->VERIFIED: 2076`, `VIOLATION->VIOLATION: 647`、**`mismatches: 0`** |
| `check --domain approval_flow safe_workflow.aflow` 10 回連続 | `0` × 10 | 全 10 回 `exit=0`、`sufficiency=28/28`・`faults=16/16`、経過時間 `1.09s`〜`1.69s`（毎回別の `fresh_seed`） |

---

## 4. 未検証の点と保証限界
1. **十分性検査 (`SEMANTIC_MUTANTS`) の限界**: 列挙された 28 個の単独意味要素が判定を変えることを保証しますが、複数要素の複雑な組み合わせ固有のバグや、`SEMANTIC_MUTANTS` に列挙されていない意味論の取り違えは保証しません。
2. **独立性検査の限界**: AST import/call・正規表現共有禁止検査は発見的手法であり、`translator.py` と `reference.py` の双方で `spec.md` の仕様解釈を共有して誤った場合は検出できません。
3. **実 LLM CLI 結合**: `domain new` はローカル偽 LLM スクリプトでの生成〜警告〜関門〜拒否／受理のみ検証済みで、外部の商用 LLM CLI との実結合は未検証です。
