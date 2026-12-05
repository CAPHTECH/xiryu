# xiryu-domain-dsl 実装・検証レポート

- Worktree: `/home/rizumita/workspace/xiryu-domain-dsl` (branch `feature/domain-dsl`, base `81806a6`)
- Main worktree (`/home/rizumita/workspace/xiryu`): 無変更 (`git status -s` 空)
- Trusted Kernel / Core Compiler (`xiryu-kernel/`, `xiryu-proof/`, `xiryu-forge/bmc_compiler.py`): 無変更 (`git diff 81806a6 -- xiryu-kernel/ xiryu-proof/ xiryu-forge/bmc_compiler.py` 空)

---

## 1. 実装概要

1. **受け入れゲート & ドメイン実行系 (`xiryu-forge/domain_engine.py`)**
   - ドメイン DSL パッケージ (`domains/<name>/`) を `.xry` IR にコンパイルし、既存の `bmc_compiler -> CaDiCaL -> xiryu-kernel` 経路で検証。
   - **独立性チェック (`check_independence`)**: AST 解析により、`reference.py` が `translator` / `bmc_compiler` / `runner` / `mutator` / `forge` / `importlib` / `exec` / `eval` 等を参照しないこと、`translator.py` が `reference` / `faults` / `generator` を import しないことを検証。
   - **受け入れゲート (`run_domain_gate`)**:
     1. `examples/manifest.json` の全件について、`reference.py` と `translator.py -> .xry -> CaDiCaL -> xiryu-kernel` がともに期待判定と一致（`VERIFIED` と `VIOLATION` を各 1 件以上必須）。
     2. `generator.py` の `count` 件（最小 50、既定 200）で `reference.py` とパイプラインの判定不一致が 0 件、かつ `VERIFIED` / `VIOLATION` が各 1 件以上出現。
     3. `faults.py` の全故障（3 件以上、完全一致 1 箇所置換）を注入し、全件で `mismatches > 0` で検出されることを検証。1 件でも見逃したら不合格（exit 1、`.gate.json` 削除）。
     4. 全ファイル（`spec.md`, `translator.py`, `reference.py`, `generator.py`, `faults.py`, `examples/*`）の SHA-256 を含む `.gate.json` を出力。
   - **ゲート強制 (`verify_domain_spec`)**: `.gate.json` が無い (`UNVERIFIED`)、ハッシュ不一致 (`STALE`)、必須ファイル欠損・独立性違反・存在しないドメイン (`MISSING`) の場合は `[xiryu] ERROR: ...` を出して終了コード `2` で拒否し、検証を実行しない（終了コード `0` を返さない）。

2. **AI ドメイン生成入口 (`xiryu-forge/domain_forge.py`, `xiryu-forge/prompts/domain_forge_system.md`)**
   - `xiryu.py domain new <name> <requirements.md> --llm-cmd ...` で LLM にドメイン DSL パッケージ一式を生成させ、パス検証のうえ `domains/<name>/` に展開し、そのまま受け入れゲート (`run_domain_gate`) を実行（合格時のみ exit 0 / 未合格時は exit 1 で `.gate.json` なし）。

3. **CLI 統合 (`xiryu.py`)**
   - `domain list` / `domain check <name>` / `domain verify <name> <spec>` / `domain new <name> <requirements.md>`
   - `check --domain <name> [--emit-xry PATH]`

4. **具体ドメイン DSL: `domains/approval_flow/` (`.aflow`)**
   - 承認ワークフロー向け DSL（状態遷移、ロール権限 `deny`、真偽値フラグ `set`/`clear`、有界カウンタ `inc`/`reset` と比較演算、`assume`、`forbid_state`/`forbid_flag`/`require_before`）。

---

## 2. 作成・変更したファイル

### 新規作成
- `xiryu-forge/domain_engine.py`
- `xiryu-forge/domain_forge.py`
- `xiryu-forge/prompts/domain_forge_system.md`
- `domains/approval_flow/spec.md`
- `domains/approval_flow/translator.py`
- `domains/approval_flow/reference.py`
- `domains/approval_flow/generator.py`
- `domains/approval_flow/faults.py`
- `domains/approval_flow/examples/manifest.json`
- `domains/approval_flow/examples/safe_workflow.aflow`
- `domains/approval_flow/examples/unsafe_pay_without_approval.aflow`
- `domains/approval_flow/examples/deny_blocks_bypass.aflow`
- `domains/approval_flow/examples/vacuous_assumption.aflow`
- `domains/approval_flow/.gate.json`
- `tests/test_domain_dsl.py`
- `docs/domain-dsl.en.md`
- `skills/xiryu/references/domain-dsl.md`
- `DOMAIN-DSL-REPORT.md`

### 変更
- `xiryu.py`
- `docs/architecture.en.md`
- `README.md`
- `README.ja.md`
- `skills/xiryu/SKILL.md`

---

## 3. ゲート結果 (`approval_flow`)

`python3 xiryu.py domain check approval_flow` (`seed=2026`, `count=200`) の結果:

