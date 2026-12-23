# 実装を検査し、要求の不足を診断する

DSFLの設計と独立した要求を用意すると、要求の実行可能性を検査し、実装を動かすTest Planを生成できます。比較用の実装も指定すると、最初のテストで区別できなかった振る舞いについて、操作列・受け入れ条件・観測のどこを見直すか調べられます。

## 決済の例

ビルド済みのモノレポで実行します。[SDKの準備](../sdk/README.md)に従ってカーネルとネイティブCLIを用意し、Python 3.11以降とCaDiCaLを使用します。ドライバーは実際に操作を行います。モデルが禁止した入力も試すので、毎回初期化できる使い捨てのテスト環境だけを指定してください。

[設計](../examples/api/payment_v2_design.dsl)ではゲートウェイの再試行を2回まで許します。[最初の要求](../examples/conformance/payment/first_retry.txt)は1回目までしか検査しません。上限2の原本と、上限1・3の比較用実装を同じ条件で動かします。

```sh
w=$(mktemp -d)
p=examples/conformance/payment
d="python3 -B $p/payment.py"
diagnose_payment() {
  xiryu-forge-rs/target/release/xiryu test diagnose --domain workflow --cmd "$d" \
    --variant one "$d 1" --variant three "$d 3" \
    examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml "$@"
}
diagnose_payment --req "$p/first_retry.txt" --extend retry_gateway_timeout \
  --depth 2 --out "$w/first" || test "$?" = 3
cat "$w/first/review-1.txt"
```

初回は終了3、検出0/2件です。追加探索で次の違いが分かります。

|比較対象|診断|確認できたこと|
|---|---|---|
|one|ACCEPTANCE_GAP|4操作目で原本が受け入れた2回目の再試行を拒否。許可された操作を必ず受け入れる要求を加えると違反になる|
|three|MISSING_PATH|5操作目で3回目を受け入れ、既存のガードに違反。拒否を検査するテストが必要|

出力の `report.json` を開き、`variants[].attempts[]` の段階、操作、判定を確認します。候補の `candidate-1.json` と `candidate-2.json` はそれぞれ原本で成功し、比較対象で同じ違反を2回再現した単独のPlanです。

`review-1.txt` は元の要求をコピーし、実際に観測した状態に対して次の条件を追加したものです。変数の順序は変わることがあります。

```text
must_enable review_enable_1: retry_gateway_timeout when state == gateway_retry and not risk_passed and not gateway_authed and auth_retries == 1
```

採否を判断するときは、リスク審査の完了や認証の状態が再試行の必要条件なのかも確認します。この例の[業務要求](../examples/api/payment_v2_capabilities.txt)はより広い条件を指定しています。観測された1状態を全体に一般化するには、業務上の根拠が必要です。

### 候補を再評価する

同じシェルで先ほどの候補を試します。3回目の拒否も確認するため、既存の境界生成機能を使います。元のファイルは変更しません。

```sh
diagnose_payment --req "$w/first/review-1.txt" --boundaries retry_gateway_timeout \
  --out "$w/rechecked"
```

終了0、検出2/2件です。原本の全ケースが通り、one は ENABLED_REJECTED、three は GUARD_FALSE で検出されます。初回の検出数に追加探索の結果は算入しません。実際に採用する要求の範囲は利用者が判断します。

## 自分の実装に適用する

