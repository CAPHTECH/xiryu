# M28 固定の Python 例は未見の修正を検出できたか (#531)

**直接再現できた3組のうち検出0組、見逃し3組。ほかに対象外4組、未判定3組。**
実行できた7組では候補の成否は両版ですべて同じだった。操作名から作った短い例だけでは、
入力の大きさや更新後の別操作に依存する障害を捉えられなかった。

[条件と対象](protocol.md)を d1668ac、[実行コード](run.py)を
[222eac7](https://github.com/CAPHTECH/xiryu/commit/222eac7) で固定して push した。
親版のソースから候補を生成して[結果](results.jsonl)を保存した後に件名と差分を開いた。
開封順は担当者の申告による。同じライブラリの過去の修正は M27 の例作成に使っており、
独立した第三者による盲検や新規プロジェクトでの評価は行っていない。

## 組ごとの判定

[開封後の直接検査](confirm.py)は原因を確かめるために追加した。候補の得点には含めない。

| 修正 | 判定 | 根拠 |
|---|---|---|
| 1764ddda | 見逃し | 1,500要素の位置1200の読み出しで親は ValueError、修正版は1200。候補の初期値は最大2要素。 |
| 367c64a0 | 見逃し | [1] の位置0を2に変えると親では 2 in subject が偽、修正版は真。候補は両版ともスライス代入で ValueError となり、列挙の比較にも到達しなかった。 |
| 970f93fb | 見逃し | copy.copy の結果に2を追加すると親では元の [1] も変わる。修正版は元を保持。既存のコピー操作の修正なので対象に含めた。候補にコピー操作がない。 |
| 85e747c3、a37f243d | 対象外 | 負荷設定の説明、index のコメント。 |
| b3cae104、d159e4b7 | 対象外 | 内部整合性検査、書式等の整理。通常の整数操作に対する修正は確認できなかった。 |
| 1723fc12、48872764、780e50b4 | 未判定 | 親の Python 2 形式の print で CLI が終了値2。親で生成できず両版とも未実行。変換して再採点していない。 |

実行できた7組では各版で count が成功、extend が IndexError、
`__setitem__` が ValueError となった。開封後に全14版で両例外が操作内から出たことを確認した。
両版失敗として扱い、各版の API が例の前提を満たすかは確定していない。
両版失敗は今回の修正で解消する障害の証拠にはならない。検出数は修正単位で数えた。
モデルとの対応付けや固定プランの再生は評価していない。
この小標本から他のライブラリや未知の障害全体の検出率は推定できない。

## 再現

信頼する上流の履歴を実行できる環境で、xiryu のルートから実行する。
CLI とテンプレート、記録、直接検査を同じコミットで固定する。
ホスト側の python3 は通常の開発環境のままにし、上流実行用に CPython 3.9.25 を別途指定する。
run.py の終了値だけでは成否を判定できない。3組の構文エラーは標準エラーにも出る。

```sh
git worktree add --detach /tmp/m28-xiryu e6566bc10c8dc10b653f9f6c9f1969c81eecbf93
cd /tmp/m28-xiryu
git clone https://github.com/grantjenks/python-sortedcontainers.git /tmp/m28-sorted
(cd xiryu-forge-rs && cargo build --release)
(cd xiryu-kernel && cargo build --release)
p=research/candidate-holdout
py=$(command -v python3.9)
out=$(mktemp)
python3 -B "$p/run.py" /tmp/m28-sorted "$py" >"$out" &&
  diff -u "$p/results.jsonl" "$out" &&
  python3 -B "$p/confirm.py" /tmp/m28-sorted "$py"
```

一致時は diff の出力がなく、直接検査は親の例外と修正版の pass を3組表示して終了値0となる。
