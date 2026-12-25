# 複数ファイル・複数ランタイムを跨ぐ v1→v2 契約ゲート評価

Issue: [CAPHTECH/xiryu#381](https://github.com/CAPHTECH/xiryu/issues/381)

**結論（事前固定規則に基づく判定）:**

- **`xiryu contract check --base-ref`（Arm B）は、事前固定した推奨維持条件を満たした。** 合意判断の無断緩和（`C1`）・仕様単独変更（`C3`）・ログ項目名改名によるドリフト（`C4`）をすべて検出し、非破壊な内部リファクタリング・無害ログ追加（`C5`）での誤警報は **0 件**だった（各 0.086〜0.102 秒）。一方、仕様もログも変えずコードだけ壊す `C2` は素通り（exit `0`）した。
- **`xiryu` + `codegraphen`（Arm C）は、Arm B の盲点だった `C2` を `target_code_sha256` 不一致で検出した。** あわせて `C1`・`C3` で `stale_verification_evidence` / `asymmetric_contract_drift` を直接出した。一方、`C5` では契約未リンクの内部ヘルパー（`CheckoutAPI::_event`）の変更に対して `unmodeled_code_boundary` が **1 件**出たため、**`unmodeled_code_boundary` は CI の強制失敗ではなくレビュー向けの非ブロッキング通知（`ReviewStatus::Unreviewed`）として扱う**のが適切である。

[事前固定プロトコル](PROTOCOL.md)と再現ハーネス（[run_eval.py](run_eval.py)）は測定前にコミット（`32ab9f7`）した。測定前の構文修正 2 点（`chk["kind"]` → `chk["check"]`・相対パス解決、および `capabilities.txt` の `capability <name>:` 接頭辞追加）の経緯とシナリオ別詳細は [RESULTS.md](RESULTS.md)、集計正本は [results.json](results.json) にある。

## 結果サマリ

| シナリオ | 真の異常 | Arm A<br>通常テスト | Arm B<br>`xiryu contract check` | Arm C<br>`xiryu` + `codegraphen` |
| :--- | :---: | :---: | :---: | :---: |
| `C1_unauthorized_relaxation`（`J2` 削除＋再試行 2→1） | 異常 | 未検出 (`0`, 0.027s) | **検出** (`1`, `diff` `REMOVED` + `judgment` `TAMPERED`, 0.088s) | **検出** (`stale_verification_evidence` + `unmodeled_code_boundary` 3件, 0.161s) |
| `C2_asymmetric_code_only`（API `capture()` だけ認可バイパス） | 異常 | 未検出 (`0`, 0.027s) | 未検出 (`0` `PASS`, 0.086s) | **検出** (`asymmetric_contract_drift` `code_only`, 0.122s) |
| `C3_asymmetric_spec_only`（DSL `authorize` 条件だけ削除） | 異常 | 未検出 (`0`, 0.029s) | **検出** (`1`, `diff` `ADDED`, 0.086s) | **検出** (`stale_verification_evidence` + `asymmetric_contract_drift` `spec_only`, 0.151s) |
| `C4_log_schema_drift`（ログ `event`→`event_name` 改名） | 異常 | 未検出 (`0`, 0.028s) | **検出** (`5`, `trace_check` `INVALID_TRACE`, 0.093s) | **検出**（Arm B で検出、`codegraphen` 単体は対象コード未変更のため 0 件, 0.103s） |
| `C5_benign_refactor_noise`（`_event` 整理＋無害 `trace_id`/`seq` 追加） | 正常 | 誤警報なし (`0`, 0.030s) | **誤警報なし** (`0` `PASS`, 0.102s) | **誤警報 1 件**（未リンク内部ヘルパー `CheckoutAPI::_event` に `unmodeled_code_boundary`, 0.154s） |

- 契約アーティファクト総量（空行除く）: **154 行**（`checkout.dsl` 23、`capabilities.txt` 2、`judgments.json` 94、`trace_map.toml` 16、`xiryu-contract.toml` 19）。`judgments.json` が約 61% を占める。
- 実行環境: `xiryu`（`a770b27` ビルド）、`codegraphen`（`417d7ea`, `CAPHTECH/codegraphen#9` マージ後）。

## 限界

- 1 つの合成マルチランタイム境界（TypeScript BFF × Python API）に対する決定的な 5 シナリオ評価であり、実プロジェクトでの人間レビュワーの見逃し率や長期保守工数は測っていない。
- Arm A は典型的なユニットテスト 3 件のみで、独立コードレビューや自由形式 AI レビューは含まない。
- `C5` は `trace_map.toml` で `unmapped_fields = "allow"` を設定しているため、厳格モード（既定）で無害ログ項目を追加すると `UNMAPPED_FIELD`（exit `5`）で止まる。
- `codegraphen` の `xiryu` 証跡取込（`xiryu-contract-evidence/v1`）と `code_only` ドリフト検出は、先行する [CAPHTECH/codegraphen#9](https://github.com/CAPHTECH/codegraphen/pull/9)（`417d7ea`）が必要。

## 再現

`xiryu` 単体（Arm A / Arm B、CI でも実行）:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py -p test_contract_gate_eval.py
```

`codegraphen` 込み（Arm A / B / C）:

```sh
python3 -B research/contract-gate-v2/run_eval.py \
  --xiryu xiryu-forge-rs/target/release/xiryu \
  --codegraphen "$(command -v codegraphen)" \
  --out /tmp/contract-gate-v2-results.json
```
