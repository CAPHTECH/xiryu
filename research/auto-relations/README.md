# 対応表なしで観測間の関係を探す (#340, #341)

**研究用の試作に留める。** xiryu の既知の判定漏れは再現できた。独立評価の追加検出は
3件中0件で、操作列が原因に届かなかった。次に調べたいのは、異常入力や操作の組合せを
どう選び、到達を確認するか。今回の結果だけで一般的な検出率は推定できない。

## 使い方

リポジトリ直下で [自己検証のビルド手順](../../selftest/README.md) を実行後、次を試す。

```sh
d=$(mktemp -d)
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment
"$x" conformance --domain workflow examples/api/payment_v2_design.dsl \
  examples/api/payment_diff_obs.toml --cmd "python3 -B $p/payment.py 1" \
  --plan "$p/plan.json" --json > "$d/plan.json" || test "$?" = 1
python3 -B research/auto-relations/prototype.py test relations "$d/plan.json" \
  --model research/interactions/alternatives.dsl
python3 -B selftest/relations/check.py
```

最初の例は意図的な拒否で ENABLED_REJECTED、終了1。全体とケースの違反報告は一致する
(AGREE_ON_CHECKED)。報告の規則を表す弱い protocol モデルでは5手で両者がずれる
(VIOLATION)。解析と自己検査は終了0。解析の0は処理完了を示す。標準の xiryu コマンド、
SDK、終了値は変更していない。

- 独自ログは `{"rows":[{"path":["reverse"],"observations":{"numberOfEdges":5,"edges":[1,2,3,4]}}]}` の形。
  同じ時点・対象の値を一行に置く。名前から件数と一覧、存在と読出し、失敗同士、
  復元前後、キーと値のビューなどを推定する。[既存の7関係](../relations/README.md)を再利用。
  データだけから一致・逆引き・長さを選ぶ条件は3回以上一致、左辺が一致時に2値以上、
  比較可能な行の75%以上で一致。常に壊れている関係や未計測項目を見逃しうる。
- `--source file.py` は辞書キーの記述位置を静的に収集する。実行経路は未確認。
  `--model` は既存の帰納検査を通る protocol DSFL 用。対応する真偽フラグの一致、
  含意、条件付き保存だけを一時コピーで検査する。INACTIVE は条件に到達不能、
  UNMODELED は形式検査なし。VERIFIED の範囲はそのモデル内。
- observed（ログの不一致）、model（モデルの反例）、coverage（未観測あり）、checked
  の順。最後も観測範囲に限る。既定は上位3件。全件と根拠は `--json`。
  `--limit` は表示だけを絞る。全組比較は行数と項目数の二乗に比例し、ビューの
  三つ組や候補ごとのモデル検査も増える。意味と適用条件を確認してから要求に採用する。

### 保存済みレポート

ドライバーは再実行しない。各ファイルを別々に読む。次は実測した例。

|入力|抽出範囲と結果|
|---|---|
|conformance Plan / PBT|全体の違反有無と実行ケースに違反があるかを比較。NOT_RUN は除外。特定ケースへの原因帰属はしない。payment の PBT は seed 7、12 episodes、depth 12 で違反、縮小再現、終了1。Plan がなければ証拠のみ。|
|test mutate|変異IDごとに unit、fixed、pbt の killed / survived だけ比較。payment の step は終了3、5変異で順に1、1、5件検出。PBT との各4件の差はテストの違いを調べる手掛かり。|
|test source --structure|outbox の初期仕様で FAIL。構造の差を証拠として保持し、同時点の実行値には変換しない。|

### xiryu 自身での確認

[workflow DSFL](../../selftest/relations/requirements.dsl) の check と capability を実行し、
5入力の優先順位と観測・反例・成立を照合する。既定では現行の実 Plan の一部を
INCOMPLETE に変えた対照を使う。別途、修正前の 4e6dfc454e1b80e954d8004c36a2e09ea5778580
を展開して両バイナリをビルドしたディレクトリを
`python3 -B selftest/relations/check.py --before /path/to/old` に渡して確認した。

