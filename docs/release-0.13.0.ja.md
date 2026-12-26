# xiryu 0.13.0

セキュリティ検証ロードマップ M1〜M5（Issue `#398`〜`#407`、PR `#410`〜`#419`）をすべて完了し、ネイティブの `guard openapi` / `guard k8s_rbac` / `guard aws_iam` パック、ゼロ Python の `security_protocol` テンプレート、宣言的 DSFL の記号的代入と 1 ステップ DRAT TV、`compose` 拡張、再現可能な 18 ケース評価、日英セキュリティ検証ページを追加しました。加えて、`action.yml` の `include` / `exclude` 入力、手続き的並行処理 PoC、`xiryu-contract.toml` のドッグフーディングを取り込んでいます。既存のコマンド、終了コード、スキーマは後方互換で、破壊的変更はありません。

## 主な追加機能・改善

### 宣言的 DSFL・セキュリティ基盤（M1: PR #410・#411・#412）

- **記号的代入とセル単位フレーム条件（`#399` / PR `#410`）**: 宣言的 DSFL で添字付き配列・マップへの記号的代入とセル単位フレーム条件に対応し、1 ステップ DRAT TV（`xiryu-kernel`）で両経路の等価性を検査します。
- **ゼロ Python `security_protocol` テンプレート（`#400` / PR `#411`）**: Fail-Open、境界バイパス、秘密情報漏えい、TTL リプレイなどを扱う組み込みテンプレートと `examples/security/` を追加しました。
- **`xiryu compose` 拡張（`#401` / PR `#412`）**: コンテナ変数および外部非決定アクションを合成モデルで扱えるようにしました。

### ネイティブ `guard` セキュリティパック（M2: PR #413・#414）

- **OpenAPI 3.x / API Gateway（`#403` / PR `#413`）**: `xiryu guard openapi` を追加。未認証エンドポイント、管理経路の無認証、空 `security: [{}]`、`x-amazon-apigateway-auth: NONE` 上書き、平文 `http://`、クエリ `apiKey` を検出し、外部 `$ref` は終了コード `2` でフェイルクローズします。
- **Kubernetes RBAC / AWS IAM 多段権限昇格（`#404` / PR `#414`）**: `xiryu guard k8s_rbac` と `xiryu guard aws_iam` を追加。単一ポリシーでは見えない多段昇格経路、ワイルドカード管理者、無制限 `iam:PassRole`、公開 trust ポリシーを検出し、未対応の `Condition` 句などは終了コード `2` でフェイルクローズします。

```sh
xiryu guard openapi examples/api/openapi_security/openapi_unsafe.yaml
xiryu guard aws_iam examples/guard/aws_iam_unsafe/iam_multihop_unsafe.json
xiryu guard k8s_rbac examples/guard/k8s_rbac_unsafe
```

### 実用シナリオパック・評価・公開ページ（M3〜M5: PR #415〜#419）

- **コード層論理セキュリティ（`#398` / PR `#415`）**: `examples/security/code_logic/` に BOLA/IDOR、並行 TOCTOU、モック等で未実行のガードに対する `trace attest`、`contract check` の例を追加しました。
- **複数社 API 連携 5 シナリオ（`#402` / PR `#416`）**: `examples/security/multi_vendor/` に Webhook 順序・TTL、OAuth 2.0 / OIDC IdP Mix-up、IdP × Pay × App の Fail-Open、削除済み PII 復活、API ドリフト（`diff --allow` + `judgment --baseline`）と鍵移行の例を追加しました。
- **組織ガバナンス・監査証跡（`#405` / PR `#417`）**: `examples/security/governance/` に Break-glass 職務分離、CI/CD リリース統制、`CODEOWNERS.example`、ソルバー不要の `--proof-bundle` / `--recheck-bundle` 監査例を追加しました。
- **再現可能な 18 ケース評価（`#406` / PR `#418`）**: `research/security-eval/` に評価規約・実行スクリプト・結果 JSON を追加（合成欠陥 `9/9`、フェイルクローズ `2/2`、正常対照誤警報 `0/4`、設計上の盲点対照 `3/3` が exit `0` で素通り、合計 0.82 秒）。盲点（暗黙タイミング差・SQLi 等のテイント・ログ未記録バイパス）を `docs/dsfl-adoption.ja.md`・`README*.md`・`skills/xiryu/SKILL.md` に明記しました。
- **公式サイトのセキュリティ専用ページ（`#407` / PR `#419`）**: `site/security/index.html` と `site/ja/security/index.html` を追加し、OAuth Mix-up の反例ステップ再生デモ、AWS IAM / OpenAPI の記録済み出力、既存ツールとの役割分担、18 ケース評価サマリを掲載しました（外部読み込み・WASM なし）。

### その他の改善（PR #397・#408・#409）

- **`action.yml` の `include` / `exclude` 入力（PR `#408`）**: `guard` アクションで対象 glob の上書き・除外を指定できるようになりました。
- **手続き的並行処理 DSFL PoC（`#316` / PR `#409`）**: Peterson の原子性仮定の隔離検証 PoC を追加しました。
- **ドッグフーディング（PR `#397`）**: リポジトリルートに `xiryu-contract.toml` を導入し、Action スモークに SQL `guard` と契約ゲートを組み込みました。

## 更新時の互換性

- 既存の CLI コマンド、終了コード、`xiryu-evidence/v1`・`xiryu-diff/v1`・`xiryu-contract-report/v1` のスキーマ、`action.yml`・`contract/action.yml` の契約は後方互換です。
- `xiryu --version` の出力は `xiryu 0.13.0` になります。
- `action.yml` および `contract/action.yml` は `version: v0.13.0` を指定して利用できます（ネイティブ `guard openapi` / `k8s_rbac` / `aws_iam` は `v0.13.0` 以降、SQL `guard` パックの Python 不要実行は `v0.12.0` 以降）。
- `xiryu check --domain sql_migration` や `xiryu domain check sql_migration`、`trace attest` などの委譲コマンドは引き続き Python 3.11+ が必要です。
