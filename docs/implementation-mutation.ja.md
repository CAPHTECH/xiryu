# 実装変異から要求とテストを見直す

`xiryu test mutate` は Python または Rust の指定関数に一か所ずつ変更を加え、
通常テスト、独立要求から生成した固定 Plan、原本で生成した PBT の検出集合を比較します。
固定 Plan を通った変異について、[診断](requirement-diagnosis.ja.md)の候補を
同じ変異群で再評価します。要求、設計、観測定義を上書きしません。

ビルド済みのチェックアウトで Python 3.11 以降と CaDiCaL を使用します。
信頼できる小さなテスト専用プロジェクトで実行してください。コピーはソースの編集を分離します。
ドライバー、ビルド、テストの外部通信やファイル操作は制限しません。
毎回初期化できる使い捨ての環境を使い、実データを指定しないでください。

## Python の例

リポジトリのルートから実行します。出力にはプロジェクト外の新しいディレクトリを指定します。

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment
w=$(mktemp -d)
"$x" test mutate --project "$p" --source payment.py --function step --unit unit.py \
  --domain workflow --req "$p/first_retry.txt" --out "$w/run" \
  examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml
```

この例の終了コードは3です。最初の要求は初回リトライの達成だけを対象にします。
`report.json` の `baseline.detected` では通常テストと固定 Plan は各1/5、
PBT は5/5です。反例には、不正な状態更新、回数上限での誤受理、許可された
再試行の拒否が含まれます。最初に境界検査だけを加えた案には未判定が残ります。
`must_enable` の追加で4/5、さらに境界検査を加えると5/5になります。
`review.selection` はこの例で採用を検討する Plan、要求ファイル、境界操作、
観測ファイルを示します。パスは出力先を基準とし、要求と観測の null は元の入力を使う意味です。

再生前に、生成された条件が業務上必要か、条件が一つの観測状態に限定されていないかを
確認します。採用の判断には別のテストや未使用の変異も使ってください。
この例では次の再生が原本で CONFORMS、終了0になります。

```sh
plan=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["review"]["selection"]["plan"])' "$w/run/report.json")
"$x" conformance --domain workflow examples/api/payment_v2_design.dsl \
  examples/api/payment_diff_obs.toml --plan "$w/run/$plan" --check-properties \
  --cmd "python3 -B $p/payment.py"
```

## Rust の例

[構文解析用の依存](../scripts/source_review/requirements.txt)をインストールした Python を
`XIRYU_PYTHON` で指定し、Cargo の依存を取得済みにします。例の SDK の build.rs は
テスト定義を参照するので `XIRYU_SUITE` を絶対パスで渡します。

```sh
p=examples/conformance/payment
w=$(mktemp -d)
XIRYU_SUITE="$PWD/sdk/contracts/payment.json" xiryu-forge-rs/target/release/xiryu test mutate \
  --project sdk/rust --source src/bin/payment.rs --function step --bin payment \
  --domain workflow --req "$p/first_retry.txt" --out "$w/run" \
  research/sdk-runtime/retry.dsl examples/api/payment_diff_obs.toml
