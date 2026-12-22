# 指定した発生条件まで実行できたか (#343, #344)

利用者AIが要求から境界値・異常入力・操作の組合せを選び、実行前に期待値を固定する。
ドライバーは初期状態を作り直し、呼出し境界で実引数、事前状態、応答と副作用を記録する。
研究用の feedback.py は保存済みの2ファイルを照合する。正式CLI、Plan、SDK の変更はない。

## 期限の直前から一致へ

リポジトリ直下から Python 3.11 以上で実行する。

```sh
d=$(mktemp -d)
r=research/reach
python3 -B "$r/deliver.py" 9 > "$d/before.json"
python3 -B "$r/feedback.py" "$r/expiry.json" "$d/before.json"
python3 -B "$r/deliver.py" 10 > "$d/equal.json"
python3 -B "$r/feedback.py" "$r/expiry.json" "$d/equal.json"
python3 -B "$r/deliver.py" 10 --late > "$d/late.json"
python3 -B "$r/feedback.py" "$r/expiry.json" "$d/late.json"
```

[既存の模擬サービス](../execution-conditions/service.py) を使う。順に DIVERGED
（before.now は9、必要値10）、MATCH、MISMATCH（期限で受理して台帳に A を追加）。
時刻11で拒否しても時刻10の確認には使えない。解析完了はすべて終了0、入力形式の
エラーは終了2。判定は status を読む。

## 利用者AIとの往復

1. [目標の例](expiry.json) の steps は一回の初期化直後からの順序付き接頭辞。
   各 call と args は完全一致。before は指定したキーだけを照合する。
   操作順に意味がある更新は [changes の例](goals.json) のように配列で表す。
   最終手の expect に要求が定める応答、順序、拒否時に保存すべき値などを置く。
2. 実装用のドライバーを用意し、同じ実行のイベント配列を渡す。
   各要素は call, args, before, after を持つ。観測した null と欠測を区別する。
   実行環境の障害は error に記録する。期待した例外は after の観測値として記録する。
   条件や期待値を実測欄に転記しない。
3. matched は確認できた連続手数、step は1始まり。最初の未達箇所から再試行する。

|status|次に調べること|
|---|---|
|STOPPED|記録が途中で終了した。needed の操作を実行できるか、記録が途切れたか確認する。|
|DIVERGED|field の actual と needed を比較し、順序・引数・準備状態を直す。|
|UNKNOWN|呼出しや事前条件の記録を追加する。|
|ERROR|実行障害を解消して同じ条件で再実行する。|
|UNOBSERVED|到達済み。missing の観測を追加する。|
|MISMATCH|到達済み。differences と missing の両方を読み、要求と実装を照合する。|
|MATCH|指定項目が一致した。隣接境界や別順序も別目標で試す。|

対象は一回の逐次実行の指定時点まで。後続イベント、内部分岐、記録の真正性や要求の妥当性は
検査しない。ドライバーと利用者の合意した観測契約に依存する。ログの欠落から未実行は断定できない。
[自己検証の準備](../../selftest/README.md) 後に
`python3 -B selftest/reach/check.py` を実行すると [workflow](../../selftest/reach/requirements.dsl)
の check と capability を確認し、実行例と欠測等の対照の計8条件を照合する。成功時は終了0。
モデルの成立は任意のドライバーや照合器全体の正しさを保証しない。

## #40 の開封後の追試

[前回の3修正](../auto-relations/README.md) について修正と回帰テストを読んだ上で操作列、
ドライバー、期待値を追加した。引数と順序は各ドライバーで実際に渡した値を記録。
同じ親版と修正版をそれぞれ別の一時環境で2回、計12回実行し、反復間で記録が一致した。
[実測ログと判定](results.json) では全件で両版が目標に到達し、親版だけで不一致を確認した。

|目標|修正前の不一致|修正後|
|---|---|---|
|anytree の重複する再帰パターン|r/a/a を2回返す|順序と件数が一致|
|treelib の自分自身への移動|例外なしで親が自分に変わり、元の親の子一覧から消える|LoopError とリンク保存|
|treelib のタグ更新後に識別子 null|期待どおり NodePropertyError が出てもタグと登録先が変化|例外と状態保存|

最後の例は例外だけの検査では見逃す。自己移動は過去のテストで許容されていたため、
ここでは修正版の契約を採用した。前回の盲検結果は0/3のまま。今回は入力、観測、期待値を
同時に変えており、照合器単独の追加効果や未知事例への効果は測っていない。

前回の再現手順で作った信頼できる2つの bare clone と仮想環境の親を d に指定し、
`"$d/py/bin/python" -B research/reach/evaluate.py "$d" > "$d/reach.json"`
を実行する。出力の各 parent と fix の feedback を確認する。各試行には steps だけを渡す。
プロセス失敗や反復の不一致は集計を止める。外部コードの実行は隔離環境で行う。
