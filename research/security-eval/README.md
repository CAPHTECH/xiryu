# セキュリティ検証ユースケースの実効性・限界・費用評価（Issue #406）

M1〜M3（`#398`–`#405`）で整備したセキュリティ検証群（コード論理・並行 TOCTOU・複数社 API・OpenAPI・K8s RBAC / AWS IAM・上位ガバナンス）に対する再現可能な合成評価です。

**結論（[RESULTS.md](RESULTS.md) / [results.json](results.json)）:**

- **欠陥検出 `9 / 9`・フェイルクローズ `2 / 2`（exit `2`）・正常対照誤警報 `0 / 4`・既知盲点 `3 / 3`（設計通り exit `0` 素通り）**、合計実行時間 **0.8177 秒**。
- **効く領域**: 複数リソース／複数ランタイムの合成条件（多段 RBAC/IAM 昇格、IdP×決済×自社の Fail-Open、遅延同期による PII 復活、並行 TOCTOU）、明示的な認可抜け（BOLA）、仕様・判断台帳の無断緩和、未計装のモック通過（`trace attest`）。
- **効かない領域（必須併用ツール）**: 暗黙タイミング/エラー差（`M01`）、SQLi/XSS 等のテイント脆弱性（`M02` → **SAST / Fuzzing**）、ログ未記録バイパス（`M03` → **WORM ログ・強制プロキシ・独立レビュー**）、単一リソースの網羅的 IaC/CVE スキャン（→ **Checkov / Trivy**）。

## 既存ツール・平文チェックリストとの棲み分け

| 領域 | 主担当ツール | xiryu の役割（補完関係） |
| :--- | :--- | :--- |
| テイント（SQLi/XSS）・危険 API・秘密鍵 | **SAST**（CodeQL / Semgrep） | 対象外（`M02`）。認可ロジックや状態遷移と併用 |
| 単一リソース IaC 設定規約・CVE | **Checkov / Trivy / OPA** | 対象外。合成条件（SG CIDR 和集合、多段 RBAC/IAM、OpenAPI 継承）に `guard` を使う |
| クラッシュ・パーサ不具合 | **Fuzzing / DAST** | 対象外。`conformance` で認可・並行 TOCTOU 論理を検査 |
| メモリ安全性・境界・所有権 | **言語型システム / Verus 等** | 対象外。言語外・複数ランタイム契約境界を扱う |
| 単一散文仕様書の欠陥洗い出し | **平文チェックリスト / 人間レビュー** | 盲検比較 2 本で優位差未確認。合意契約の機械再検査・`diff`・`judgment`・`trace check` で残す価値がある時に使う |

## 限界

- すべてリポジトリ内の決定的フィクスチャに対する合成評価であり、実運用リポジトリでの人間レビュー工数・誤警報率・モデル作成時間は測定していない。
- 競合セキュリティ製品の検出件数との直接比較ベンチマークは含まない。

## 再現

```sh
python3 -B research/security-eval/run_eval.py \
  --xiryu xiryu-forge-rs/target/release/xiryu \
  --out /tmp/security-eval-results.json
```
