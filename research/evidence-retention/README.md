# 契約の証跡を取り込むと何が残るか（#479）

[証跡の契約](../../docs/evidence-bridge.en.md)にある codegraphen 0.17.0 の記録を踏まえ、
モデル検査と実装照合の結果が違う場合も含めて 0.20.0 の保存内容を調べた。
調査対象は SQLite の `hg_evidence.witness_json` と `review_status` および
`diff-impact` の警告。ほかの保存先や別バージョンは確認していない。

## 手順

リポジトリ直下、Linux、Python 3.11 以上、Git、CaDiCaL、ビルド済みの
release バイナリ（xiryu 0.15.0）を使用する。codegraphen 0.20.0 は
この追試だけで PATH に必要。xiryu の通常の検査には不要。

```sh
python3 -B research/evidence-retention/check.py
```

[スクリプト](check.py)は一時ディレクトリに[決済例](../../examples/conformance/payment)を
コピーし、実行を許可するケースでは同梱の Python ドライバーを起動する。
`payment.py#payment` を参照する契約のレポートと `--evidence-out` で生成した原本を照合し、
各ケース専用 DB で `sync`、`evidence --action ingest --format xiryu` の順に実行する。
版情報と7行の比較結果が出て、下表どおりであれば終了値0。実験用の DB と原本は
終了時に破棄する。各原本の保持が必要な実運用にはこの一時保存手順を使わない。

## 原本と取り込み後の差

| 条件 | 契約判定 / 終了値 | conformance_status | runtime_grounding | 保存後の status |
|---|---|---|---|---|
| モデルのみ | PASS / 0 | null | none | VERIFIED |
| 2回の再試行を許す実装 | PASS / 0 | PASS | conformance | VERIFIED |
| 実装だけ上限1回 | FAIL / 1 | FAIL | none | VIOLATION |
| 実行許可を省略 | ERROR / 2 | 原本なし | 原本なし | 取込なし |

- 先頭3件ともモデル検査は VERIFIED。各1行に `unreviewed`、`scope_kind=unbounded_proof`、
  `kernel_certified=true`、`bound_steps`、仕様のハッシュが残った。実装不一致の
  VIOLATION でもモデルの保証範囲は同じで、保存後の status だけでは原因を特定できない。
- 原本にある `grounding`、`exit_code`、`conformance_status`、`stages`、
  `shared_frontend`、`assumptions` はすべての行で欠落。モデルのみと照合成功では
  保存された witness の JSON オブジェクト全体が一致した。共有フロントエンドに関する
  前提や、確認した実行範囲を知るには原本とレポート、実行時の Plan を参照する。
- `--allow-exec` の省略は契約の受付段階でエラーとなり、新しい証跡は生成されない。
  ここでは毎回未使用の保存先を指定した。前回分の証跡を今回の判定には使えない。

## 変更後のレビュー候補と実際の照合

成功時と同じ入力一式を、変更ごとに独立した一時 Git リポジトリにコミットした。
成功時の原本を取り込み、1箇所だけ変更して再度 `sync` し、
`diff-impact --git-diff HEAD` の警告と、新しい実装照合の結果を分けて記録した。

| 変更 | 警告（いずれも unreviewed） | 再照合 / 終了値 |
|---|---|---|
| 仕様だけ再試行上限2回から1回へ | custom:stale_verification_evidence | FAIL / 1 |
| 実装だけ再試行上限2回から1回へ | custom:asymmetric_contract_drift | FAIL / 1 |
| Python の比較式の limit を括弧で囲む | custom:asymmetric_contract_drift | PASS / 0 |

仕様のハッシュ不一致は以前の証跡が古いことを示す。コード変更の警告は、
意味を保つ整理でも発生した。いずれもレビュー対象を選ぶ手掛かりであり、
不一致の確認には現行の仕様と実装で検査を再実行する。合格が示すのは
固定 Plan の操作列と観測項目に限られる。