- [stdioドライバー](conformance-driver.en.md)を `--cmd` に指定します。比較対象なしでも、モデルの要求確認と原本の検査を実行できます。元の設計が操作を禁止しているのに原本が適用したときは、ガードと実装を照合します。適用された操作列に対する `proposed_requirement` は検討用の問いです。
- 比較したい版を個別にビルドし、`--variant 名前 コマンド` を必要な回数指定します。変異の作成やビルドは利用者側で行います。実行した版の確認も必要です。コマンド文字列はシェルを介さず従来のconformanceで実行されます。
- `--extend 操作名` を複数指定すると、リセット直後と各ケースの途中・末尾から、指定した操作の組合せを追加します。`--depth` は追加する操作数の上限で既定1、`--budget` は追加ケース数の上限で既定100です。固定した状態上限や履歴の不足を確認する際に使います。
- `--audit-obs 追加観測.toml` では元の要求の操作列をより詳しく観測します。元のマッピングを維持し、hidden にある変数を map に移します。対応するパスが ignore にあれば外します。追加フィールドは両方の実装が既に出力している必要があります。追加した観測で初めて違反した場合は OBSERVATION_GAP となります。
- 判定は初期Plan、追加探索、追加観測の順です。各比較対象で最初の差や未判定を報告します。追加観測と追加操作の組合せを調べる場合は、候補を確認した上で追加観測版を主観測にして再実行します。
- 検証済みのリンクは完了したレポートから参照します。新しい出力ディレクトリを毎回指定してください。途中で異常終了すると一部のファイルだけ残ることがあります。Planにはモデル上の状態値が含まれます。

## 結果の意味

モデル要求が不成立なら生成を停止し、元の診断を標準エラーに出します。原本に問題がある場合はその判定を優先します。終了1は違反、2は入力・ツール・ドライバーの異常、3は未完了、5は観測の不整合です。原本が通った場合、指定した全比較対象を最初のPlanで検出し、探索の打ち切りがなければ終了0です。候補あり、比較対象の生存、判定保留、探索打ち切りは終了3です。

