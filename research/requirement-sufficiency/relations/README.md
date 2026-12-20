# 実験13　同じ効果を約束する API を比較する

**直接構築時に検査済みの要求が、別の構築経路でも成り立つか。** [multidict の文書](https://github.com/aio-libs/multidict/blob/v6.0.4/docs/multidict.rst#L74-L90)は、辞書からの `extend` と各組への `add` の効果が同じだと説明している。Python 実装の履歴48変更を調べ、選定した親版テストと直接構築の検査を両方通った実修正を1件見つけた。

## 最短の反例と要求への反映

```python
from multidict import MultiDict, CIMultiDict

bulk = CIMultiDict()
bulk.extend(MultiDict([("a", None)]))
steps = CIMultiDict()
steps.add("a", None)
for d in (bulk, steps):
    print(list(d.items()), d.getall("a", []), d.getall("A", []))
```

| v6.3.0 の Python 実装 | items | a | A |
|---|---|---|---|
| 一括 | [('a', None)] | [] | [] |
| 逐次 | [('a', None)] | [None] | [None] |

逆向きの変換では一括で A に値が見つかり、a で見つからない。格納順や件数を確認するだけでは差を見逃す。 [修正](https://github.com/aio-libs/multidict/commit/8b8e06b023316eb39f253b636e234ee709126111)は変換元と変換先で大文字小文字の扱いが違う場合に検索用のキーを計算し直している。

要求の候補は「異なる辞書から追加した各組も、追加先のキー比較規則で検索でき、同じキーの値は追加順に取得できる」。利用者が根拠と対象を確認したら、操作列に変換を加え、初期構築時と同じ検索条件を変換後にも課す。今回の DSFL は入力履歴と件数を扱い、変換、値、順序の比較は Python 側にある。要求の自動採用は行わない。

## 事前に固定した検査

[計画](protocol.ja.md)と [ハッシュ一覧](freeze.sha256)を実装本文・テスト本文・変更内容の確認前にローカルで保存した。外部の事前登録や独立した盲検ではない。v6.0.4 を起点に v6.9.1 までの第1親上で指定2ファイルが変わった各変更を直前の親と比較した。

- U は親の3テストファイルを両版で実行する。変更後に追加された回帰テストは含めない。
- D は workflow の `check` が VERIFIED、`capability` が SATISFIED（各終了0）となる80列を使う。2種類の辞書で a、A、b の長さ0〜3の全列に位置順で None、0、文字列 last を割り当てる。直接構築した辞書の長さ、a の有無・件数・先頭値、項目列を照合する。
- R は [手書きの16関係](relations.json)を同じ80列で照合する。読取7、操作変換4、更新効果5。spelling は大小文字を区別しない40列限定。両辺は別のインスタンスを使う。例外は未判定とする。

## 結果

| 変更 | U の親 → 変更後 | D の不一致 | R の不一致 |
|---|---|---|---|
| 389758e で導入 | 395通過 → 395通過 | 0 → 0 | 0 → 50 |
| 8b8e06b で修正 | 489通過 → 489通過 | 0 → 0 | 50 → 0 |

開始版は差なし。途中の3変更では同じ差が継続した。差は convert だけで各方向25列。D・R の実行例外は0。U で変更後だけ失敗した別の5変更は互換性や意図の確認が必要なため、不具合数に含めていない。U の除外・スキップは [保存結果](results.json) の units に残した。changes は親、変更、親の結果、変更の結果の順で、各結果は trials と units の添字の組。各版を2回実行し、比較結果とテスト集計の一致を確認した。

**追加検出は1原因。** 48変更すべてが不具合修正とは限らず、検出率や一般的な改善幅は算出できない。全テスト、C 拡張、任意の入力、同一時間予算での優位性は未検証。両辺に共通の誤りは関係検査を通り得る。

## 開封後の追試

[追試結果](followup.json)は主集計と分けた。

- 変換後の辞書に D を適用すると、導入前後と修正前後で R と完全に同じ入力集合が失敗した。今回有効だったのは、文書から変換経路を選べたこと。
- 公開タグ v6.3.0 と v6.3.1 の Python ソースで再実行すると50列から0列になった。
- [cacheout の保存観測](../adaptive/alternate.json)にも比較器を適用した。47a8530 で7列の in と has の差が解消した。非 null 値だけを書いた条件で一括取得の非 null キーを比較すると、daa966d で3列の例外が消えた。例外を関係の不一致に加算していない。

## 再現

リポジトリ直下で release 版 xiryu をビルド済みなら、外部コードを実行せず計画を再生成し、保存結果から各方向の最短例を出せる。終了0で5検査の通過と候補2行を確認する。

```sh
p=research/requirement-sufficiency/relations
python3 -B "$p/check.py" -v
python3 -B "$p/findings.py"
```

履歴の再実行には信頼できる隔離環境を使う。一時ディレクトリはセキュリティ境界ではない。実測は CPython 3.12.13。score.py は実行ごとに60秒の上限を設け、異常終了や反復の不一致で集計を中止する。followup.py は保存済み results.json から追試対象を選ぶ。

```sh
set -e
p=research/requirement-sufficiency/relations
tmp=$(mktemp -d)
git clone --no-checkout https://github.com/aio-libs/multidict.git "$tmp/repo"
python3.12 -m venv "$tmp/env"
py="$tmp/env/bin/python"
"$py" -m pip install pytest==9.2.0 hypothesis==6.177.1 typing_extensions==4.16.0 mock==5.2.0 pytest-asyncio==1.5.0 six==1.17.0
for step in score followup; do
  "$py" -B "$p/$step.py" "$tmp/repo" > "$tmp/$step.json"
done
cmp "$tmp/score.json" "$p/results.json"
cmp "$tmp/followup.json" "$p/followup.json"
```
