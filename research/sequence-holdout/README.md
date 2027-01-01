# M29 境界値と操作列で検出できた範囲 (#533)

**事前に選んだ検査は未見の修正2件を両方見逃した。**
一方、[M28](../candidate-holdout/README.md) の見逃しを使って設計した
SortedList の回帰検査は3件とも親で失敗、修正版で成功した。この3件は開発用に限る。

[条件と対象](protocol.md)を 1abfcc6、CLI と[実行コード](evaluate.py)を
[072acc5](https://github.com/CAPHTECH/xiryu/commit/072acc5) で固定して push した。
[36行の結果](results.jsonl)を保存してから SortedSet の件名と差分を開いた。
順序は担当者の申告による。同一ライブラリの小標本で、未知の障害全体の検出率は推定できない。

| SortedSet 修正 | 判定 | 根拠 |
|---|---|---|
| 1c6a43a5 | 見逃し | 位置0を1から2に変えても親では要素検索が更新されない。事前の3検査は両版で成功。 |
| 8100a8f5 | 見逃し | 順序を崩すスライス代入で ValueError 後に親の集合の内容が変わる。コピーへの追加は両版で失敗し、修正を区別できなかった。 |
| 0962877b | 未判定 | 古いパッケージが sortedlist を絶対 import し、両版とも CPython 3.9.25 で起動できなかった。 |
| be06d8d1、e53123e4 | 対象外 | Python 2.7 の pickle 互換性と pylint 対応。 |

[開封後の直接検査](confirm.py)で2件とも親の契約違反と修正版での解消を確認した。
事前に集合には添字代入を要求しないと決め、添字参照、コピー後の追加、discard だけを実行した。
しかし、この2組の親には添字代入もあり、CLI は検査を提案していた。
開封後の追加実験でその候補を実行すると 1c6a43a5 は親だけで失敗した。
8100a8f5 は両版とも失敗した。候補は正常な代入を検査し、拒否後の状態を観測しない。
この追加実験は主集計から除外した。候補を選ぶ際は型名に加えて各版が約束する操作も確認する。

## 再現

信頼できる上流の履歴と固定した生成コードだけを実行する。xiryu のルートから
通常の開発用 Python と上流専用の CPython 3.9.25 を使う。結果と confirm.py は
本 PR のものを使い、CLI と evaluate.py は事前固定時点のものを使う。

```sh
p=$PWD/research/sequence-holdout
git worktree add --detach /tmp/m29-xiryu 072acc58369c36319ee19fce495cc67d4288afe7
cd /tmp/m29-xiryu
git clone https://github.com/grantjenks/python-sortedcontainers.git /tmp/m29-sorted
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
py=$(command -v python3.9)
out=$(mktemp)
cp "$p/confirm.py" research/sequence-holdout/
python3 -B research/sequence-holdout/evaluate.py /tmp/m29-sorted "$py" >"$out" &&
  diff -u "$p/results.jsonl" "$out" &&
  python3 -B research/sequence-holdout/confirm.py /tmp/m29-sorted "$py"
```

未判定の import エラーは標準エラーに6回出る。結果一致時は diff の出力がなく、
confirm.py は版、直接検査、追加実験の順で4行表示し終了値0になる。

## M30 での回帰確認 (#535)

M29 で開封済みの2組を使った。新しい標本の成績には含めない。
[回帰検査](regression.py)は各親の公開 API から `--select-checks` で選ばれた
添字代入の2候補を取り出し、同じ検査を両版に適用する。

| 修正 | 通常の代入後に検索 | 拒否後に状態確認 |
|---|---|---|
| 1c6a43a5 | 親だけ失敗 | 両版成功 |
| 8100a8f5 | 両版失敗 | 親だけ所属の検査に失敗 |

8100a8f5 では例外を確認するだけでは、列挙結果と要素検索の不一致を見逃す。
通常の代入の不具合も残っているため、各候補を独立に実行する。

M30 の release ビルドがあるルートで、上記と同じ信頼済みの上流リポジトリと
CPython 3.9.25 を指定する。実行結果が表と一致すれば8行を表示し終了値0になる。

```sh
python3 -B research/sequence-holdout/regression.py /tmp/m29-sorted "$(command -v python3.9)"
```
