# DSFLから実装を検査するプロパティベーステスト

`xiryu conformance --pbt 新規ディレクトリ` は、宣言的DSFLの操作を実装に送り、応答を観測するたびに次の操作を選びます。操作列を手で書かずに、状態遷移と `forbid` を検査できます。実装側には既存の [stdio ドライバー](conformance-driver.en.md) と観測マッピングを用意します。反例の縮小ではプロセスを複数回起動するので、毎回同じ初期状態に戻せる隔離環境を使ってください。

SDKから別の作業ディレクトリで再実行するときは、独自ドメインのTOMLを絶対パスで指定してください。対象操作を試す前に初期状態で違反しても、適合性検査は終了1となり、変異検出には数えません（`not_attempted`）。

## paymentで試す

ビルド済みのリポジトリのルートで実行します。CaDiCaLをPATHに置いてください。2番目の実行では、再試行を1回しか認めない実装を意図的に指定しています。

```sh
x=xiryu-forge-rs/target/release/xiryu
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
d="python3 -B examples/conformance/payment/payment.py"
w=$(mktemp -d)
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --pbt "$w/good" \
  --episodes 100 --depth 12 --seed 7 --require-action-coverage
"$x" conformance --domain workflow "$s" "$o" --cmd "$d 1" --pbt "$w/bad" \
  --episodes 100 --depth 12 --seed 42 --shrink-budget 30
# 直前のコマンドは終了コード1。正常実装で反例を再実行する。
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --plan "$w/bad/regression.json"
```

1. 正常実装では `CONFORMS`（終了コード0）。今回のseed 7では100回の初期化、1,153操作、4つの禁止条件を検査しました。909操作を受理し、244操作を拒否しました。観測から一意に確認できた遷移は43種類です。
2. 上限を1にすると `ENABLED_REJECTED`（1）。seed 42では5操作の反例が得られ、7回の追加実行で次の4操作に縮まりました。2回目の再試行を受け入れるべき状態で拒否しています。
3. 保存した4操作を正常実装で再生すると `CONFORMS`（0）になります。

```text
submit_payment → dispatch_async_checks → retry_gateway_timeout → retry_gateway_timeout
```

各言語の[テストランナー](../sdk/README.md)でも、環境変数 `XIRYU_SUITE` に `"$w/bad/regression-suite.json"` を指定すれば、同じ反例を実行できます。サンプルのドライバーによっては、探索中に選ばれた全操作には対応していません。

## 未探索の操作と生存変異を調べる

操作を幅広く試すときは `coverage`、既存テストを通過した変異実装で特定の操作を調べたいときは `mutation` を選びます。既定の `random` も引き続き使えます。

```sh
x=xiryu-forge-rs/target/release/xiryu
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
d="python3 -B examples/conformance/payment/payment.py"
w=$(mktemp -d)
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --pbt "$w/coverage" \
  --pbt-strategy coverage --episodes 12 --depth 12 --seed 7
"$x" conformance --domain workflow "$s" "$o" --cmd "$d 1" --pbt "$w/mutant" \
  --pbt-strategy mutation --mutation-action retry_gateway_timeout \
  --reference-cmd "$d" --episodes 12 --depth 12 --seed 7
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --plan "$w/mutant/regression.json"
```

1. `coverage` は正常実装で終了コード0。seed 7の12エピソードでは、操作前の状態21種類、状態と操作の組み合わせ85種類、適用を確認した遷移41種類を観測しました。
2. `mutation` は上限1の実装で6操作目に違反を検出します（終了コード1）。同じ操作列を正常実装が通過し、変異実装でも違反を再現できると `pbt.mutation.status` が `detected` になります。
3. 4操作に縮めた回帰テストを正常実装で再生すると終了コード0です。

### 操作の選び方

`coverage` は状態ごとに操作の試行回数を記録し、未試行の操作や試行の少ない操作を優先します。直前に受理された操作が無効になった直後にも再試行します。`mutation` は加えて、指定操作を新しい状態で優先的に試し、拒否すべき場合も検査します。状態が一意に分からなければ両方式とも従来のランダム選択に戻ります。`coverage.guidance` は誘導に使った状態数・組み合わせ数・操作数で、実装コードの行網羅率や全経路の網羅率は表しません。

### 結果の読み方

`--cmd` に変異実装、`--reference-cmd` に元の実装、`--mutation-action` に変異箇所に対応する公開操作名を指定します。変異の作成と操作名の対応付けは利用者側で行います。比較対象を分離し、それぞれのビルドや変異IDを記録してください。`random` と `coverage` にも `--reference-cmd` を指定できます。