|入力|優先度|ログ|モデル|
|---|---|---|---|
|#326 修正前、または対照|observed|CONFLICT|VIOLATION|
|現行|model|AGREE_ON_CHECKED|VIOLATION|
|観測なし、強化後|coverage|UNCHECKED|VERIFIED|
|現行、強化後|checked|AGREE_ON_CHECKED|VERIFIED|
|現行、モデルなし|checked|AGREE_ON_CHECKED|UNMODELED|

submit_payment → dispatch_async_checks → retry_gateway_timeout → pass_fraud_check
を実行し、モデルではさらに report を行う。強化は一時的に片方向の条件を同値に変更。
既知事例での動作確認は独立評価から除いた。

## 独立評価

[事前条件](protocol.md) と [操作列](trees/design.md) を 979d759 で固定。
選定と操作列作成を別会話に分け、操作列担当には各ライブラリの最初の親版のパッケージを提示した。
共有環境や事前知識の影響は排除できない。開封後、初回に集合と辞書の和が TypeError になり、
採点前に辞書キーを集合に変換した。これが[主結果](trees/results.json)。
その後、先頭行の型依存と複数形の処理を修正して再実行し、全候補と比較結果の一致を確認した。

各8履歴、各版2回。U は修正に含まれる回帰テストの終了値。B はルートの同一性のみ。
A は親版の観測だけで候補を選び両版に適用。表の件数は反復を重複計上しない。

|修正と未到達条件|各版の行数|U 親→修正|B 検出|B+A 検出|修正後の警告/候補|
|---|---:|---|---:|---:|---:|
|[anytree](https://github.com/c0fec0de/anytree/commit/d18be95a0b49b9e0c0a1eca0c3f4517e95b0be26) glob の `**/**/sub0`|209|1→0|0|0|5/11|
|[treelib](https://github.com/caesar0301/treelib/commit/10de3a5a5e399f262c8e0d83cc6edec4bdb0d879) 自分自身への移動|196|1→0|0|0|2/13|
|[treelib](https://github.com/caesar0301/treelib/commit/b27659ae028c9641f57a4c1d1f88fa59084bf716) タグ変更と識別子 None の同時指定|196|1→0|0|0|2/13|

両版の全観測が一致し、追加検出も取りこぼしの増加も0件。修正後の9警告は各候補の
最初の不一致とソースを照合し、一律の要求としてはすべて誤警報と判定した。anytree は
幅優先と深さ優先の順序（2候補）、子と全子孫、高さと子・子孫の数。treelib は両修正とも
走査順、識別子とタグ。重複を除くと7種類。延べ264行の不一致を個別に判定したわけではない。
なお treelib の size(level) の説明では範囲外で InvalidLevelNumber とあるが、実装は0を返す。
今回は引数なしだけを使った。

計測合計は操作列0.423秒、U 3.345秒、推定0.186秒、比較0.021秒。展開と人手の確認を除く。
信頼できる履歴を隔離環境で実行する場合の再現手順は以下。各修正の親とテストは
[anytree](trees/anytree.json) と [treelib](trees/treelib.json) に記録した。

```sh
d=$(mktemp -d)
git clone --bare https://github.com/c0fec0de/anytree.git "$d/anytree.git"
git clone --bare https://github.com/caesar0301/treelib.git "$d/treelib.git"
uv venv --python 3.11.17 "$d/py"
uv pip install --python "$d/py/bin/python" pytest==8.4.2 six==1.17.0
"$d/py/bin/python" -B research/auto-relations/evaluate.py "$d" > "$d/results.json"
```

出力には実行時間とテストログも含む。記録版ではログを省いた。再現時は same_observations、
tests の exit、base、samples、candidates を比較する。
