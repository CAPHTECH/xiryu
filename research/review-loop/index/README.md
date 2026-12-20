# SortedList.index の生存変異から範囲指定を見直す

[事前計画](protocol.md)と[結果](results.json)を参照してください。
[前回の追加評価](../add/README.md)で index の先頭8変異を使いました。
その結果を診断に使い、同じ行を避けた別の5変異を今回の採点に使いました。

## 調査と変更

開発用の m3 は1167行目の `start < 0` を `start <= 0` に変えます。
前回の案では708回の評価を観測しました。最初の真偽の差は要求 ends の第1操作 fill の
snapshot です。出力差は観測されませんでした。整数の0に0を再代入するため、この経路では
差が消えると解釈できます。一般の等価性は未確認です。通常テストは別の Python プロセスで
走るため、レポーター内の条件は確認できても内部の式への到達は unknown です。

ドライバーを読むと、従来の照合は `data.index(v)` に限られていました。
そこで利用者側 AI の提案として、Python list と同じ半開区間を仮定し、
[範囲指定の操作](window.py)を追加しました。空区間、負の添字、重複要素、
ブロック境界、挿入・削除後を含めます。従来の操作は変更していません。
共有72ケースが一致し、別案は VERIFIED、CONFORMS、厳密な構造監査は FAIL でした。

## 別の行での検出結果

| 方式 | 検出数 |
|---|---:|
| 通常テスト | 0/3 |
| 変更前の DSFL | 0/3 |
| 範囲指定を追加した DSFL | 1/3 |
| 通常テストと追加案の和集合 | 1/3 |

未変更版は全方式で2回とも成功しました。m9 と m11 は生存し、m12 と m13 は
実行エラーがあったため全方式から除外しました。m10 の `stop -= 1` を `stop -= 0`
に変えると、要求 shifted の5操作目 index_window で EFFECT_MISMATCH が再現しました。
今回の追加検出は1件です。少数の人工変異であり、未知の実障害や他プロジェクトに
一般化できません。診断の有無で同じ開発用8件の採点結果は変わりませんでした。

## AI に渡す情報量

開発用の例で source.json と report.json は計167,720トークンでした。review.md は545、
priorities は164、survivor/m3 は215、code/m3 は46、conditions/m3 は98です。
要約とこの4抜粋は合計1,068トークンです。tiktoken の o200k_base でそれぞれを計測しました。
パス等で変動します。会話や推論、コード調査を含む総使用量や人の作業時間は測っていません。

## 再現

[Sorted Containers の準備](../../oss-blind/reproduce.md)で用意した履歴と
BLIND_PYTHON を使います。信頼できる履歴を隔離した環境で実行してください。
ビルド済みチェックアウトのルートで、出力先は新規にします。

```sh
r=research/review-loop
x=xiryu-forge-rs/target/release/xiryu
python3 -B "$r/add/extension.py" "$w/sorted" "$w/index" index --explain-survivors
"$x" test source --read-review "$w/index" --focus survivor/m3
"$x" test source --read-review "$w/index" --focus code/m3
python3 -B "$r/index/holdout.py" "$w/sorted" "$w/evaluation"
cmp "$r/index/results.json" "$w/evaluation/results.json"
```

各スクリプト内の提案は終了3、両スクリプト・抜粋・結果一致時の cmp は終了0です。
結果を見た後の再調整は新しい標本で評価してください。
