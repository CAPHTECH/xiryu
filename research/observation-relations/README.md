# 同じ状態を別の方法で観測すると何が分かるか

[開発例 #334](https://github.com/CAPHTECH/xiryu/issues/334) と
[独立評価 #335](https://github.com/CAPHTECH/xiryu/issues/335)。

## DiskCache の中断後の状態

[#37 の観測](../blind-interactions/README.md)は上流の
[既知の報告 #392](https://github.com/grantjenks/python-diskcache/issues/392) と一致した。
[上流の説明](https://github.com/grantjenks/python-diskcache/blob/17d309381f06554895dada348eda3465370568fd/docs/tutorial.rst#transactions)
では操作のまとまりを原子的に扱う。中断時の完全復元はこの説明と実際の ROLLBACK から導いた
候補規則。上流の修正や承認は確認していない。

[固定した実装](https://github.com/grantjenks/python-diskcache/blob/17d309381f06554895dada348eda3465370568fd/diskcache/core.py#L709-L747)
の _transact は呼出しごとに削除リストを作る。内側の delete は SQL の COMMIT を待たずに
ファイルを消す。外側の例外で SQLite の行だけが戻る。__contains__ は行を参照し、
get はファイル読出しの IOError で既定値を返す。

[採取器](capture.py) は指定した関数で既知のコード断片の行番号と既定の境界を取り出し、
その前後の bytes を生成する。対象の選択と検索語は手動。各列で新規ディレクトリに
元の値を保存し、外側の取引で別キーにマーカーを書き、元のキーを削除する。
削除直後の状態を確認し、正常終了または例外中断。SQL の実行開始と実ファイル消失を
記録し、再オープン後にキー、get（専用の欠測値）、添字読出し、マーカーを照合する。
期限と競合なし。[全6列の結果](observations.json)は別プロセスで2回一致した。

|バイト数|終了|観測された順序|マーカー|キー|元の値|
|---:|---|---|---|---|---|
|32767|正常|COMMIT|あり|なし|なし|
|32767|中断|ROLLBACK|なし|あり|一致|
|32768、32769|正常|ファイル削除 → COMMIT|あり|なし|なし|
|32768、32769|中断|ファイル削除 → ROLLBACK|なし|あり|取得不能|

**利用者への問い**　例外で中断したとき、別ファイルに保存した値も復元する必要があるか。
マーカーだけを見ればすべて正常に見える。2件の不一致は同じ原因で、未知の不具合数には含めない。

### 形式検査

両Rustプロジェクトを release ビルドし、CaDiCaL が使えるルートで実行。

```sh
python3 -B research/observation-relations/check.py
python3 -B tests/run_tests.py -p test_observation_relations.py
```

[protocol DSFL](rollback.dsl) は準備済み状態から mark_delete → abort または commit → reopen
の3操作を表す。member は存在、marker は別書込みの残存、original は元の値と一致する読出し。
[検査](check.py)は弱い要求で VERIFIED（0）。ambiguity は深さ3で member が NO_DIVERGENCE（0）、
original が中断経路で DIVERGENT（1）。[復元条件](candidate.txt)だけを足すと VIOLATION（1）。
遷移でも復元する案は VERIFIED、original が NO_DIVERGENCE、両経路が capability で到達可能（各0）。

別途、実測行ごとに終了分岐を一つにし、reopen の出力を実測値で置き換えて検査。
弱い条件は全6列で VERIFIED。復元条件では中断2列が VIOLATION（1）。
スクリプトの終了0はこれらの内側の判定を確認した意味。モデルは公開観測の射影で、
ファイルの寿命、すべての値、障害時の永続性や並行実行の証明は含まない。

## bidict の独立評価

[開封前の比較条件](protocol.md)と[探索担当の設計](transfer/design.md)を
[ea7e3b6](https://github.com/CAPHTECH/xiryu/commit/ea7e3b6) で固定した。
[選定記録](transfer/selected.json)の3件は、どれも探索に渡した c9d4f85 の祖先ではない。
操作の結果、正方向の項目・件数・検索を B、逆引き、保持したビューと集合比較を E とする。
B+E は同じ操作直後の観測を追加する。両群で同じ実行を採点し、観測の副作用は分離していない。
各12列は2クラス×6列、1列に3操作。先頭の入力だけでなく中間結果と最後の書込みも比較する。

|修正と上流テストの再現|固定検査が見逃した条件|
|---|---|
|[一括更新の巻戻し](https://github.com/jab/bidict/commit/74a46702ba0584c1cbb1329fd630c8afdff3eba0) 50例中20失敗 → 全通過|重複時に例外を出さない設定と末尾の不正入力を組み合わせていない。上流の on_dup5 では先頭2件が残る|
|[値とキーの対応](https://github.com/jab/bidict/commit/74294f14ea9391fce1018d325620b69878f800ce) 状態機械の不変条件違反 → 通過|通常の bidict でキー列と値列を別々にソートして比較し、位置の関係を捨てた|
|[自身の逆引きからの更新](https://github.com/jab/bidict/commit/86033c98746dd0ff45e29aa6f45f944d7cfc7627) 54例すべて失敗 → 全通過|入力が更新対象と同じ記憶領域を共有しない。上流の on_dup0 ではスナップショットで成功する処理が生きた逆引きで RuntimeError|

[上流テストと固定検査の集計](transfer/upstream.json)では B 0/3、B+E 0/3、追加0、喪失0。
修正版での警告は両群0/36列。選定された3件の欠測なし。反復2回は別の標本に数えない。
初回の pytest 8.4.2 と Hypothesis 6.135.10 では状態機械が120秒の上限に達した。
その試行は検出に含めず、状態機械の対象版の uv.lock に合わせた pytest 9.1.1 と
Hypothesis 6.156.1 で3件を再実行した。テーマの異なる3件目にも同じ環境を使用
（その版のロックは Hypothesis 6.165.10）。両版各2回、プロセス経過時間の合計は
検査0.728秒、回帰テスト37.342秒。展開、設計、初回の環境、補助試行は除く。B と E の時間差は未測定。

### 開封後の再評価

[観測ログ](transfer/views.json)は2件目の修正前後の12列を各1回分保存した。
1件目の両版はその親側、3件目の両版はその修正側と全観測が一致した。
最初の列で b を 4 に更新すると、正方向は a→1、b→4、c→3。
保持したキー列は a,b,c、値列は 1,3,4。値の集合としては正しいが、同じ位置を組にすると b→3 になる。

```sh
python3 -B research/observation-relations/review.py parent
python3 -B research/observation-relations/review.py fix
```

両方終了0。親の6列で不一致、修正後は0列。**同一時点で keys と values を順に組にすると
items と一致する必要があるか**を利用者AIに返す。ここでは上流の回帰テストが根拠になる。
更新をまたいで順番を固定する要求ではない。1件目では6列とも修正後にも残り、その修正の検出に
含めない。[固定入力で上流の不変条件を直接呼ぶ補助実験](transfer/focused.json)でも2件目の親だけが
この条件で失敗した。位置照合は開封後に追加したため、未知の不具合への効果は未実証。

## 上流コードを含む再現

信頼するコードを隔離した Linux 環境でのみ実行。外部ライブラリは配布物にもCIにも不要。
モノレポのルートで次を実行する。

```sh
d=$(mktemp -d)
git clone --bare https://github.com/grantjenks/python-diskcache.git "$d/diskcache.git"
git clone --bare https://github.com/jab/bidict.git "$d/bidict.git"
uv venv --python 3.11.17 "$d/py"
py="$d/py/bin/python"
uv pip install --python "$py" pytest==9.1.1 hypothesis==6.156.1 sortedcollections==2.1.0 sortedcontainers==2.4.0 typing_extensions==4.16.0
p=research/observation-relations
"$py" -B "$p/capture.py" "$d" > "$d/observed.json"
"$py" -B "$p/check.py" "$d/observed.json"
"$py" -B "$p/evaluate.py" "$d" > "$d/full.json"
"$py" -B "$p/summarize.py" "$d/full.json"
"$py" -B "$p/evaluate.py" "$d" --focused > "$d/focused.json"
"$py" -B "$p/summarize.py" "$d/focused.json"
```

各コマンドの正常終了は0。evaluate はテストの失敗を記録して続行する。
出力の mode と regression_exit を照合する。upstream は3つの修正時テスト、
focused は2件目だけ入力を固定した補助確認。各親 [1,1]、修正後 [0,0]。
例外原因の照合には必要に応じて pytest に -x を加えて最初の失敗を表示する。
初回の環境やパスによって時間は変わる。posthoc_first_step は0始まりの列番号から
1始まりの最初の不一致操作への対応。既知の観測名と質問を使う研究用スクリプトで、
任意のライブラリの意味を抽出したり要求を採用したりする機能は追加していない。
