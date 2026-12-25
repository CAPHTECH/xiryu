# xiryu 0.11.0

仕様健全性・変更ドリフト・判断台帳・実行ログを 1 コマンドで検査する PR 契約ゲート（`xiryu contract check` / `contract/action.yml`）と、`trace check --map` の観測欠落・ログ仕様ドリフト検知、Kubernetes `guard` の実リポジトリ導入摩擦解消・複数リソース相互作用検査を追加しました。既存のコマンド、終了コード、スキーマは後方互換で、破壊的変更はありません。

## 主な追加機能

### PR 契約ゲート（`xiryu contract check` / `contract/action.yml`）

`xiryu-contract.toml`（スキーマ `xiryu-contract/v1`）に契約群を宣言し、`check`（DRAT 証明済み）、`capability`、`structure`、`--base-ref` による `diff` / `judgment --baseline` 照合、`trace check --map` をまとめて実行できます。`--evidence-out` が出力する `xiryu-contract-evidence/v1` は `codegraphen v0.12.3` が直接取り込めます（`ReviewStatus::Unreviewed` 維持）。

```sh
xiryu contract check examples/contract_gate/xiryu-contract.toml
```

詳しくは [contract-gate](../skills/xiryu/references/contract-gate.md) を参照してください。

### `trace check --map` の観測欠落・ログ仕様ドリフト検知

- テキストおよび `xiryu-trace-check/v1` JSON に、射影統計（入力・射影・スキップ件数、パーティション数）とモデルカバレッジ（観測済み／`unobserved_actions`・状態）を出力し、`Scope` / `unmodeled` に未観測範囲を明示します。
- `action` マップ時に遷移レコードが 1 件も一致しない場合（`NO_MATCHED_EVENTS`）および必須観測アクション欠落（`--require-action ACTION` / `require_actions`、`MISSING_REQUIRED_ACTION`）を終了コード `5` でフェイルクローズにします。

詳しくは [trace-check](../skills/xiryu/references/trace-check.md) を参照してください。

### `xiryu guard k8s` の実リポジトリ対応と複数リソース相互作用検査

- `k8s` パックで `DaemonSet` / `Job` / `CronJob` / `Pod` / `HorizontalPodAutoscaler` / CRD 等の未モデル化種別を `ERROR` で止めずにスキップしつつ、`NOTE`・`Scope`・`unmodeled` に必ず明示します（未モデル化種別のみのディレクトリは引き続き終了 `2` でフェイルクローズ）。
- 複数リソース相互作用の 4 チェック（`k8s.rolling-update-pdb`、`k8s.pdb-allows-disruption`、`k8s.ingress-service-backend`、`k8s.exposed-netpol-allow`）と `examples/guard/k8s_{safe,unsafe}/app.yaml` を追加しました。

詳しくは [docs/guard.en.md](guard.en.md) を参照してください。

### 実例・レシピ・導入指針・評価の追加

- **実ランタイム `trace-map` レシピ集とポリグロット契約照合デモ**: `examples/trace_check/recipes/`（OpenTelemetry OTLP JSON、`pino`、`log/slog`、`structlog`）および `examples/trace_check/polyglot/`（TypeScript BFF × Go API の単一契約照合＋`diff --json` による `code_refs` 影響抽出）。
- **AI エージェント運用 DSFL パックと監査例**: `examples/agent_ops/`（ツール権限・人間承認・リトライ冪等性＋JSONL ツール呼び出しログ照合）。自然言語のプロンプトインジェクション自体は未モデル化範囲として明示しています。
- **他手法・既存ツールとの棲み分け明文化**: 言語統合型（Blood / Rattle / Verus）、独立仕様言語（Quint / FizzBee / P 3.0 / Cedar）、既存リンター（Checkov / Trivy / OPA / Squawk）との使い分けと「xiryu を使わない場面」を [導入判断](dsfl-adoption.ja.md) と README に追記しました。
- **複数ランタイム v1→v2 契約ゲート評価（#381）**: [research/contract-gate-v2/README.md](../research/contract-gate-v2/README.md) に事前固定評価の結果（`xiryu` 単体で無断緩和・仕様単独変更・ログ項目改名を誤警報 0 件で検出し、コード単独変更は `codegraphen v0.12.3` 併用で補える一方、内部ヘルパー変更に `unmodeled_code_boundary` が出る点）を記録しました。

## 更新時の互換性

- 既存の CLI コマンド、終了コード、`xiryu-evidence/v1`・`xiryu-diff/v1` の既存項目、`action.yml`（`xiryu guard`）の契約は維持されています。
- `install.sh`、`install.ps1`、Guard Action の既定の使い方は変わりませんが、`xiryu --version` の出力は `xiryu 0.11.0` になります。
- 新規の `contract/action.yml` は `version: v0.11.0` を指定して利用してください。