| `pbt.mutation.status` | 判定 |
|---|---|
| `detected` | 元の実装が通過し、新しい変異プロセスで同じエピソード・手順・違反を確認 |
| `survived` | 試した範囲では適合。等価性は未確認 |
| `not_attempted` | 指定操作を試せなかった |
| `inconclusive` / `unconfirmed` | 検査未完了、実装エラー、再現失敗など。検出数には含めない |

終了コードは対象の適合性を示すため、1だけで変異を検出したとは判断できません。元の実装が同じPlanを通らない場合やプロセス異常は終了コード2です。`reference.json` は元の実装の結果、`confirmation.json` は違反を再確認した結果です。`--shrink-budget 0` でも比較と確認は実行します。縮小した反例も公開前に元の実装で検査します。前のエピソードの状態を持ち越す不具合など、単独では再現できない場合は `plan.json` 全体を使ってください。

[16変異の比較実験](../research/guided-pbt/README.md)では、最初の4エピソードで変異誘導型が最も多く検出し、1秒の枠全体ではカバレッジ誘導型が最多でした。

## どの性質を検査するか

- 観測と整合する状態のうち、少なくとも1つで有効な操作を優先し、未適用の操作や無効な操作も試します。実装が操作を受理したらガードと効果を、拒否したら状態が変わっていないことを確認します。すべての候補状態で実行可能なら、拒否自体を違反とします。この受理義務が実装の契約に合う場合に使ってください。
- 初期化直後と各応答の適合確認後に `forbid` を評価します。候補状態がすべて禁止状態なら `FORBID_REACHED`（1）、禁止状態と安全な状態が混在すれば `PROPERTY_UNCERTAIN`（3）で止まります。後者では観測項目を見直してください。禁止条件が0件の場合も遷移の適合性は検査します。
- `--require-action-coverage` を指定すると、駆動可能な操作に一度も適用できなかったものが残る場合は終了コード3です。観測マッピングの不成立は5、起動・通信エラーなどは2です。

## 記録と再現

出力先の親ディレクトリは先に作成し、実行ごとに新しい名前を指定します。追加の `--json-out` はこのディレクトリの外を指定します。

| ファイル | 用途 |
|---|---|
| `report.json` | `settings.seed`、`plan.results` の観測列、`coverage.plan` の遷移数、`pbt.properties` の禁止条件数、`pbt.shrink` の縮小結果 |
| `plan.json` / `suite.json` | 実際に試した全操作列とSDK用設定。CLIで直接再生するときは必要に応じて `--require-action-coverage` を再指定 |
| `failure.json` | 1つのエピソードで違反を検出したときの元の操作列。初期化時の違反なら0操作。比較時は検出を確認した場合のみ保存 |
| `regression.json` / `regression-suite.json` | 再現を確認できた反例とSDK用設定。探索全体の操作網羅条件は付けない |

`--shrink-budget` は縮小時に対象実装を追加起動する回数の上限です。既定は30、0で無効、確認には2以上を指定します。元の違反を別プロセスで2回確認し、末尾の操作を残して1操作ずつ削除します。16操作以上ではその前に、確認後の残り予算の半分を上限として連続した区間の削除を試します。違反理由、最後の操作、観測値、候補状態の標本が2回とも一致した削除だけを採用します。禁止条件違反では該当する式と共通の状態も照合します。最短性は保証しません。再現できなくても元の違反は終了コード1のままです。再実行でドライバーが異常終了すると元の報告に `replay_error` を記録し、CLIは2を返します。

縮小の試行ごとに実装を起動し直し、検査予算も初期化します。同じコマンド内で仕様とドメイン定義が単独で完結し、入力に変更がない場合は、変換検証済みのモデルを再利用します。`include` や `extends` がある場合は毎回再検証します。縮小中に元の仕様ファイルや観測ファイルを書き換えると、終了コード2で停止します。元の違反は `report.json` に残ります。

seedだけでは実装の応答や外部状態の変化を固定できません。回帰テストには保存したPlanを使います。モデルや観測定義が変わったら再生成してください。SDK用設定では仕様と観測ファイルに絶対パスを使うため、別の環境に移す際はパスを調整します。SDKではスイート全体の制限時間が既定で30秒です。長い操作列ではスイート設定の `timeout` を整数秒（1〜3,600）で指定してください。

対象は直列の操作列です。任意の数値や文字列の生成、並列実行、活性の検査は対象外です。通過した範囲は観測した振る舞いに限られます。要求自体の不足は[独立した要求との照合](requirement-diagnosis.ja.md)で調べてください。
