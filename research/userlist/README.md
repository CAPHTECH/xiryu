# M37 CPython UserList の履歴で list 参照検査を比較する (#550)

**確認した2件のうち、追加検査はスライスの型の修正だけを識別した。**
開始版で既にこの型の差を知っていた。それを除くと、残る浅いコピーの修正は
両群とも見逃した。未知の修正での検出力向上はこの標本から判断できない。

| 親から生成した検査 | 識別 / 確認済み修正 | 開始版で差を知っていた組を除く |
|---|---:|---:|
| 通常（extend、insert、pop、reverse） | 0/2 | 0/1 |
| 追加（自己追加、再初期化、加算、スライス） | 1/2 | 0/1 |

[事前条件と標本](protocol.md)を 24d9ead、[実行コード](measure.py)を 5f1d708、
[結果40行](results.jsonl)を e0311b5 として順に push してから、各変更の差分と
上流テストを開いた。開封順は自己申告。検査を設計した M36 までの研究では
このクラスを使っていないが、担当者が原典を知っていた可能性は残る。

全5組で8検査ずつ生成でき、親と変更後で計80回実行した。38行は両版成功、
スライスの1行は親だけ失敗、もう1行は両版失敗。候補なし、準備障害、
資源制限による中断、未判定はなかった。CLI の判定は全親で
COVERAGE_INSUFFICIENT（終了3）。これは未観測の操作があることを表す。
[comparison_report](../list-comparison/evaluate.py) が判定文字列と終了値を検査し、
一致しない場合は測定を中止する。上の識別数は別途実行した検査による。

## 開封後の判定根拠

| CPython の変更 | 判定 | UserList 本体の変更と根拠 |
|---|---|---|
| [2085bd08](https://github.com/python/cpython/commit/2085bd0877e17ad4d98a4586d5eabb6faecbb190) | 対象外 | sort の self を位置専用引数に変更。呼び出し規約の変更。 |
| [31d17798](https://github.com/python/cpython/commit/31d17798d6567036d3ac2771555a919b3628962f) | 対象外 | 書式を変更。切り出したクラスの位置情報を除いた AST が一致。 |
| [b1c3167c](https://github.com/python/cpython/commit/b1c3167c232c36ed3543ca351ff10c613639b5f5) | 追加のみ識別 | test_userlist.py の test_slice_type が値と UserList 型を要求。親だけ通常の list を返した。 |
| [c66f9f8d](https://github.com/python/cpython/commit/c66f9f8d3909f588c251957d499599a1680e2320) | 対象外 | MutableSequence の参照元を変更。スライスの型は両版で不一致のため加点しない。 |
| [f4e1babf](https://github.com/python/cpython/commit/f4e1babf44792bdeb0c01da96821ba0800a51fd8) | 両群見逃し | test_collections.py の test_list_copy と _copy_test は copy.copy で内部リストを分けることを要求。8検査にはコピー後の変更がない。 |

[直接検査](confirm.py)では、スライスは生成例の `x[1:]` と別に5要素の
`x[:]` を試し、同じ値で型だけが異なることを確認した。開始版の
[文書](https://github.com/python/cpython/blob/06c0dca5a65b7bd8741e3806b1f7a1bcb48e1348/Doc/library/collections.rst)
から実装クラスとの完全一致を仮定したが、修正時のテストは派生型も許す。
開封後に `exact=False` でも全5組を再実行し、同じ組で同じ成否になった。
この再実行は得点に加えていない。

コピーでは、`x.copy()` の結果に append しても両版で元の値は変化しなかった。
`copy.copy(x)` の結果に append すると、親だけ元の値も変化した。
コピー直後の値や型だけを比べるとこの差は分からない。

## 再現

M37 の版で Linux、ホスト Python 3.13.5、対象用 CPython 3.11.17 を使った。
リポジトリのルートで両 release バイナリをビルドする。対象の Python が
なければ先に `uv python install 3.11.17` を実行する。信頼する履歴だけで行う。

```bash
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
(
set -eo pipefail
p=research/userlist
w=$(mktemp -d)
repo="$w/cpython"
py=$(uv python find 3.11.17)
git clone -q --no-checkout --filter=blob:none --single-branch --branch v3.14.0 \
  --shallow-since=2016-10-01 https://github.com/python/cpython.git "$repo"
python3 -B "$p/select_pairs.py" "$repo" | diff - "$p/userlist.pairs"
python3 -B "$p/measure.py" "$repo" "$py" | diff - "$p/results.jsonl"
python3 -B "$p/confirm.py" "$repo" "$py"
)
```

両 diff は空。confirm.py は 31d17798 の AST の一致も確認する。直接検査は ca87eebb で slice lost class、c661b30f で
copy changed source を報告し、各変更後は pass。続く10行は派生型を許す
再検査で、上記の組み合わせと一致すると終了値0になる。

測定範囲は同じ標準ライブラリ上で動かした各版のクラス本体に限る。
他のモジュールの変更、各時点の Python 全体での互換性、派生クラス、
ネストした値の共有は検証していない。

## M38 での浅いコピーの再検査 (#552)

shallow_copy.py を追加した版で、上記の信頼済み CPython のクローンを使う。

```sh
python3 -B research/userlist/shallow_copy.py "$repo" "$(uv python find 3.11.17)"
```

親版から生成した `check_shallow_copy` を両版に適用する。`copy.copy(x)` の
結果に append すると、親版では元の列も変化し、修正版では変化しない。
この組み合わせを確認するとスクリプトは終了値0を返す。

```text
c661b30f AssertionError('original after appending to the copy: size or iteration differs from list')
f4e1babf pass
```

修正内容を知った上での回帰検査であり、M37 の条件、実行コード、40行の結果と
得点は変えていない。上流のテストが要求する他の属性のコピーは確認しない。
`x.copy()`、元の列への append、入れ子の値、戻り値の型も対象外。
未見の修正に対する検出率は不明。
