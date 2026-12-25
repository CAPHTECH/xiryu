# 複数ファイル・複数ランタイム v1→v2 契約ゲート評価プロトコル（事前固定）

Issue: [CAPHTECH/xiryu#381](https://github.com/CAPHTECH/xiryu/issues/381)

本文書は、測定・採点の**前に**評価対象・比較群・シナリオ・指標・判定基準を固定する事前登録プロトコルである。
測定後の結果（優位・劣位・誤警報を含む）はすべてそのまま `RESULTS.md` と `results.json` に記録し、[導入判断](../../docs/dsfl-adoption.ja.md) に反映する。

## 背景と問い

これまでの単一仕様書・単体ライブラリの盲検評価（[requirement-blind](../requirement-blind/README.md)、[requirement-impl](../requirement-impl/README.md)）では、平文チェックリストや通常テストに対する DSFL の優位差は確認されなかった。一方、未計測として残った問いは次の通りである。

> 複数ファイル・複数ランタイム（例: TypeScript BFF × Python API）に跨がる v1→v2 仕様変更で、PR 契約ゲート（`xiryu contract check`）およびコードグラフ連携（`codegraphen`）は、通常のユニットテストが素通りしがちな「合意判断の無断緩和・非対称変更・ログ仕様ドリフト」を、過度な誤警報ノイズなしに抑止できるか。

## 対象システム（合成マルチランタイム境界）

一時 Git リポジトリ内に、次の小規模な決済チェックアウト境界（v1 をタグ `v1` としてコミット）を構成する。

- `services/bff/src/checkout.ts`（TypeScript BFF: `submitOrder`, `confirmCapture`）
- `services/api/payment.py`（Python API: `check_idempotency`, `retry_auth`, `authorize`, `capture`）
- `tests/test_checkout.py`（Arm A 基準の通常ユニットテスト群: 正常系・二重決済防止・v1 の基本認可経路を検証）
- `contracts/checkout.dsl`（`workflow` ドメイン、27 行前後、`#: src:` で上記 2 ランタイムの関数を参照）
- `contracts/capabilities.txt`（必須操作列）
- `contracts/judgments.json`（v1 で合意した確認済み判断 `J1`: 承認後キャプチャ可能、`J2`: 認証再試行 2 回許可）
- `contracts/trace_map.toml`（`xiryu-trace-map/v1`、必須観測アクション `submit_order`, `verify_idempotency`, `authorize`, `capture`）
- `xiryu-contract.toml`（`xiryu-contract/v1`）

## 評価シナリオ（v1 → v2 変更 5 種）

各シナリオは `v1` から独立に分岐した作業ツリーで評価する。

| ID | 区分 | 変更内容 | 期待判定（真の異常か） |
| --- | --- | --- | --- |
| `C1_unauthorized_relaxation` | 異常 | `checkout.dsl`・`payment.py` で合意判断 `J2`（再試行上限 2 回許可）を `retry_auth` 上限 1 回へ無断縮小し、`judgments.json` から `J2` を削除（v1 ベースラインとの照合で発覚すべき無断緩和） | 検出すべき（異常） |
| `C2_asymmetric_code_only` | 異常 | `checkout.dsl`・`judgments.json`・`checkout.ts` は触らず、`services/api/payment.py` の `capture()` だけ変更（未認可状態でのバイパス分岐を追加） | 検出すべき（異常） |
| `C3_asymmetric_spec_only` | 異常 | `contracts/checkout.dsl` の `authorize` 遷移条件だけ変更（`idempotency_checked` 必須を撤廃）し、`payment.py` / `checkout.ts` の実装は未変更 | 検出すべき（異常） |
| `C4_log_schema_drift` | 異常 | 実装の挙動は正常のまま、構造化ログのアクション名フィールドを `event` → `event_name` に変更し、`capture` イベントが射影から脱落（サイレント素通りリスク） | 検出すべき（異常） |
| `C5_benign_refactor_noise` | 正常 | 外部契約を変えない純粋な内部整理（`payment.py` 内の定数名・ヘルパー整理と、ログへの無害な `trace_id` 項目追加のみ） | **検出しない（誤警報 0 が理想）** |

## 比較群（3 群）

- **Arm A（通常テスト基準）**: `python3 -m unittest tests/test_checkout.py` のみ（DSFL 契約ゲート・`codegraphen` なし）。
- **Arm B（`xiryu` 契約ゲート）**: `xiryu contract check xiryu-contract.toml --base-ref v1 --json --evidence-out <file>`（DRAT 証明済み `check` + `capability` + `structure` + `diff` + `judgment --baseline` + `#376` fail-closed `trace check --map`）。
- **Arm C（`xiryu` + `codegraphen`）**: Arm B に加えて、`v1` ベースラインで `codegraphen index` + `evidence --action ingest --format xiryu`（v1 `xiryu-contract-evidence/v1`）を済ませた状態から、変更後に `xiryu diff`（仕様変更時のみ）を取り込み、`codegraphen sync` + `codegraphen diff-impact --git-diff --json` + `codegraphen audit --json` を実行する。

## 事前固定の指標

各群 × 各シナリオで次を記録する。

1. **検出可否（C1〜C4）**: 終了コード非 0、または `codegraphen` の契約関連 `Obstruction`（`asymmetric_contract_drift` / `stale_verification_evidence` / `unmodeled_code_boundary`）として停止・警告したか。
2. **誤警報（C5）**: 非破壊な内部リファクタリング・無害ログ項目追加に対して失敗またはドリフト警告を出したか。
3. **診断の具体性**: `code_refs`・`affected_*`・`ReviewStatus::Unreviewed` 維持・`Scope`/`unmodeled` 明示の有無。
4. **運用コスト**:
   - 各シナリオの壁時計実行時間（秒）
   - 契約アーティファクトの追加行数（空行除く LOC: `.dsl`, `capabilities.txt`, `judgments.json`, `trace_map.toml`, `xiryu-contract.toml`）
   -Arm C での追加手順・環境要件

## 事前固定の判断基準（導入指針の見直し規則）

- **契約ゲートの推奨維持条件**: Arm B が `C1`・`C3`・`C4` をすべて検出し、かつ `C5` で誤警報を出さない（exit 0）。Arm C が `C2`（コード単独変更）または `C3`（仕様単独変更）で追加の検出価値を示す場合のみ、`codegraphen` 併用の推奨を明記する。
- **適用範囲を狭める条件**: Arm B または Arm C が `C5`（無害リファクタ・無害ログ追加）で誤警報を出した場合は、その条件を誤警報リスクとして `docs/dsfl-adoption.ja.md` とスキルに明記し、対象・オプションの推奨範囲を狭める。
- **見送り条件**: `C1`〜`C4` で Arm A に対する明確な上積みがない場合、PR 契約ゲートの推奨を見送る。

## 限界と非目標

- 本評価は決定的な合成ベンチマーク（1 システム・5 シナリオ）であり、人間の開発者が起こす確率的な見逃し率や長期保守工数は直接測らない。
- Arm A は典型的なユニットテストであり、熟練した人間レビュワーや別 AI による自由形式レビューは含まない。
- `C2`（コードのみ変更）はモデル外で実装が壊れるケースであり、`xiryu` 単体（Arm B）はログや `code_refs` の更新なしに静的差分だけでは検知できない可能性がある（その限界自体を実測する）。
- 単一仕様書の抜け漏れ検出数や単体 OSS ライブラリの過去修正ベンチマークは繰り返さない（既存評価で結論済み）。
