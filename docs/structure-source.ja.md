# DSFL が区別できない変化を調べる

`xiryu test source --structure` で公開操作の対応とモデルの構造を一緒に確認します。
通常の `test source` と同様、ソースを読みます。アプリを実行するには別途
`--probe-python` の指定が必要です。既存の `structure` と kernel の判定基準は変わりません。

## まずモデルとソースを見る

ビルド済みのチェックアウトと CaDiCaL を使います。

```sh
x=xiryu-forge-rs/target/release/xiryu
p=research/observation/outbox
"$x" test source --structure --domain protocol --source "$p/service.py" \
  "$p/initial.dsl" "$p/initial.toml"
```

終了3です。`structure.summary` に native の `structure --strict` の要約、
`structure.result` に判定を記録します。例では登録後に有効な操作がなく FAIL です。
終端として許すかは仕様の判断です。詳細な証拠は単独で `structure --strict` を実行して確認します。
coverage が COVERED でも、未記述の API や入力までは調べていません。

Python では既定の抽出に添字の取得・代入・削除も含めます。`operations` の
`missing_action` はモデルに同名の操作がないことを示します。別名には
`--operation Class.method=action` を使います。指定すると対象は列挙した操作に限られます。
`boundary_sites` は引数の先頭・末尾参照、slice の型検査、大小比較の行と検査候補です。
`review_inputs` はメソッド名からの提案です。入力の型、事前条件、ガードによる保護は要確認です。

## 実行して照合する

信頼できるテスト専用の Python ドライバーでのみ使用します。通常の権限でコードが実行されます。
書き込みや外部通信は隔離されません。初期化可能な使い捨てのデータを使ってください。

```sh
w=$(mktemp -d)
"$x" test source --structure --domain protocol --source "$p/service.py" \
  --driver "$p/service.py" --probe-python python3 \
  "$p/initial.dsl" "$p/initial.toml" >"$w/report.json"
jq '.probe.plan' "$w/report.json" >"$w/plan.json"
"$x" conformance --domain protocol "$p/initial.dsl" "$p/initial.toml" \
  --plan "$w/plan.json" --cmd "python3 -B $p/service.py" --check-properties
```

上の source は終了3、submit の dispatch は observed です。再生は CONFORMS、終了0です。
登録を繰り返せないモデルなので比較した法則は0件です。

- ドライバーは標準入力が終端の状態でスクリプトとして起動し、トップレベルに
  reset()、step(action)（applied または rejected と詳細の組）、snapshot() を残す必要があります。
  標準出力への独自ログや実行中の終了は使えません。各操作列の前に reset() を呼び、
  全体を2プロセスで反復します。各30秒です。結果不一致や例外は終了2です。
- 到達可能な各操作、native の stutter 型の冪等性と COMMUTES の各組について、
  幅優先で最初の実行可能な前置列を1つ選びます。初期状態1個、決定的な入力操作16個以下、
  状態変数の値の組合せ1024以下、既存 Plan の長さ・件数制限内に限ります。
  反復は1回と2回、順序は AB と BA の最終状態を比べます。到達できない組は no_path、
  拒否されたケースは rejected に分け、差の件数には含めません。
- `dispatch` は step 中の同一スレッドで、指定ソースの Python 関数本体に入ったかを示します。
  observed は間接呼び出しを含みます。not_observed は今回の呼び出しを観測できず、
  not_exercised は操作自体を試せなかった場合です。別ファイル・別スレッド・ネイティブ実装は追跡しません。
  `probe.calls` は操作別の呼び出し集合です。`observed_inputs` は組み込みの引数に見つかった
  空・非空、負整数、slice の特徴の和集合です。値の網羅性や個別引数との対応は保証しません。
