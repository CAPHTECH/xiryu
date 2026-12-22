# 到達情報は不具合の検出を増やすか

**今回の予備試験では判断できない。** NetworkX の最短経路について初期入力は16目標中2件、
通常条件 B と到達情報あり R はどちらも追加後16件に到達した。選定した変更の検出は
両者とも0件。開封後に調べると、5件中2件は機能追加・仕様変更で、残る3件も検査した
呼び出し方では修正の効果を識別できなかった。到達は検証範囲の点検に使い、正式CLIへの
採用や検出力向上の根拠にはしない。

## 実施方法

[事前条件](protocol.md) と実装を e4b955f で固定した。修正は機械選定し、選定内容と
回帰テストは両方の提案を固定するまで非開示。予定していた別会話の独立比較は未実施。
同じ担当が通常結果だけで B を固定し（ce77b7f）、次に初期データの到達情報を読んで
R を固定した（7961249）。2つのコミットは16秒差で、この作業順は Git の履歴からは確かめられない。R は B の実行結果を見ていないが、B の設計経験が残る。
事前学習の知識も排除できない。

[初期入力](initial.json) と [目標](goals.json) は共通。全修正を含まない親版
1b3646ad9d0f9506c60b473a8f84915a01ed0f86 で16問とも検査は MATCH。
R にはさらに [到達照合](../reach/README.md) が返す費用、同点の経路数、辺数などの
ずれを伝えた。各条件は目標ごとに辺だけを変えた追加1入力を提出した。
グラフを構築し直して実測した辺から単純路を列挙し、最適解と照合した。
単一起点の問の target は検査する戻り値のキー。API の引数と検査対象をまとめて一つの
問い合わせとした。内部の分岐は観測していない。

## 結果

[測定値](results.json) の添字は0始まり。各親と修正版で同じ入力を別プロセスで2回実行した。
5組とも下表と同じ結果で、反復・版間の重複を分母に加えない。

|指標|初期|初期 + [B](B.json)|初期 + [R](R.json)|
|---|---:|---:|---:|
|投入した問い合わせ数|16|32|32|
|目標到達数|2/16|16/16|16/16|
|親だけで違反した変更|0|0|0|
|修正後にも残る不一致の種類|0|1|0|
|不安定・欠測の入力|0|0|0|

R だけ、B だけ、共通の検出はいずれも0。全5変更で検出なし。上流の回帰テストは
5件とも親で終了1、修正版で終了0を各2回確認した。この条件だけで不具合とは認定できない。
ソース展開時に nx-loopback 未登録の警告が出た版では、失敗したアサーションも確認した。
実行時間合計は探索用プローブ5.220秒、回帰テスト10.194秒。ソース展開、選定と設計を除く。

|[対象の親と回帰テスト](selected.json)|開封後の判定|
|---|---|
|[e517554](https://github.com/networkx/networkx/commit/e517554b89ab99608cfe9576bc40e46d8a0424b6)|始点・終点を省略した shortest_path が移行予告に反して既に生成器を返した。今回の問は両端指定。|
|[dd6d68e](https://github.com/networkx/networkx/commit/dd6d68e27bd8cc626c17e7e8e3231a972c171460)|単一終点の戻り型の仕様変更。|
|[9da9a27](https://github.com/networkx/networkx/commit/9da9a2706400e46798e28a23af5cf70801d07818)|新規API。親で AttributeError。|
|[e166edb](https://github.com/networkx/networkx/commit/e166edb53d1a9203f9aa0ae3d93f39b76faafd98)|単一頂点で johnson が拒否。旧版には重み必須の制約もあり、今回の問では使わない。|
|[5668c02](https://github.com/networkx/networkx/commit/5668c02f72b9459c2d43395a6e0b36d47021411e)|辺のないグラフの negative_edge_cycle が例外。今回の問では使わない。|

次の独立比較では選定者が機能追加を除き、対象 API、引数の省略可否、異常応答を含む
観測範囲を先に照合する。修正内容と発生入力を探索担当へ渡さず、共通の試行予算を保つ。

## 別の発見

B の13問目で、重み0の閉路が始点を通ると all_shortest_paths が同じ経路を2回返した。
全5組の両側で残るので選定修正の検出に含めない。開封後の [追加確認](duplicate.json) は
[固定リビジョン](https://github.com/networkx/networkx/blob/576e37e49254234dd1b088cdc100e39de0b5707e/networkx/algorithms/shortest_paths/generic.py#L704-L719)
で行った。始点に達すると経路を返し、別の先行頂点の探索から戻った際にも同じ経路を返す。

0→1 を重み0とし、1→0 を重み0で追加すると 0 から 0 の結果が [[0],[0]] となる。
0→2（重み1）を足した 0 から 2 でも [[0,2],[0,2]]。戻り辺を除くか重み1にした
4対照では各1回。xiryu の agreement は計6件中2件で CONFLICT。各単純路を一度ずつ
列挙するという今回の期待との差であり、上流の重複禁止の明示、既報かどうかは未確認。

## 再現

通常の CI は外部コードを実行しない。リポジトリ直下で
`python3 -B tests/run_tests.py -p test_reach_blind.py` を実行すると採点、単純路、
記録の整合性の3件を確認する。終了0。実行を再現する場合は信頼できる履歴を隔離環境で使う。

```sh
d=$(mktemp -d)
git clone --bare https://github.com/networkx/networkx.git "$d/networkx.git"
uv venv --python 3.11.17 "$d/py"
py="$d/py/bin/python"
uv pip install --python "$py" pytest==9.1.1
p=research/reach-blind
"$py" -B "$p/select_fixes.py" "$d/networkx.git" "$d/selection.json"
cmp "$d/selection.json" "$p/selected.json"
"$py" -B "$p/develop.py" "$d/networkx.git" 1b3646ad9d0f9506c60b473a8f84915a01ed0f86 "$d"
"$py" -B "$p/evaluate.py" "$d/networkx.git" > "$d/raw.json"
"$py" -B "$p/summarize.py" "$d/raw.json" > "$d/summary.json"
diff <(jq -S .results "$p/results.json") <(jq -S .results "$d/summary.json")
python3.13 -B "$p/duplicate.py" "$d/networkx.git" > "$d/duplicate.json"
diff <(jq -S . "$p/duplicate.json") <(jq -S . "$d/duplicate.json")
```

比較には Bash と jq を使用する。選定はテストログの末尾にある最初の失敗に依存するため、
環境差で対象が変われば固定ファイルと区別する。追加確認に使った版は Python 3.11 の
entry_points で読み込みに失敗したため、追加確認だけ Python 3.13.5 を使用した。
