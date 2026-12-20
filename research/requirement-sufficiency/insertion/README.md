# 通知の実行中に操作を挿入したときの差

**観測した登録件数の差から、再入による呼び出し上限の超過を再現した。** pymitter の開始版 v0.4.0 と終了版 v1.1.3 で、上限2回の関数が2段の再発行で3回呼ばれた。さらに、1段の再発行では回数が正しくても、次の登録を妨げた。いずれも修正履歴の開封後に確認した影響であり、修正前後を識別した盲検成績には含めない。

## 事前に固定した検査

[事前計画](protocol.ja.md)と[ローカルの照合用ハッシュ](freeze.sha256)を参照。第三者の時刻証明はなく、学習時に得た情報も排除できない。[開始版の公開仕様](https://github.com/riga/pymitter/blob/v0.4.0/README.md#L113-L143)に沿って人が操作と期待値を定義した。

[dispatch.dsl](dispatch.dsl) で外側の通知を enter と leave に分け、その直前、両者の間、直後に1操作を挿入する。once、ttl=2、無制限の3種に再発行、個別解除、同じ関数の再登録、全解除を掛けた。通常の例外による中断は実行中だけ可能。remaining の3は無制限を表す。回数は呼び出し開始時に消費すると仮定した。check は記述された安全性、capability は各列の存在を確認する。実装の検査は別で、[判定器](trial.py)は実際のコールバックから同期的に挿入を行い、開始・終了順、例外の伝播、通知直後と追加通知2回の登録数を独立に観測する。

[計画](plan.json)の45候補中6列は中断を挿入できず除外。pymitter の24変更で親と変更後を各2回実行した。[保存結果](results.json)の changes は親、変更後、両者の outcomes 添字。unit は親の SyncTestCase の成功数で、失敗・スキップ・反復不一致は集計停止。deviations に期待と異なる実測を残す。

| 条件 | 各版の検査列数 | 各版の不一致 |
|---|---:|---:|
| 通知の直前 | 12 | 0 |
| 通知の実行中 | 12 | 1 |
| 通知の直後 | 12 | 0 |
| 実行中の例外中断 | 3 | 1 |

- ttl=2 で1段の再発行をすると2回呼ばれ、その後は呼ばれない。しかし listeners の件数が期待した 0,0,0 に対して 1,1,1 だった。前後で試したときはどちらも期待どおり。
- ttl=2 で初回に例外を送出すると後続2回とも呼ばれた。異常終了を回数に含めるか公開仕様から確定できず保留。中断を実行前後の比較に混ぜていない。
- 両方とも開始版から存在し、全変更で同じ結果だった。親の同期テストは各版で13〜17件成功。前後の検査に対し実行中だけが識別した**履歴上の修正は0件**。24は変更数で、実際の障害数ではない。

## 開封後の追試

[questions.py](questions.py) で、実行前後の対照は一致し、実行中に呼び出し順は合うが上限到達後の登録が残る場合に、さらに1段深く再発行する検査を提案する。提案規則は今回の観測後に作ったもので、このモデル専用。未実行や実行エラーを対照の成功に数えない。登録が残る事実だけから上限超過を断定しない。

[追試](followup.json) では履歴の重複を除いた38版で、ttl 1〜4 と追加の再入深さ0〜4の全20組を各2回実行した。全版で同じ表になった。

| 呼び出し上限 | 深さ0 | 1 | 2 | 3 | 4 |
|---|---:|---:|---:|---:|---:|
| 1 | 1 | 1 | 1 | 1 | 1 |
| 2 | 1 | 2 | **3** | **4** | **5** |
| 3 | 1 | 2 | 3 | **4** | **5** |
| 4 | 1 | 2 | 3 | 4 | **5** |

開始版・終了版では [呼び出し回数のDSFL](calls.dsl) と [実装ドライバー](driver.py) でも照合した。ttl=2 で3回の逐次通知と再入1段は CONFORMS（終了0）。再入2段は CONFORMANCE_VIOLATED（終了1、EFFECT_MISMATCH、実測3）。1段の結果は呼び出し回数だけの判定で、登録状態まで正しいことは意味しない。

終了版の [通知処理](https://github.com/riga/pymitter/blob/v1.1.3/src/pymitter/__init__.py#L210-L228) は残り1回の場合だけ呼び出し前に解除する。[回数の減算](https://github.com/riga/pymitter/blob/v1.1.3/src/pymitter/__init__.py#L440-L450) は関数から戻った後で、入れ子の呼び出しが同じ残数を見る。上限2回の説明と実測3回が食い違う。実装側で消費時点を変えるには、例外終了時の扱いも決める必要がある。

[登録枠の追試](capacity.json) では max_listeners=1 とした。逐次通知2回の後は同じイベントに新しく登録できた。再入1段で2回呼ばれた後は登録が残り、新しい関数を登録できず3回目が届かない。on はどちらも渡した関数を返す。さらに、[README](https://github.com/riga/pymitter/blob/v1.1.3/README.md#L218-L232) は上限をイベント単位と説明するが、[実装](https://github.com/riga/pymitter/blob/v1.1.3/src/pymitter/__init__.py#L60-L87) とクラス説明は全体で集計する。別イベントの対照でも上限に達すると登録されなかった。

## 既知の pyee での対照

[前回の検査](../pairs/README.md) を再実行し、通知後の再登録を追加した。[記録](pyee.json)は通知の戻り値・累積呼び出し番号・終了時の登録数。345aff3 の親と変更後で、通知前と通知後だけの変更は同じ結果。通知中に別の受信者が後続の受信者を再登録する場合だけ、親では初回に新しい登録を消費し、変更後は2回目から有効になった。通知後の対照では初回の once が既に消費されたため登録だけを行う。pymitter の自己再入とは別事例。

## 再現

ビルド済みモノレポのルートで実行する。保存結果の検査には Python 3.11 以上と CaDiCaL を使用する。終了0は意図した不一致も含め記録の期待に合ったことを表す。

```sh
p=research/requirement-sufficiency/insertion
python3 -B "$p/check.py" -v
python3 -B "$p/questions.py"
```

全再実行は信頼する外部の履歴を隔離環境で扱う。Python 3.12.13 で確認した。pyee の最初の2条件は前回の保存結果を読み、後の条件を再実行する。

```sh
cd research/requirement-sufficiency/insertion
tmp=$(mktemp -d)
git clone --no-checkout https://github.com/riga/pymitter.git "$tmp/pymitter"
git clone --no-checkout https://github.com/jfhbrook/pyee.git "$tmp/pyee"
uv venv --python 3.12 "$tmp/env"
py="$tmp/env/bin/python"
uv pip install --python "$py" typing-extensions==4.14.1
"$py" -B plan.py > "$tmp/plan" && cmp plan.json "$tmp/plan"
"$py" -B score.py "$tmp/pymitter" > "$tmp/results" && cmp results.json "$tmp/results"
"$py" -B followup.py "$tmp/pymitter" > "$tmp/depth" && cmp followup.json "$tmp/depth"
"$py" -B capacity.py "$tmp/pymitter" > "$tmp/capacity" && cmp capacity.json "$tmp/capacity"
"$py" -B pyee_control.py "$tmp/pyee" > "$tmp/control" && cmp pyee.json "$tmp/control"
```

最小例は pymitter を導入した環境で `python -B reproduce.py 2 2`。出力の calls は呼び出し深さの列で、[0,1,2] なら3回。対象は同期的な再入で、別スレッドや非同期の割り込み、他の版への一般化、上流での既知・未知は確認していない。
