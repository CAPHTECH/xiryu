# xiryu 0.13.1

`v0.13.0` の公開後 E2E QA で検出した、`guard openapi` / `domain extract openapi` におけるネスト外部 `$ref` のフェイルクローズ漏れを修正したパッチリリースです。既存のコマンド、終了コード、スキーマに破壊的変更はありません。

## 主な修正内容

### OpenAPI 3.x のネスト外部 `$ref` フェイルクローズ化（PR #429）

- これまで `paths` や `components.securitySchemes` 直下の外部 `$ref` のみを拒否しており、`paths./a.get.responses."200".$ref` のような未モデル化サブツリー内の外部 URL が検査されず、認証・`servers` が正しければ `PASS`（exit `0`）を返していました。
- OpenAPI バージョン検証直後に非再帰（スタック式）の `reject_any_external_ref(doc)` を実行し、ドキュメント全体の非 `#/`・非文字列 `$ref` を `ExternalRefForbidden`（exit `2`）で拒否します。
- ローカル JSON Pointer（`#/...`）および JSON Schema の `properties` 直下に書かれた `"$ref"` というプロパティ名は誤拒否しません。
- 契約テスト（`openapi_spec.rs`）および block-style / flow-style の CLI 回帰テスト（`tests/test_openapi_guard.py`）を追加しました。

### テスト・公式サイト保守（PR #428・#429）

- `tests/archive_e2e.py` から、`v0.12.0` でネイティブ化済みの不要な `guard <SQL pack>` エントリを削除しました（PR #429）。
- 公式サイト（`site/`）の表記・リンクを `v0.13.0` へ更新しました（PR #428）。

## 更新時の互換性

- 既存の CLI コマンド、終了コード、`xiryu-evidence/v1`・`xiryu-diff/v1`・`xiryu-contract-report/v1`・`xiryu-guard/v1` スキーマは後方互換です。
- `xiryu --version` の出力は `xiryu 0.13.1` になります。
- `action.yml` および `contract/action.yml` は `version: v0.13.1` を指定して利用できます。