- `probe.differences` の cases は `probe.plan.cases` と `probe.traces` の0始まりの添字です。
  比較にはマッピング前の JSON スナップショットのハッシュを使います。
  `--watch-sequence data` は step のグローバル変数 data をリスト化し、長さと内容の
  ハッシュも比べます。有限で読み出しに副作用がなく JSON にできる列だけを指定します。
  隠した状態や表現の違いも検出するため、要求として区別すべき差かを確認してください。

出力は `xiryu-source-review/v1` の追加フィールドです。終了3は確認事項あり、0は今回の範囲で
指摘なし、2は入力・監査・実行のエラーです。適合性の判定は再生した conformance で確認します。

## 過去に見逃した操作での再評価

[OSS 評価の準備](../research/oss-blind/reproduce.md)で Sorted Containers の履歴と
BLIND_PYTHON を用意し、ルートで次を実行します。

```sh
python3 -B research/oss-blind/after/structure.py "$w/sorted"
```

元のモデルで24ケース・12組を生成し、リスト内容に冪等性4組と可換性4組の差が見つかります。
例えば先頭を削除すると長さが4011→4010→4009と変わりますが、モデルではすべて非空です。
通常の投影で再生すると修正前後とも CONFORMS です。スライス代入は missing_action、
extend は not_observed で、実際には update を呼んでいました。

開封後に人が追加した2操作で再検査すると、逆順の範囲と空入力で対象 API に到達します。
各障害に対応する1ケースを取り出して再生し、親で ENABLED_REJECTED（終了1）、
修正版で CONFORMS（終了0）を確認するとスクリプトは終了0です。
この検査は既知事例の再検証です。盲検での追加検出は0件のままです。

## 改善案の再検証

AI や担当者が業務上の意味を考え、xiryu が案を検査します。まず下のコマンドから
`--candidate "$p/count"` を外して実行します。標準出力と同じ `review.md` を読み、
必要な箇所だけ詳しく調べます。次に別のディレクトリに案を書き、出力先を新しくして再実行します。
xiryu は外部 AI に送信せず、元の要求ファイルも書き換えません。
指定した Python ドライバーを繰り返し実行するので、信頼できる使い捨ての環境を使用してください。

```sh
x=xiryu-forge-rs/target/release/xiryu
p=research/structure-review
w=$(mktemp -d)
"$x" test source --structure --domain protocol --source "$p/app/buffer.py" \
  --driver "$p/app/buffer.py" --probe-python python3 --watch-sequence data \
  --req "$p/required.txt" --project "$p/app" --function put \
  --candidate "$p/count" --propose "$w/report" "$p/model.dsl" "$p/obs.toml"
```

このバッファは同じ値を最大3個保持し、満杯でも追加を受け付けて内容を維持します。
元のモデルは空かどうかだけを観測します。機械案は追加ごとに奇偶を反転しますが、
要求 `fill` の4回目で実装と合いません。ここで「なぜ4回目から変わらないか」を調べ、
件数と容量を表現したのが [count](../research/structure-review/count) です。

| 検査 | 元のモデル | 件数を表す別案 |
|---|---|---|
| モデル検査 | VERIFIED | VERIFIED |
| 通常実装への適合 | CONFORMS | CONFORMS |
| 厳密な構造監査 | FAIL | FAIL |
| 容量境界を変えた実装の検出 | 0/2 | 2/2 |

両方とも終了3です。候補がゼロでもレビューを求めます。入力や元の再生のエラーは終了2です。
構造監査が求める性質と、個々の操作列での適合は別の判定です。検出が増えても
各操作の順序や繰り返しに関する指摘を確認してください。

### 調査の進め方

1. `source.json` の operations と probe から API、観測値の差、再現手順を調べます。
   `report.json` の candidates と drafts に根拠と案があります。機械生成は単純な protocol
   （初期条件1つ、真偽変数、1行ごとの操作、平坦な観測マップ）が対象です。
   最初の8件までの差から、奇偶や長さの境界、内容の一致を観測する変数と効果、
   操作列の capability を提案します。奇偶以外の案は特定の経路だけを区別するため、
   他の経路に一般化できるか確認が必要です。API の操作・受理要求の草案は未検証です。
   事前条件、効果、具体的な入力とドライバーの接続を別途決めます。
