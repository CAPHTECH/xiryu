# 詳細結果（#381 複数ファイル・複数ランタイム v1→v2 契約ゲート評価）

集計正本: [results.json](results.json) / 事前固定条件: [PROTOCOL.md](PROTOCOL.md)

## 計測前の機械的修正の記録

事前固定コミット（`32ab9f7`）の後、本計測の実行前に `run_eval.py` に以下の 2 点の機械的バグが見つかったため、シナリオ内容・期待判定・`PROTOCOL.md` を一切変えずに修正した。

1. `xiryu contract check --json` の各チェック項目のキー名が `chk["kind"]` ではなく `chk["check"]` であったため参照を修正。また `cwd` を一時リポジトリに移すため相対 `--xiryu` パスを `Path.resolve()` で絶対パス化。
2. `CAPABILITIES_V1`（および `C1` の `capabilities.txt`）で必須の `capability <name>:` 接頭辞が抜けており、変更前の v1 ベースライン自体が `capability: ERROR (2)` になっていたため、`capability happy_path:` / `capability two_retries:` を付与。

修正後、全 5 シナリオで Arm C セットアップの `evidence_v1_rc = 0`、`index_rc = 0`、`ingest_rc = 0`（`files: +4 ~0 -0` = `checkout.ts` / `payment.py` / `test_checkout.py` / `checkout.dsl`、`records=9 distinct_symbols=6`）を確認して採点した。

## シナリオ別内訳

### `C1_unauthorized_relaxation`（異常: `J2` 削除＋再試行 2→1）
- **Arm A**: exit `0`（OK、0.027s）— 既存ユニットテストは 1 回再試行のみなので素通り。
- **Arm B**: exit `1`（`FAIL`, 0.088s）— `check: VERIFIED (0)`, `capability: SATISFIED (0)`, `structure: PASS (0)`, `diff: REMOVED (1)`, `judgment: TAMPERED (1)`, `trace_check: CONFORMS (0)`。
- **Arm C**: `diff_ingest_rc = 0`、`codegraphen_detected_alone = true`（+0.073s, 合計 0.161s）
  - `diff-impact`: `custom:stale_verification_evidence`（`contracts/checkout.dsl` sha256 不一致）＋ `custom:unmodeled_code_boundary` 3 件（`__init__`, `check_idempotency`, `_event`）
  - `audit`: `custom:stale_verification_evidence`

### `C2_asymmetric_code_only`（異常: API `capture()` だけ認可バイパス）
- **Arm A**: exit `0`（OK、0.027s）— `idle` からの拒否テストだけでは `requested` からのバイパスを検出できず。
- **Arm B**: exit `0`（`PASS`, 0.086s）— 仕様・判断・ログのどれも未変更のため全 6 チェック通過（構造的盲点）。
- **Arm C**: `codegraphen_detected_alone = true`（+0.036s, 合計 0.122s）
  - `diff-impact`: `custom:asymmetric_contract_drift`（`code changed since last xiryu evidence ingest: CheckoutAPI::capture changed while recorded target_code_sha256 no longer matches current source`）

### `C3_asymmetric_spec_only`（異常: DSL `authorize` 条件だけ削除）
- **Arm A**: exit `0`（OK、0.029s）— 実装未変更のため当然通過。
- **Arm B**: exit `1`（`FAIL`, 0.086s）— `diff: ADDED (1)`（他の 5 チェックは通過）。
- **Arm C**: `diff_ingest_rc = 0`、`codegraphen_detected_alone = true`（+0.065s, 合計 0.151s）
  - `diff-impact`: `custom:stale_verification_evidence` ＋ `custom:asymmetric_contract_drift`（`spec changed, code untouched: xiryu-diff ADDED affected action (authorize) linked to CheckoutAPI::authorize, which is not in diff targets`）
  - `audit`: `custom:stale_verification_evidence`

### `C4_log_schema_drift`（異常: ログ `event` → `event_name` 改名）
- **Arm A**: exit `0`（OK、0.028s）— ログ形式のテストがないため通過。
- **Arm B**: exit `5`（`INVALID_TRACE`, 0.093s）— `trace_check: INVALID_TRACE (5)`（他 5 チェックは通過）。
- **Arm C**: `detected = true`（Arm B 側で検出；`codegraphen_detected_alone = false`、対象ソースコード未変更のため +0.010s、合計 0.103s）。

### `C5_benign_refactor_noise`（正常: `_event` 整理＋無害 `trace_id`/`seq` 追加）
- **Arm A**: exit `0`（OK、0.030s）— 誤警報なし。
- **Arm B**: exit `0`（`PASS`, 0.102s）— 全 6 チェック通過、誤警報なし（ただし `trace_map.toml` は `unmapped_fields = "allow"`）。
- **Arm C**: `codegraphen_detected_alone = true`（+0.052s, 合計 0.154s）
  - `diff-impact`: `custom:unmodeled_code_boundary` 1 件（`CheckoutAPI::_event` に `corresponds_to` リンクと有効証跡なし）
  - `audit`: 0 件

## 事前固定の判断基準への当てはめ

1. **Arm B（`xiryu contract check --base-ref`）**:
   - `C1`・`C3`・`C4` をすべて検出し、`C5` で誤警報 0 件 → **推奨維持条件を満たす**。
   - ただし `C2`（仕様・ログの外側のコード単独変更）は検出できない点を明示し、単体でコード正当性まで保証するとは主張しない。
2. **Arm C（`xiryu` + `codegraphen`）**:
   - `C2`（`code_only`）と `C3`（`spec_only`）の両方で `asymmetric_contract_drift` を出し、`C1`・`C3` で `.dsl` に対する `stale_verification_evidence` を出した → **非対称ドリフト検出での併用価値を確認**。
   - 一方で `C5` の内部ヘルパー変更に `unmodeled_code_boundary` が出た → **適用範囲を狭める条件に該当**。`unmodeled_code_boundary` は CI を止める強制ゲートにはせず、レビュー時の確認候補（`ReviewStatus::Unreviewed`）に留める。
3. **保守コスト**:
   - 契約アーティファクトは空行除く **154 行**（うち `judgments.json` が **94 行**）。全機能に義務化せず、決済・認可・移行など変化が遅く事故コストの高い境界に絞って配置する方針と整合する。
