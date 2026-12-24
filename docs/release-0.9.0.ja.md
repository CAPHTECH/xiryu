# xiryu 0.9.0

モデルの名前のまま実行ログを検証できるようになり、実装の検査の多くが Python なしで動くようになりました。更新の前に「更新で変わること」を確認してください。

## 実行ログを、モデルの名前のまま検証する

`trace check --domain` は、宣言的 DSFL の状態名と操作名で書いたログを読みます。`.xry` への変換も `obs.toml` も要りません。チェックアウトのルートで実行します。

```sh
xiryu trace check --domain state_machine --jsonl \
  examples/trace_refine/approval.dsl examples/trace_check/approval_paid.jsonl
xiryu trace check --domain examples/declarative/order_flow.toml --jsonl \
  examples/declarative/order_unsafe.dsl examples/trace_check/order_not_reserved.jsonl
xiryu trace check --domain state_machine --jsonl \
  examples/trace_refine/approval.dsl examples/trace_check/approval_not_audited.jsonl
```

順に CONFORMS（0）、PROPERTY_VIOLATED（1）、INVALID_TRACE（5）です。5は、ログにモデルにはない動きがあることを示します。`check --domain` が出した反例も `--from-cex` で読めます。確かめるのは、渡したログの1回の実行だけです。詳しくは [trace check の説明](../skills/xiryu/references/trace-check.md)を参照してください。

## 更新で変わること

|対象|変わる動作|対処|
|---|---|---|
|`install.sh`、`install.ps1`|以前に保存したスクリプトは、0.9.0 の配布ファイルを拒否する|最新のスクリプトを取得する|
|Guard Action|古いコミットに固定したまま `version` だけを `v0.9.0` にすると失敗する|Action の参照も更新する|
|操作がなく `trans` だけの宣言的 DSFL|仕様の誤り（終了2）になる。何もしない動きを自動で足すドメインでは、違反を見逃して VERIFIED になることがあった|エラーが示す `action any: havoc ...` の行を足す|
|`conformance`、`distinguish`、`test` の計画と診断|オプション名の省略形を受け付けない。エラー文言の一部も変わる|正式なオプション名を使う|
|出力先|コマンドが読む入力ファイルを指定すると、上書きせずに終了2で止まる|別の出力先を指定する|
|`check --domain --json`|`step`、`role`、`action` などの名前の変数を、反例の `variables` にまとめる|これらの名前を使うモデルだけ、読み取り方を変える|

## 導入と実行

- 配布ファイルに Python のソースとスキルを同梱しました。`install.sh`、mise、`install.ps1` のどれで入れても、リポジトリを複製せずに使えます。
- `conformance`、`distinguish`、`test plan`、`test triage`、`test diagnose` は Python なしで動きます。検査する実装やドライバーが Python の場合は必要です。`trace refine`、`trace attest`、`test source`、`test mutate`、`test rank`、SQL の `guard`、Python の DSFL には、Python 3.11 以上が必要です。
- 中断すると、起動したソルバーや実装を終わらせ、一時フォルダを消します。強制終了した場合は残ることがあります。

## 使いどころの見直し

[導入判断](dsfl-adoption.ja.md)に、効果があった使い方と、なかった使い方をまとめました。状態、操作順、権限、再試行が関わる機能では、[実装の前に小さなモデルで要求を固める](../skills/xiryu/references/requirements-first.md)ことを勧めます。検出数を増やすためだけにモデルを書くことは勧めません。過去の修正を使った評価では、ほとんどの対象で追加検出が0件でした。