2. 別案には `model.dsl` と `obs.toml` を置きます。任意の `required.txt` は元の
   `--req` に追記されます。`$.review_length` は指定した列の長さです。
   別案に同梱したスクリプトは自動実行しません。元の不変条件や観測が失われていないか人が確認します。
3. `candidate-*` と `alternative` の `check.json`、`structure.json`、失敗時の
   `*.failure.json` を参照します。モデル検査や再生に失敗した案は unconfirmed です。
   別案を修正して再試行します。review は採用の判定ではありません。
4. 別案または変異比較には `--req` が必要です。変異比較を省くときは `--function` を外し、
   `--unit-gaps` も使わない場合は `--project` と `--unit` を外します。比較時はプロジェクト内にソースとドライバーを置き、
   出力先を外に置きます。対象関数の編集は最大8件です。各モデルの固定ケースに元の構造検査の
   操作列と PBT の共通サンプル（seed 7、8回、深さ12）を加えます。比較可能な編集に限り、
   検出の増減と生存を調べ、除外や打ち切りも確認します。追加要求を含む案全体の比較です。
   通常のユニットテストに対する増分や、未知の障害への有効性は測っていません。

### SortedList の開封後の実験

上記の OSS 評価と同じ準備で、未作成の出力先を指定します。

```sh
python3 -B research/oss-blind/after/proposals.py "$w/sorted" "$w/proposals"
```

8組の差から再生できた案は5件、未接続の API 草案は11件です。作業用コピーで
`pop` 内の `self._delete(pos, idx)` を省略し、元の24ケースを各条件で2回ずつ再生します。
変更前と復元後は両モデルで CONFORMS、変更中は元のモデルで CONFORMS、
奇偶の案で EFFECT_MISMATCH（終了1）です。期待どおりならスクリプトは終了0です。
人工的な変更で観測の感度を確認した結果であり、盲検での検出数には含めません。

## 反復評価

上のバッファ例の直後に、同じ案を対照として再実行します。通常は `--candidate` に
次の案を指定します。`--previous` は前回の出力先です。元のレポートは上書きしません。

```sh
"$x" test source --structure --domain protocol --source "$p/app/buffer.py" \
  --driver "$p/app/buffer.py" --probe-python python3 --watch-sequence data \
  --req "$p/required.txt" --project "$p/app" --function put \
  --candidate "$p/count" --previous "$w/report" --propose "$w/next" "$p/model.dsl" "$p/obs.toml"
"$x" test source --read-review "$w/next" --focus history --chars 600
"$x" test source --read-review "$w/next" --focus mutation/m1 --chars 400
```

退行を調べるには `"$x" test source --read-review "$w/next" --focus retention` を実行します。
終了0で、例では比較基準が1回目、判定が review になります。構造監査は別に確認してください。
候補が未確認、固定ケースや要求行が消失、既検出の変異を見逃した、または同じ変異を
比較できなくなった場合は hold です。失った変異は lost、比較不能は unchecked に分けます。
保留中の案は次の比較基準にせず、再試行しても最後に保持できた案と比較します。
0回目は元のモデルです。従来の履歴で比較基準の保存がない場合は、直前の案が review なら
その案の固定 Plan、そうでなければ元のモデルから始めます。それ以前の操作列は復元できません。
review は人による確認に進めるという意味です。履歴と入力は信頼できるものを使ってください。

