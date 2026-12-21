# 未使用の OSS での評価（#323、#324）

[事前計画](../protocol.md) 4580a43 → 選定処理 ac3eb64 → [予測固定](FREEZE.md) 89f0663 → [開封記録](raw.json)。
GitHub 上の [humanize](https://github.com/python-humanize/humanize)（MIT）で候補8件。新しい3件を評価し、予算外の5件は未判定。
選定は機械的に実施し、作業用パネルは src/humanize と tests 配下の Python ファイル、文書群ではさらに README と docs の対象文書を含む。閲覧は FREEZE.md の2または4ファイルに限定する指示で、ファイルシステムの隔離ではない。復元担当は別会話で親1版の許可資料だけを使用した。開封後の別担当も R の失敗 ID、修正箇所、入力と出力を突き合わせ、下表の採否と一致した。公開OSSを学習済みの可能性、同一ホスト上の情報遮断の限界は残る。既知事例の再現は主評価に混ぜていない。

|番号・修正|親のテスト U（親→修正）|修正版テスト R（親→修正）|原因別判定。添字は0始まり|
|---|---|---|---|
|0 [38c9968](https://github.com/python-humanize/humanize/commit/38c99686b9c9e211a3e27c5e1ad99bfdc8e82f04)|212成功→1失敗|2失敗→219成功|対象外。10^101 を数字列で返す既存の期待値自体が変わった。両群の 10^100 の表記差も同じ範囲拡張。英語で複数形障害を再現できていない。|
|1 [e5a3976](https://github.com/python-humanize/humanize/commit/e5a3976c5a053ae681ec388308d95065e4e35498)|191成功→191成功|10失敗→212成功|見逃し。metric の小さい精度で小数点以下桁数が負になる。同じ原因に両群の [11] が到達。123 の期待値を 120 としたため、親の ValueError と修正版の 123 の両方で失敗した。|
|2 [8705e29](https://github.com/python-humanize/humanize/commit/8705e2967ee610a36143e2379bf091d75a1ed9b7)|188成功→188成功|1失敗→191成功|検出。code2[5] と guide2[6] で intword に 10^36 の十進文字列を渡した。親は 0.0 googol、修正版は 1000.0 decillion。R の整数入力と同じ桁昇格条件に起因する。|

## 効果と保留事項

- 有効2原因。U は0/2、D1 は両群で各1/2、U∪D1 も各1/2。追加は番号2だけ（+50ポイント）、喪失なし。同じ原因を2件に増やさない。
- D0（親の値の保存）は親の障害を定義上検出できない。D0 と U∪D0 の検出 ID は空。各群で番号1の該当入力には親の値がなく、D0 と D1 を同一の応答で比較できるのは番号2の1原因のみ。ここでは要求値だけの変更で0/1→1/1。親の値を正解にすると修正版を逆に拒否する。D0 の値がない箇所を「検査済みで成功」に数えない。
- 番号1・2の修正版で値を返した各群23呼出しに対し、D1 の不一致は code 18/23、guide 19/23。両群の番号2 [10] は別の metric の例外で両版失敗。独立した正解のない警報を含むので、正常版に対する誤警報の代用値。D0 では各群で親子とも値のある22件中1件に警報。対象外の番号0は D1 が各8/12、5/12。検査全体を一括で成功必須にすると、両群とも修正版でも失敗する。**1件の検出は入力ごとの照合結果で、合格する回帰スイートではない。**
- 文書を許可しても検出原因の純増は0。成功時の根拠は両群とも実装中の単位の飛びと仮説で、独立文書で裏付けた差ではない。群ごとに提案入力も違うため文書単独の因果効果は推定しない。入力追加や例外の有無だけを見る案は事後案。採点し直さない。期待値の自動採用を保留し、契約確認と正常例の保護を推奨する。
- 初回の子プロセス計82,697 ms、追試139,163 ms（起動・U/Rを含む）。2回の値・例外・終了値・記録した失敗 ID は一致。不安定・起動失敗・時間切れなし。R は再現用で U に含めない。CI は外部履歴も AI も必要としない。

初回記録（17631f1）では pytest の末尾10行だけを保存したため、番号1の R の最初の失敗 ID が欠けた。
予測、採点条件、ドライバーは変更せず、保存対象を全 FAILED 行と集計行にして全試行を再実行した。
raw.json は追試分。欠けていたのは metric(1.5123, "", 0)。既存 ID、件数、各予測の値・例外・終了値が初回と一致した。
score.py は追試時の失敗 ID と各入力での修正版の応答も保存結果と比較する。

## 追試

Linux、Python 3.12.13、pytest 9.2.0。信頼性を確認したコードを本番から隔離し、ビルド済みルートで実行する。初回以外は再現確認になる。
事前選定の履歴 SHA は [鍵](key.json)。外部コードを実行する前に対象の内容を確認する。一時ディレクトリだけでサンドボックスにはならない。

```sh
b=research/recovery/blind
w=$(mktemp -d)
git clone --no-checkout https://github.com/python-humanize/humanize.git "$w/history"
uv venv --python 3.12.13 "$w/env"
uv pip install --python "$w/env/bin/python" pytest==9.2.0
python3 -B "$b/select_cases.py" "$w/history" "$w/panels" "$(jq -r .head "$b/key.json")"
cmp "$b/key.json" "$w/panels/key.json"
"$w/env/bin/python" -B "$b/evaluate.py" "$w/panels" > "$w/parent.json"
"$w/env/bin/python" -B "$b/open_cases.py" "$w/history" > "$w/raw.json"
python3 -B "$b/score.py" "$w/raw.json"
```

score の終了0は保存した判定と反復の検算成功。時間は変わる。各試行で別コピーを作り、版識別用メタデータだけを補う。
raw の code/guide が D1、code0/guide0 が D0。予測ファイル名の数字は候補番号で、raw の群名末尾の0と異なる。
既存研究は [cachetools 手順](../../oss-blind/reproduce.md) の run.py と compare.py で matched 14 pairs を再現。prepare.sh の選定表も一致し、校正用 test mutate は生存変異ありの終了3だった。別途、複数版の同時提示で情報漏れを発見した経緯は FREEZE.md に記録した。