- **判定**: `PASSED` (exit 0)
- **同梱例 (`examples/manifest.json`)**: 4/4 一致
  - `safe_workflow.aflow`: `VERIFIED`
  - `unsafe_pay_without_approval.aflow`: `VIOLATION`
  - `deny_blocks_bypass.aflow`: `VERIFIED`
  - `vacuous_assumption.aflow`: `VACUOUS`
- **ランダム＋境界生成 200 件**: **200/200 一致（不一致 0 件）**
  - 内訳: `VERIFIED=121`, `VIOLATION=59`, `VACUOUS=10`, `SPEC ERROR=10`
- **故障注入 (`faults.py`, 全 8 種すべて検出)**:
  - `F1-drop-when-guard`: `DETECTED (mismatches=47)`
  - `F2-drop-deny-role`: `DETECTED (mismatches=37)`
  - `F3-drop-set-flag`: `DETECTED (mismatches=32)`
  - `F4-drop-clear-flag`: `DETECTED (mismatches=8)`
  - `F5-inc-no-add`: `DETECTED (mismatches=10)`
  - `F6-flip-require-before`: `DETECTED (mismatches=36)`
  - `F7-cmp-lt-to-le`: `DETECTED (mismatches=8)`
  - `F8-horizon-short`: `DETECTED (mismatches=6)`

---

## 4. 実行コマンドと検証結果（CaDiCaL 有効）

`export PATH=/tmp/claude-1000/s/239836389636/scratchpad/cadical/root/usr/bin:$PATH` を設定した状態で実行（**CaDiCaL 依存テストの skip は 0 件**）。

| コマンド | 終了コード | 結果概要 |
| :--- | :---: | :--- |
| `cd xiryu-kernel && cargo build && XIRYU_REQUIRE_CADICAL=1 cargo test` | `0` | unit 4 + `kernel_cli` 35（CaDiCaL 往復含む）+ `tt_cli` 26 = 65 件全合格 |
| `python3 xiryu.py domain check approval_flow` | `0` | 200/200 一致・8/8 故障検出・`.gate.json` 生成 |
| `python3 -m unittest discover -s tests -v` | `0` | 157 件実行・全合格（**0 skipped**、`test_domain_dsl.py` 含む） |
| `python3 -m unittest discover -s tests/differential -v` | `0` | 16 件実行・全合格（200 シード差分＋35 故障キャリブレーション） |
| `python3 tests/differential/run_diff.py --count 10000 --seed 2026` | `0` | 10,000 件実行 (`runtime=56.7s`)、`match=8520`、残りは既知の `OK-*` 分類、不一致 0 件 |
| `python3 tests/differential/calibrate.py` | `0` | `seed=3, count=2000` (`runtime=75.1s`)、`baseline mismatches=0`、全 35 故障 `DETECTED` |
| `python3 xiryu.py domain list` / `domain verify` / `check --domain` | `0` / `1` / `3` | `safe_workflow`/`deny_blocks_bypass`=0 (`VERIFIED`), `unsafe_pay_without_approval`=1 (`VIOLATION`), `vacuous_assumption`=3 (`VACUOUS`) |
| ゲート自己校正チェック（一時コピーへの注入・CLI 実行） | 期待通り失敗 | (a) 無効故障 `F_NOOP` 追加で `domain check` exit 1 (`fault(s) NOT detected: F_NOOP`)<br>(b) 故障数不足 (`< 3`) で exit 1<br>(c) `translator.py` バグ注入で exit 1 (`example vacuous_assumption.aflow: oracle=VACUOUS, pipeline=VIOLATION`)<br>(d) 未通過/STALE ドメインに対する `domain verify` / `check --domain` は exit 2 で拒否 |

---

## 5. 保証範囲と未検証の点

- **保証範囲**: 受け入れゲート通過は **`translator.py` がすべての入力で正しいことの形式証明ではありません**。「この `generator.py` が生成した範囲（`count` 件）と同梱 `examples` で `reference.py` との食い違いが 0 件であり、`faults.py` に列挙した故障を見逃さなかった」ことのみを保証します。`.xry` IR 以降の CNF の UNSAT 性は従来どおり `xiryu-kernel` が検査します。
- **未検証の点**:
  1. `domain new` について、ローカルの偽 LLM スクリプトを用いた生成〜ゲート検査・拒否動作は検証済みですが、**実際の外部商用 LLM CLI (`claude -p` 等) とのライブ結合**は未検証です（外部 API 非呼び出しのため）。
  2. `generator.py` で生成していない極端なサイズ（例: `horizon` 12 付近での複雑な多重カウンタ組み合わせ）での性能・スケーリングは限定的サンプルでの確認にとどまります。
  3. 独立性検査 (`check_independence`) は静的 AST 検査であり、`translator.py` と独立に書かれた `reference.py` 自体に意味論的誤り（仕様解釈そのものの取り違え）が両方に同時に入った場合はゲートで検出できません。
