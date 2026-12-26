# セキュリティ検証評価 測定結果（Issue #406）

集計正本: [results.json](results.json)（[PROTOCOL.md](PROTOCOL.md) に基づく再現実行）。

## サマリ

- 総ケース数: **18 件**（全件期待一致、合計ウォールクロック **0.8177 秒**）
- 欠陥検出 (`defect`): **9 / 9**
- フェイルクローズ拒否 (`fail_closed`): **2 / 2**（いずれも exit `2`）
- 正常対照の誤警報 (`benign`): **0 / 4**
- 設計上の盲点対照 (`blind_spot`): **3 / 3**（いずれも設計通り exit `0` で素通り＝xiryu 単独では検出不可）

## ケース別実測表

| ID | 区分 | 内容 | 期待 / 実測 rc | 時間 (s) | 対象 LOC | 判定行 |
| :--- | :--- | :--- | :---: | :---: | :---: | :--- |
| `S01` | `defect` | Code BOLA/IDOR serial conformance | `1 / 1` | 0.0273 | 42 | `[conformance] Result: CONFORMANCE_VIOLATED` |
| `S02` | `defect` | Parallel TOCTOU coupon double-redemption | `1 / 1` | 0.0230 | 14 | `[conformance] Result: CONFORMANCE_VIOLATED` |
| `S03` | `defect` | Mock-trap unexecuted guard (`trace attest`) | `4 / 4` | 0.1128 | 34 | `[trace] Result: UNATTESTED_SOURCE_EXECUTION (UNATTESTED_ACTION)` |
| `S04` | `defect` | Multi-vendor IdP × Pay × App fail-open | `1 / 1` | 0.0181 | 34 | `[xiryu] Result: VIOLATION` |
| `S05` | `defect` | Zombie PII resurrection via delayed sync | `1 / 1` | 0.0116 | 12 | `[xiryu] Result: VIOLATION` |
| `S06` | `defect` | OpenAPI 3.x unauth/admin/HTTP/query-apikey | `1 / 1` | 0.0472 | 47 | `[guard] Result: FAIL` |
| `S07` | `defect` | K8s RBAC multi-hop escalation to admin | `1 / 1` | 0.0492 | 84 | `[guard] Result: FAIL` |
| `S08` | `defect` | AWS IAM multi-hop + TF plan escalation | `1 / 1` | 0.0738 | 137 | `[guard] Result: FAIL` |
| `S09` | `defect` | Break-glass judgment baseline tampering | `1 / 1` | 0.0163 | 84 | `[xiryu] Result: TAMPERED` |
| `F01` | `fail_closed` | OpenAPI external `$ref` refused | `2 / 2` | 0.0017 | — | `[guard] Result: ERROR` |
| `F02` | `fail_closed` | AWS IAM `Condition` clause refused | `2 / 2` | 0.0015 | — | `[guard] Result: ERROR` |
| `B01` | `benign` | Correct BOLA implementation conforms | `0 / 0` | 0.0256 | 42 | `[conformance] Result: CONFORMS` |
| `B02` | `benign` | Waived intentional public `/health` probe | `0 / 0` | 0.0373 | 32 | `[guard] Result: PASS` |
| `B03` | `benign` | SCP-blocked AWS IAM safe directory | `0 / 0` | 0.0749 | 110 | `[guard] Result: PASS` |
| `B04` | `benign` | Governance unified contract gate PASS | `0 / 0` | 0.2531 | 34 | `[contract] Result: PASS` |
| `M01` | `blind_spot` | Unmodeled implicit timing/error side channel | `0 / 0` | 0.0119 | — | `[xiryu] Result: VERIFIED` |
| `M02` | `blind_spot` | Unmodeled SQLi taint string outside obs/spec | `0 / 0` | 0.0252 | — | `[conformance] Result: CONFORMS` |
| `M03` | `blind_spot` | Unlogged out-of-band bypass absent from JSONL | `0 / 0` | 0.0072 | — | `[trace] Result: CONFORMS` |

## 盲点ケース（`M01`–`M03`）の意味

- **`M01`（暗黙情報流）**: 1 トレース安全性検査（`check`）は、実行時間やエラー文言の微差による 2 トレース・ハイパープロパティ（ユーザー列挙など）を検出できない。
- **`M02`（モデル外 SQLi）**: 状態ガードだけ正しい実装が `obs.toml` 外のフィールドに `' OR 1=1--` のようなテイント文字列を持っていても、`conformance` は `CONFORMS` を返す。SAST（CodeQL / Semgrep）や DAST が必須。
- **`M03`（ログ未記録バイパス）**: 監査ログに残らない帯域外バイパスは `trace check` からは見えない。WORM 保管・強制プロキシ・`trace attest`・独立コードレビューを併用する。