```

共通の3操作に限定したモデルで固定 Plan は1/3、PBT は3/3、候補の再評価後は
3/3、終了3です。通常テストは指定していません。両言語で共有する変異を独立した
別種の不具合として合算しないでください。

## 対象と予算

- `--source` は `--project` からの相対パスです。関数名が重複する場合は
  対象を分離してください。Python は標準 AST、Rust は Tree-sitter で位置を特定します。
  整数を想定した比較の等号変更、厳密比較の右辺の1移動、1の加減算代入の無効化、
  Python の真偽値代入の反転を扱います。すべての式やマクロ展開は対象にできません。
- Python はコピーしたソースまたは相対指定の `--driver FILE` を `-B` で起動します。
  Rust は各コピーで Cargo の locked、offline ビルドを行い、個別の target から起動します。
  作業ツリー内の .git、.venv、target、node_modules、Python キャッシュはコピーしません。
  ドライバーは CLI の作業ディレクトリで動くため、データはコピーしたファイルの位置から参照します。
- 任意の `--unit FILE` はコピー内の Python アダプターです。コピーのルートで実行し、
  成功は `{"status":"pass"}` と終了0、実際の検査違反は
  `{"status":"failed","test":"検査名"}` と終了1を返します。
  [例](../examples/conformance/payment/unit.py)のように、異常終了を検査違反に変換しないでください。
- 既定はソース順で `--limit 8`（最大100）、`--seed 7 --episodes 8 --depth 12` の
  coverage 探索、`--rounds 3`（最大10、0で比較のみ）です。`--timeout 30` は
  ドライバーの応答と通常テスト、`--build-timeout 180` は各 Cargo ビルドの秒数です。
  実行全体の制限時間ではありません。コピーは一時領域に比較終了まで保持します。

## 結果の解釈

1. `xiryu-mutation/v1` の `variants` は位置、差分、ソース SHA-256、Rust のバイナリ
   SHA-256、各判定と時間を保持します。違反は別プロセスで再実行し、同じ検査名または
   違反内容と観測履歴が一致したときだけ killed とします。survived は実行した範囲に
   限ります。行の実行、未到達や等価性は判定しません。
2. `baseline.comparable` は全手法で killed または survived の変異の共通集合です。
   ビルド失敗、タイムアウト、実装エラー、不一致や未判定は除外し、空集合の率は null とします。
   `scores` は各集合の検出数をこの分母で割った値です。併用は和集合、`additional_to_unit`
   は通常テストに固定 Plan と PBT を加えた差集合、`additional_to_fixed` は固定 Plan に
   PBT を加えた差集合です。`gain_over_unit` と `gain_over_fixed` はそれぞれの追加検出数を
   共通分母で割った値です（例ではともに 0.8、80ポイント増）。通常テストを省略すると
   `additional_to_unit` と `gain_over_unit` は null です。
3. `review.rounds` は固定 Plan の生存変異について診断します。再現できた拒否から
   `must_enable`、ガード違反から境界検査、`--suggest-obs` 指定時には隠れた変数と
   対応する無視パスから観測候補を試します。モデルにない状態や禁止条件は推測しません。
   `round-N/diagnosis/report.json` から反例、操作列、要求を追跡できます。
4. 候補は原本の通過、同一の比較群で未判定なし、既存検出の維持、追加検出ありを
   すべて満たす最初の案を次の試行に使います。候補が尽きるか上限に達したら終了します。
   最適性や他の実装への一般化は保証しません。候補を初期スコアに加算しません。
5. 固定 Plan が列挙対象をすべて検出し打ち切り・除外がなければ終了0です。
   レビュー対象、除外、打ち切りがあれば終了3、引数・原本・入力の異常は終了2です。
   改善候補が全件を検出しても、初期検出が不十分な場合の終了3は維持します。

## 改善案の選択に使わなかった変異で測る

Python の例に `--holdout-lines 23,26,29` を加え、新しい出力先で実行します。
25行目の2変異だけで候補を選びます。残る3件では初期の固定 Plan が1件、
選択後が3件、PBT が3件を検出します。終了3です。

- 結果を見る前に、変異を予約する行番号をカンマで区切って指定します。番号は置換開始位置の
  1始まりの行です。同じ行の変異はまとめますが、複数行の式や別の行の同種の故障は
  自動ではまとめません。`--limit` は分割前に適用します。指定行に対象がない場合、
  開発用が空の場合、両群に同じ変異後のソースがある場合は終了2です。
- 指定時の `variants`、`baseline`、`review` は開発用だけです。選択案が原本を通過してから
  `selection.json` に選択と入力のハッシュを記録し、その後で評価用コピーを作ります。
  候補がなければ初期 Plan を使います。評価結果から選び直す処理はありません。
- `holdout.variants` に個別結果を出します。`holdout.comparable` は選択後も含む全手法で
  判定できた変異です。`excluded` と打ち切りを確認してください。`scores.combined` は従来どおり
  初期手法の和集合です。`added` と `lost` は固定 Plan から `selected` への追加と喪失、
  `net_gain` はその件数差を共通分母で割った値です。空分母は null です。
- 通常テストを指定すると `selected_additional_to_unit` は選択後に通常テストへ追加できる変異、
  `net_gain_with_unit` は通常テスト併用時の改善前後の率の差です。負の値も返します。
  両群の初期固定 Plan の見逃し、打ち切り、除外が一つでもあれば終了3です。

[配送例と比較結果](../research/mutation-holdout/README.md)も参照してください。
評価結果を見て調整した後は別の変異を予約します。行を分けても、実際に未知の障害や
異なる観測履歴であることまでは保証できません。