同じモデルと観測に対する Plan 単体の差し替えには
[`test plan compare`](../skills/xiryu/references/test-plans.md#retain-test-cases) を使います。
消えたケースやプロパティ検査の無効化を検出すると終了3、維持なら0、入力エラーは2です。
ケースの ID とケース間の順序を除き、目的・要求名・事前状態・操作順・重複数を比較します。
`--retain FILE` は候補に足りないケースを追加し、必要なプロパティ検査を有効にして
新しいファイルへ書きます。静的比較なので、統合後に conformance で再実行してください。
[過去の不具合での確認結果](../research/plan-retention/README.md)も参照してください。

例では終了3、2回目の追加検出・喪失ともに0件、構造監査は引き続き FAIL です。
読み出しは終了0、入力エラーは終了2です。読み出し時にドライバーは実行しません。
`--chars` は文字数（既定1200、最小80）です。続きは表示された `--offset` から読みます。
`--focus` は既定の summary のほか、history、alternative、drafts、mutation/m1、
candidate/candidate-1、operation/put、trace/0 などを指定できます。抜粋は途中で切れることがあります。

- 元の要求を引き継ぎ、invariant と never の行、観測マップ、初期状態から元の操作列で到達する
  状態の値と操作可否を比べます。各モデルの状態割当と到達ペアはそれぞれ最大1024です。
  初期状態が一つで決定的な入力操作を対象とします。変更や未確認は unconfirmed とし、
  検出率の比較から外します。帰納法から有界検査への変更と有界検査の深さの短縮は、両方が VERIFIED でも未確認にします。等価な書き換えも要確認になります。新しい操作の効果や
  意図の正しさは保証しません。
- 元のソース、ドライバー、モデル、観測、要求、共通の元プランの内容と対象関数・観測列・
  Python 指定が一致する履歴を使います。依存先や実行環境は別途固定します。前の有効な案と
  比較可能な変異の共通部分で増減を計算し、未判定を分けます。前案から消えた要求行も確認します。
  前案の追加分を自動採用することはありません。
- 退行の理由を説明できない場合や同じ根拠を繰り返す場合は反復を止めます。
  [独立評価](../research/review-loop/README.md) は案を固定してから行います。

## ドライバーの変更を検査する

利用者の AI は API 仕様や業務上の意図を読み、事前状態、引数の組み合わせ、期待値、
観測すべき結果と副作用を決めます。xiryu はその案と検査の実行事実を照合します。
同名操作のない API も、別の操作から呼ばれていれば `observed_via` に現れます。
`input_gaps` は観測済みの操作についても、事前状態と引数名ごとに空入力や逆順スライスの
不足を示します。端点アクセス、slice 判定、extend / update を手掛かりにした限定的な診断です。
入力を変える前に、そのケースが契約上必要か確認してください。

次の例は1件までのバッチを受け付ける実装で、空と2件を試します。元のテストは1件だけです。
ドライバーとテストは通常の権限で実行されます。AI が作成したファイルも実行前に確認し、
信頼できる使い捨ての環境に限ってください。

```sh
w=$(mktemp -d)
x=xiryu-forge-rs/target/release/xiryu
p=research/driver-review
"$x" test source --domain protocol --structure --probe-python python3 \
  --source "$p/app/service.py" --driver "$p/app/base.py" --watch-sequence items \
  --req "$p/required.txt" --candidate "$p/proposal" --candidate-driver "$p/app/expanded.py" \
  --project "$p/app" --function extend --unit unit.py --propose "$w/review" \
  "$p/model.dsl" "$p/obs.toml"
"$x" test source --read-review "$w/review" --focus driver_check
"$x" test source --read-review "$w/review" --focus sources
"$x" test source --read-review "$w/review" --focus unit
```

終了3で共有13ケースが一致します。別案は VERIFIED、CONFORMS、構造監査は FAIL のままです。
通常テストと元のモデルは m2 を検出し、別案は上限超過を許す m1 も検出します。
続く3回の読み出しは終了0です。[実際の設定例](../research/driver-review/proposal/sources.toml)では
次の情報を別々に指定します。

- `[bindings]` で追加操作ごとに実際に呼ぶ API を指定します。固定ケースで各追加操作が
  1回以上実行され、各ステップで指定 API に到達し、操作が受理されたことを確認します。
- `[inputs.操作名]` は任意です。引数名に empty、nonempty、length=2、negative、zero、
  positive、slice、start > stop、start == stop、non-unit stride などを指定します。
  複数の引数を指定した場合は一度の呼び出しで全条件を満たす必要があります。
- `[requirements.要求名]` に根拠の種類 kind と出典 reference を記します。
  user、spec、test、implementation、mutation は出典必須です。省略時は hypothesis とし、
  出典が記されたものも verified は false のままです。これは固定要求の申告情報です。
  実装の振る舞いや変異から期待値の正しさを判定することはできません。

元の固定ケース、構造プローブ、PBT を両ドライバーで各2回実行し、指定ファイル内の
呼び出し順、単純な引数、受理・拒否、元の snapshot の各キー、任意の監視列を照合します。
新操作の後も元の変数に投影できる状態から既存操作の可否と遷移を比較します。
相違や未確認があれば別案は unconfirmed になり、その案のスコアは出ません。
新操作自体の意図、任意オブジェクトや可変長引数の内容、戻り値・例外の詳細、外部副作用、
別スレッド、未実行の経路は自動では検証できません。必要な結果は独立に観測してください。

`--unit` はプロジェクト相対の Python ファイルです。成功は標準出力に
`{"status":"pass"}` と終了0、アサーション失敗は `{"status":"failed","test":"名前"}` と
終了1を返します。各方式を別のコピーで実行し、全方式で比較できる変異だけで
共通検出・追加検出・通常テストのみの検出・双方の見逃しを集計します。
比較可能な変異が0件ならスコアは null です。`--previous` には元のドライバーと通常テストを
固定し、別案の変更履歴を残します。[OSS での評価結果](../research/review-loop/add/README.md)
も参照してください。

## 生存変異の調査

Python の実装変異で、なぜテストが見逃したかを調べる場合は、採点時に
`--explain-survivors` を指定します。別コピーで追加実行するため時間がかかります。
指定ソースの変異箇所前後と、通常テストの条件式の一部がレポートに保存されます。
外部に共有する前に内容を確認してください。次は元のバッチ処理を調べる例です。

```sh
w=$(mktemp -d)
x=xiryu-forge-rs/target/release/xiryu
p=research/driver-review
"$x" test source --domain protocol --structure --probe-python python3 \
  --source "$p/app/service.py" --driver "$p/app/base.py" --watch-sequence items \
  --req "$p/required.txt" \
  --project "$p/app" --function extend --unit unit.py --explain-survivors --propose "$w/review" \
  "$p/model.dsl" "$p/obs.toml"
"$x" test source --read-review "$w/review" --focus priorities
"$x" test source --read-review "$w/review" --focus survivor/m1
"$x" test source --read-review "$w/review" --focus conditions/m1
```

評価は終了3、読み出しは各終了0です。通常テストと元の DSFL の両方で m1 が生存し、
m2 は両方で検出されます。m1 の比較式は元の操作列で53回実行され、比較結果に差がありません。
通常テストの `items != [1]` も確認できます。AI が入力境界を調べたうえで、仕様上必要なら
2件の入力を追加し、上記の別案の例で再評価します。

| 調査対象 | `--focus` |
|---|---|
| 現在の DSFL が見逃した変異。通常テストとの共通の見逃しを優先 | `priorities` |
| 到達・式の差・観測の差・元の判定 | `survivor/m1` |
| 変異を含む最大5行、実行した条件の候補 | `code/m1`、`conditions/m1` |
| ケース・ステップ・要求・操作へのリンク | `links/m1` |
| API から生存変異へ、操作・要求から関連する変異へ | `api/extend`、`action/extend`、`requirement/fill` |
| 採点結果、詳細根拠、前回から残る変異 | `mutation/m1`、`evidence/m1`、`history` |

`--operation` で絞っても、変異対象の関数を診断に含めます。生存変異のリンクは
変異式を観測したステップです。検出済みの failure_path は失敗までの操作列を表し、
その全操作が変異式を実行したとは限りません。前の履歴に詳細診断がないときは
共通の未解決 ID を計算しません。

### 結果の読み方

- reach は式の評価を観測できたかを示します。操作本体と snapshot を区別します。
  unobserved はこの再生で観測できなかったという意味です。
- infection は比較式の真偽または変更したリテラルの値の差です。代入後の状態や
  任意の内部変数の差を証明しません。実行回数の不一致などは判定できないことがあります。
- propagation は射影前の snapshot、操作の受理・拒否、任意の監視列の差です。
  first_change と first_output はそれぞれ最初の差で、因果関係を示すものではありません。
- reveal は計測前の採点結果です。比較可能な変異のうち各方式で生存したものを調べます。
  同じ式を元・変異それぞれで2回計測し、DSFL は計測なしの再生とも観測を照合します。
  例外・不安定な結果は unknown とし、元のスコアを変更しません。
- 通常テストの条件は同一プロセス内で実行されたレポーター、test_*.py、*_test.py の
  if と assert の行です。検査の意味や子プロセス内の実行は分かりません。
  通常テストでの出力への伝播は unknown です。

差がないときも等価変異とは断定できません。[SortedList の追試](../research/review-loop/index/README.md)
では操作列を見直し、調査に使わなかった行で効果を評価しました。

## 操作数に上限があるときの再提案

`test plan guide --domain protocol --max-steps N BASE SPEC OBS` は、利用者の AI に渡す入力操作の候補を JSON で返します。BASE は既存の固定 Plan です。モデルの入力操作のうち Plan にないものが `unplanned` です。実際の API 呼び出しや引数が網羅されたかは判定しません。

1. 同じ Plan の conformance 成功時の JSON を `--report FILE` で渡すと、試していない入力が `not_attempted`、拒否だけだった入力が `rejected_only` に分かれます。両方を `targets` として AI に渡します。実装やドライバー、環境は別途固定してください。
2. 利用者の AI が前提状態に到達する手順と引数を調べ、リセットから始まる独立した `strict_probe` を新しい ID で提案します。未記述の API は別途 `test source` の結果から調べます。
3. 同じコマンドに `--probes POOL --out NEW` を追加します。既存ケースをすべて維持し、残りの操作数に収まる候補のうち、新しく狙える入力操作の種類が1ステップ当たり最も多いものを順次追加します。同率なら種類数、次にファイル順を優先します。最適解は保証しません。元の Plan がすでに予算を超える場合も自動で削りません。
4. 終了3は保留です。追加可能なケースだけ書き出すことがあるので `written` を確認します。終了0もレビュー用で、終了2は入力・出力エラーです。書き出した Plan で conformance と既知の不具合の検査を再実行し、新しい結果で再診断します。リセットや実行時間は予算に含めません。

[決済例のコマンド](../skills/xiryu/references/test-plans.md#budgeted-test-guidance)と[SortedSet の追試](../research/plan-retention/README.md)を参照してください。

今後の拡張については[要求と実装の検証十分性を改善する設計案](proposals/verification-adequacy.ja.md)を参照してください。提案中の CLI と現行機能を区別しています。

## 逐次実行の検証範囲

既存のテストが到達可能な振る舞いのどこを確かめたかを調べるときは、固定 Plan の成功記録を渡します。モデル、観測、Plan が一致する信頼できる記録を使用してください。生成した PBT ケースは固定 Plan として再実行します。

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment/plan.json
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
w=$(mktemp -d)
"$x" conformance --domain workflow "$s" "$o" --plan "$p" \
  --cmd "python3 -B examples/conformance/payment/payment.py" --check-properties --json > "$w/run.json"
"$x" test plan guide --domain workflow --max-steps 12 --report "$w/run.json" \
  --analysis-out "$w/analysis" "$p" "$s" "$o"
"$x" test source --read-review "$w/analysis"
"$x" test source --read-review "$w/analysis" --focus gaps
"$x" test source --read-review "$w/analysis" --focus gap/G1
```

全コマンドが終了0で、適合結果は CONFORMS、guide は review です。5/23状態、4/43遷移、3/108操作対を確認できます。G1 の pass_fraud_check は未試行です。示される3操作はモデル上の到達例です。実装での到達や検出は新しい Plan で確認してください。

- 出力先は新規ディレクトリです。review.md は要約、analysis.json は集計と不足例、run.json は観測値を含む元記録です。共有時は観測値と実行情報に注意してください。分析と抜粋はドライバーを実行しません。
- `metrics` は確認数と分母、`rates` はその比です。完全で一意な観測だけを数えます。遷移は前状態・操作・後状態、操作対は開始状態と連続して適用された2操作の組です。リセットや拒否、曖昧な観測をまたぎません。拒否は別集計です。
- 状態割当1,024以下、入力操作16以下で環境操作のないモデルを対象に初期集合から全探索します。上限、初期状態なし、未対応の場合は確認数を残し、分母と率は null にします。分母0の場合も率は null です。
- `gaps` は未適用の入力操作のほか各指標最大16例です。モデル上で到達不能な操作も元の guide の未適用一覧には残ります。詳細の `unreachable_in_model` を確認してください。候補状態が複数ある経路は必ずその状態に到達するとは限りません。
- 元の guide の出力と終了コードを維持します。予算による保留は終了3で、この場合も分析は読めます。入力不一致、初期状態検査なし、既存出力先などは終了2です。`--probes` によるケース選択は別に実行します。分析は実行環境の同一性、形式検証、変異検出を判定しません。

## 通常テストと観測の不足

信頼できる使い捨ての Python プロジェクトで、[実行例](../skills/xiryu/references/test-plans.md#unit-call-gaps)の `--unit-gaps` を使用します。最初は `--candidate` と `--candidate-driver` を省きます。`--project` 内の `--unit` を原本のコピーで通常実行と計測付き実行を各2回行い、API 呼び出しと固定ケース、構造検査、PBT の再生を照合します。`--function` を付けたときだけ別途変異を採点します。

1. `--read-review DIR --focus unit-gaps` で未観測の入力分類・閾値・呼び出し順を調べます。原本の呼び出しが取れない場合や計測が一致しない場合は unknown です。通常テスト側の順序は同一呼び出し元フレーム内、Plan 側はリセット単位で集計します。観測した引数についてアサーションの有無は分かりません。
2. 利用者の AI が実 API の許容範囲、入力の作り方、観測する効果を確認します。[例](../research/unit-gaps/app/expanded.py)では正数だけを試す通常テストに、負数・ゼロを加えました。イテレータを包んで取得件数を数え、戻り値と拒否、入力の消費を分けます。単一の合否フラグしかない場合は、何が違ったかを特定できる観測を検討してください。
3. [sources.toml](../research/unit-gaps/proposal/sources.toml) の `[inputs.操作名]` に negative、zero、none、true、false、negative_step、open_stop などを指定できます。`[observations.操作名]` は追加操作ごとに return、rejection、consumption、mutation（引数の変更）、state の各観測と snapshot のキーを対応付けます。同じステップで対応 API を1回呼び、obs.toml の直接写像に別々のキーを使います。
4. `exception` を指定すると、そのクラス名の例外が API から step に届き、rejection が真になったことを確認します。この例では負数を渡す操作自体は applied とし、拒否は状態で表します。予期しない例外を成功や変異検出に変換しないでください。
5. 別案を指定して再検査し、`--focus driver_check` で直前の状態との差、`--focus decision` で保留理由を読みます。観測の意味はドライバーに依存します。例では追加した要求が実装の説明に由来するため、再生成功でも採用は保留です。別案の厳密な構造検査は、最後の結果を上書きする操作同士が可換でないため FAIL です。通常テストとの比較から未知の不具合への効果は推定できません。