SURVIVED は今回区別できなかったことを表します。ALLOWED_DIFFERENCE は許容できる差か判断が必要です。UNCONFIRMED と UNRESOLVED は再現できない結果や実装が報告したエラーなどで、検出数には含めません。実行結果は仕様の完全性や実装の同値性を証明しません。[英語版の出力契約](../skills/xiryu/references/test-plans.md#diagnose-requirement-gaps)も参照してください。

## PBT

独立した要求を通過した比較対象に対して、保存した操作列を追加で試せます。リポジトリのルートで次を実行します。

```sh
x=xiryu-forge-rs/target/release/xiryu
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
p=examples/conformance/payment
d="python3 -B $p/payment.py"
w=$(mktemp -d)
"$x" conformance --domain workflow "$s" "$o" --cmd "$d" --pbt "$w/sample" \
  --pbt-strategy coverage --episodes 12 --depth 12 --seed 7
"$x" test diagnose --domain workflow --req "$p/first_retry.txt" \
  --cmd "$d" --variant one "$d 1" --variant three "$d 3" \
  --pbt-plan "$w/sample/plan.json" --out "$w/diagnosis" "$s" "$o"
```

生成は `CONFORMS`（終了0）、診断は要レビュー（終了3）です。元の要求での `detected` は0件です。
追加した操作列では、上限1の実装は2回目を拒否し、`ACCEPTANCE_GAP` として許可を要求する候補が出ます。
上限3の実装は3回目を受理し、`MISSING_PATH` として回帰候補が出ます。
仕様の責任者が上限2と許可条件を確認してから、次のように再評価します。

```sh
"$x" test diagnose --domain workflow --req "$w/diagnosis/review-1.txt" \
  --boundaries retry_gateway_timeout --cmd "$d" --variant one "$d 1" --variant three "$d 3" \
  --out "$w/recheck" "$s" "$o"
```

この例では再評価で2件とも `DETECTED` になり、終了0です。この2件は候補の作成にも使ったため、未知の変異に対する効果は別に測る必要があります。

`--pbt-plan` は入力が一致し、プロパティ検査を有効にした strict_probe の `plan.json` または縮小後の `regression.json` を受け取ります。
元実装も再実行します。保存した判定を流用せず、追加探索で得た候補は元の検出件数に含めません。
`--audit-obs` を併用すると、観測を増やして同じ列を再検査できます。
`FULL_PLAN_ONLY` は単独で再現できず、計画全体で再現した場合です。出力先の `replay` 欄が指すファイルを使います。
リセット時の状態の持ち越しや非決定性など、原因は別途確認してください。

## Outbox

注文の保存、返却された受付番号、送信待ちキューへの登録を別々のフラグで表します。
[モデル](../research/observation/outbox/model.dsl)では3つすべてを要求します。
[ドライバー](../research/observation/outbox/service.py)は戻り値と実際のキューの内容を読み、
操作直後にスナップショットを返します。外部への通知は行いません。

[最初の観測定義](../research/observation/outbox/obs.toml)では保存状態だけを検査し、
`receipt` と `queued` を hidden に、対応するパスを ignore に指定します。
次の例では両方の変異が最初の検査を通過します。

```sh
p=research/observation/outbox
d="python3 -B $p/service.py"
w=$(mktemp -d)
xiryu-forge-rs/target/release/xiryu test diagnose --domain protocol --req "$p/required.txt" \
  --cmd "$d" --variant message "$d missing_message" --variant receipt "$d missing_receipt" \
  --suggest-obs --out "$w/review" "$p/model.dsl" "$p/obs.toml"
```

終了3、`detected` は0です。`--suggest-obs` は hidden にある単純な変数名と ignore の
`$.変数名` が一致するものを1つずつ map に移し、`review-obs-N.toml` を作ります。
`observation_candidates` に各ファイルと変数の対応が残ります。元の要求と、指定した場合はPBTの操作列を再実行します。
`message` には `queued`、`receipt` には `receipt` の観測を追加すると違反が再現し、
`OBSERVATION_GAP` の試行の `proposal.mapping` と `proposal.observation` に候補が出ます。
最初に差が出た段階でその比較を止めます。すべての不足を列挙する保証はありません。

業務上も両方必要と確認したら、[両方を加えた定義](../research/observation/outbox/reviewed.toml)で再検査します。

```sh
xiryu-forge-rs/target/release/xiryu test diagnose --domain protocol --req "$p/required.txt" \
  --cmd "$d" --variant message "$d missing_message" --variant receipt "$d missing_receipt" \
  --out "$w/recheck" "$p/model.dsl" "$p/reviewed.toml"
```

終了0、2件とも `DETECTED` です。検査範囲はキュー登録までで、配信完了は確認しません。
モデル変数やドライバーの出力にない情報は事前に追加してください。候補がない場合は終了2です。
複数項目を同時に見る場合や、別名・入れ子のパス・ghostテーブルを使う場合は
`--audit-obs` で観測定義を指定します。`--suggest-obs` との併用はできません。

## Python

実装とDSFLの対応を確認する最初の手順です。対象のPythonをインポートせず、構文木と、既存の翻訳検査を通した宣言的DSFLを照合します。
ビルド済みチェックアウトで実行します。観測定義も指定してください。

```sh
p=research/observation/outbox
python3 -B scripts/dsfl_source.py --domain protocol --source "$p/service.py" "$p/initial.dsl" "$p/initial.toml"
```

この例では終了3で [JSON](../research/observation/outbox/source-review.json) を出力します。
`operations` に関数の定義行、`signals` に戻り値・書き込み・更新を示唆する呼び出しの行番号があります。

|実装の場所|候補|検討する内容|
|---|---|---|
|17行目の orders.append|check_semantics|既存の saved が保存成功の意味を表しているか|
|19行目の outbox.append|declare_state|送信待ちへの登録を契約に含める場合、queued を追加するか|
|21行目の return order|observe_hidden|受付番号が注文番号と一致することを receipt で検査するか|

`flags queued` は真偽値として扱う場合の宣言例です。初期条件、各操作の更新条件、禁止する状態も検討します。
[初期モデル](../research/observation/outbox/initial.dsl)から[拡張例](../research/observation/outbox/model.dsl)への変更では
初期状態で未登録、submit 成功後に登録済み、保存済みなら受付番号と登録の両方が必要としました。
この判断は利用者の契約に基づきます。ソースの挙動だけでは要求の正しさは決まりません。

次の例で各段階を再現できます。Bash で実行し、最初の2回は終了3、最後は終了0を確認します。

```bash
p=research/observation/outbox
d="python3 -B $p/service.py"
w=$(mktemp -d)
review_order() {
  xiryu-forge-rs/target/release/xiryu test diagnose --domain protocol --req "$p/required.txt" \
    --cmd "$d" --variant message "$d missing_message" --variant receipt "$d missing_receipt" \
    --out "$w/$1" "$p/$2.dsl" "$p/$3.toml" "${@:4}"
}
review_order before initial initial
review_order search model obs --suggest-obs
review_order after model reviewed
```

初期検査は0/2件です。拡張後に `--suggest-obs` で2件の観測不足が再現します。
[両方を観測する定義](../research/observation/outbox/reviewed.toml)で再評価すると2/2件を検出します。
静的解析で得たヒントは検出件数に加えません。

### 適用範囲

- `--operation` を省くとトップレベルの公開関数とクラスの公開メソッドが対象です。ドライバー用の step、snapshot、reset は除外します。
  `--operation 関数名` または `--operation クラス.メソッド=既存の操作名` を繰り返して絞り込めます。
  同名の操作がないと `missing_action` に候補が出ます。別名や内部専用の処理かもしれません。
  `capability_example` は操作をモデルに追加し、初期状態から実行可能な場合の要求例です。
- ソースとドライバーが別なら `--driver ファイル.py` を指定できます。step 内の直接代入と
  snapshot が返す辞書のキーを名前で照合します。`instrument_driver` は対応が不明な箇所です。
  まずドライバーに観測を用意し、型とパスを確認します。`check_effect` は対応する変数の更新条件を見直す候補です。
- 属性・添字・global への代入や削除、append、send、publish などの呼び出しを抽出します。
  ローカル変数の変更も含むことがあります。ヘルパー内部の処理、動的ディスパッチ、別名、複雑な観測式は追跡しません。
  同名の変数でもデータの由来が違う場合があります。戻り値の正しい型や業務上許される値は推定しません。
- `xiryu-source-review/v1` の終了3は確認候補あり、0は対象パターンが見つからなかった場合、2はエラーです。
  対象コードの実行や網羅性の判定は行いません。ファイルの変更はありません。

## Source review

Python、TypeScript、Rust、Go、Kotlin、Swift の実装を同じ形式で解析できます。
Python は標準の ast を使い、他の言語では Tree-sitter を使います。SDKとテストランナーの依存関係には変更がありません。
リポジトリのルートで、uv を使って Python 以外の解析用に仮想環境を用意します。

```sh
v=$(mktemp -d)
uv venv --python 3.12 "$v/env"
uv pip install --python "$v/env/bin/python" -r scripts/source_review/requirements.txt
p=research/observation/outbox
"$v/env/bin/python" -B scripts/dsfl_source.py --domain protocol \
  --source "$p/languages/orders.rs" "$p/initial.dsl" "$p/initial.toml"
```

終了3です。出力は Python 版と同じ `xiryu-source-review/v1` です。例を切り替える場合は次の表を参照してください。
1操作だけを調べる場合は `--operation Orders.submit` のように指定します。

|言語|入力（上記の p からの相対パス）|注文操作|戻り値・副作用の手掛かり|
|---|---|---|---|
|Python|service.py|submit|return と append|
|TypeScript|languages/orders.ts|submit|return と push|
|Rust|languages/orders.rs|Orders.submit|末尾式と push|
|Go|languages/orders.go|Orders.submit|return と append 結果の代入|
|Kotlin|languages/orders.kt|Orders.submit|return と add|
|Swift|languages/orders.swift|Orders.submit|return と append|

6例とも `queued` の状態変数の宣言と `receipt` の観測を提案します。
追加の5例は `Orders.cancel` に対応する操作が初期モデルにないことも報告します。
取り消しの許可条件や初期状態から実行できるかを確認してから、モデルへの採否を判断します。

- 拡張子から言語を判定します。入力ファイルの言語は `--language` で指定できます。
  TypeScript の .tsx には tsx を使います。別の `--driver` はその拡張子を優先します。
- Python 以外は単純な関数・メソッド、直接の代入、一部の更新呼び出し、明示的な return や一部の末尾式が対象です。
  関数名の一致は公開APIであることの保証にはなりません。クラスや実装ごとに一意の名前を使ってください。
- 対応付けは step の代入と snapshot の辞書・構造体などの記述を手掛かりにします。
  同名でも別の変数や関数の場合があります。型解決、別ファイルの追跡、マクロ展開、実行は行いません。
  `instrument_driver` は手掛かりが足りないという意味です。構文エラー、文法パッケージの不足、解析できない重複定義では終了2です。
- 自動テストは `"$v/env/bin/python" -B scripts/source_review/verify.py` です。
  追加の5例は構文解析用の入力です。SDK経由で実行するには各言語のドライバーが必要です。

## Ranking

静的解析の候補を、追加で検出した異なる失敗履歴の数、重要度、コストで順位付けします。
追加の判定対象は、すでにモデルに定義した hidden 変数のうち、ドライバーが出力し、同名のパスを ignore している項目です。
未定義の操作や状態変数は業務上の期待値をレビューしてモデルに追加してください。以下では注文例の拡張済みモデルを使用します。

```sh
p=research/observation/outbox
d="python3 -B $p/service.py"
w=$(mktemp -d)
xiryu-forge-rs/target/release/xiryu conformance --domain protocol "$p/model.dsl" "$p/obs.toml" \
  --cmd "$d" --pbt "$w/sample" --pbt-strategy coverage --episodes 3 --depth 4 --seed 7
xiryu-forge-rs/target/release/xiryu test rank --domain protocol --source "$p/service.py" \
  --req "$p/required.txt" --cmd "$d" --pbt-plan "$w/sample/plan.json" \
  --variant saved "$d unsaved" --variant message "$d missing_message" \
  --variant receipt "$d missing_receipt" --variant both "$d both" \
  --variant retry "$d lost_on_retry" \
  --out "$w/rank" "$p/model.dsl" "$p/obs.toml"
```

生成は終了0、順位付けは要レビューで終了3です。[旧版の変異別の結果](../research/observation/outbox/ranking.json)と[履歴を含む新版の結果](../research/observation/priority.json)を参照してください。
出力先に `source.json`、`report.json`、再生計画、観測候補のTOML、再現した違反の単独ケースを保存します。
既存の静的解析と同じ言語指定、`--driver`、`--operation` が使えます。解析には Python 3.11 以上が必要です。Python 以外の言語では、上記の仮想環境の Python を環境変数 `XIRYU_PYTHON` で指定します。実行するのは `--cmd` と `--variant` のコマンドです。
ソースと実行バイナリの同一性は確認しないため、ビルドや変異適用を別途確認してください。

|検査|検出した変異|初めて検出した件数|
|---|---|---:|
|初期の要求とPBT|saved|1|
|queued を追加|message、both、retry|3|
|receipt を追加|receipt、both|1|

`retry` は2回目の注文を拒否するときにキューが空になる不具合です。要求の1操作は通過し、PBTの `submit → submit` で `REJECTED_STATE_CHANGED` が再現します。
観測は1項目ずつ独立に試します。各段階で、既出の変異を除いた後、候補ごとに同じ失敗履歴を1種類と数えます。
`queued` の3件は2種類、`receipt` の2件は1種類です。順位は次の値が大きい順に決めます。

```text
score = additional_histories × importance / cost
```

同点なら単独での履歴数が多い順、次いで変数名順です。最小の項目数を保証する方法ではありません。
履歴には失敗したケースのリセットから最初の違反までの操作、成否、表示対象の状態、違反理由を使います。
変異名、ケースID、非表示の推定値は使いません。違反後の挙動や別入力での同値性は確認しません。
`priority` は候補ごとの全履歴数、追加履歴数、重み、スコアを記録します。
`detection_rate` と `additional_rate` は比較可能な変異数を分母に、単独の追加検出と順位による重複除外後の件数をそれぞれ割った値です。
`elapsed_ms` は原本の検査、比較、違反の再確認を含む各評価の経過時間です。負荷による揺れがあるため自動で重みにはしません。

- `baseline_detected` は初期の要求とPBTで確認した変異です。各検査は要求を先に実行し、通過した比較対象だけPBTを実行します。
- `ranking[].detected` は単独での追加検出、`additional` は先に選んだ項目との重複を除いた追加分です。
  `candidates` にはソースの行番号、使用した観測定義、ケース、検出した段階と再生用ファイル名があります。行番号は実行の証明ではありません。
- 原本の通過に加え、同じ違反が単独ケースで2回再現することが必要です。実装エラー、判定不能、再現できない違反が出た変異は `excluded` に入れ、全候補の比較から外します。
  入力・起動・通信などのエラーは終了2、原本での違反はその終了コードで止まります。未評価の候補は `deferred` に残ります。
- 比較単位は変異名です。同じ実装を別名で指定しても重複を識別できません。`comparable` が分母、`baseline_rate` は初期の検出割合、`additional_rate` は追加検出の和集合の割合です。分母0では両方 null です。
  要レビュー、未検出、未確定がある場合は終了3、初期検査ですべて検出し保留もない場合は終了0です。

この例では比較可能な5件中、初期の1件に加えて4件を検出しました。
複数項目を同時に有効にした結果は別途確認します。上のコマンドで新しい作業ディレクトリを作り、
両方の `obs.toml` を `reviewed.toml` に変更して実行すると、初期検査で5/5件を検出し終了0です。
再生成した両計画の cases が元と一致することを確認しました。一般には観測の変更で探索結果も変わり得ます。
対象は意図的に用意した5件で、未知の不具合に対する改善率は未測定です。

上記の6言語テストでは、Python以外の例から得た候補も同じPythonドライバーで順位付けします。
各言語の変異実装を検査する際は、その言語の原本と変異を起動するドライバーを別々に指定してください。

### 重要度・コストと保留評価

先ほどの例で作った p、d、w を使い、再試行の変異を順位決定から外して評価します。

```sh
xiryu-forge-rs/target/release/xiryu test rank --domain protocol --source "$p/service.py" \
  --req "$p/required.txt" --cmd "$d" --pbt-plan "$w/sample/plan.json" \
  --variant saved "$d unsaved" --variant message "$d missing_message" \
  --variant receipt "$d missing_receipt" --variant both "$d both" \
  --holdout retry "$d lost_on_retry" --importance receipt 3 --cost receipt 2 \
  --out "$w/weighted" "$p/model.dsl" "$p/obs.toml"
```

`--importance` と `--cost` は各項目について1〜1000000の整数を設定できます。省略すると1です。
重要度には業務上の損失の相対値、コストには同じ条件で測った実行時間や保守費用など共通の単位を使います。
この例では説明用に受付番号の重要度を3、コストを2と置きます。
開発用の4変異では受付番号が1.5点、通知が1点で、受付番号を先に選びます。
終了3です。保留した1件を検出したのは通知だけです。保留結果で候補を並べ直すことはありません。

`--holdout 名前 コマンド` は繰り返せます。両群の名前は一意にし、同じ起動コマンドを両群に使わないでください。
異なるコマンドが同じビルドを起動していないかは利用者が確認してください。出力の `holdout` 以下に
別の分母、検出数、検出率、未確定、候補ごとの `unseen_histories`（開発用で未観測の失敗履歴数）を記録します。
再生計画は出力先の holdout ディレクトリにあります。開発用で評価できなかった候補は保留用でも順位を付けません。
保留結果を使って重みを調整した場合は、さらに別の変異で再検証してください。
