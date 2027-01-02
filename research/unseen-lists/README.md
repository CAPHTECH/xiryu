# M39 未見の修正で list 検査の検出力を測る (#556)

**確認した5件の修正のうち、提案された検査は1件を識別した。提案の有無を
問わなければ2件で、どちらも M38 の浅いコピーの検査による。**
通常4検査と、M34〜M36 の自己追加、再初期化、加算、スライスの検査は0件だった。

| 検査 | 識別 / 確認済み修正 |
|---|---:|
| 提案された通常4検査 | 0/5 |
| 提案された全9検査（主な結果） | 1/5 |
| 提案の有無を問わない全9検査 | 2/5 |

[事前条件、抽出コード、実行コード](protocol.md)を 376922c、
[結果429行](results.jsonl)を a507a5b として順に push してから、全39組の件名と差分を
開いた。開封順は自己申告。担当者（AI）が上流の履歴を学習済みの可能性があり、
第三者の盲検ではない。5件と小さいため、一般の検出率は推定しない。

## 確認した修正

| 変更 | 親の挙動 | 上流の根拠 | 結果 |
|---|---|---|---|
| [psygnal cfd3e5bc](https://github.com/pyapp-kit/psygnal/commit/cfd3e5bc) | `copy.copy` の結果への append が元の列にも現れる | test_copy_no_sync | shallow_copy が識別。CLI は提案しない |
| [SQLAlchemy 21099479](https://github.com/sqlalchemy/sqlalchemy/commit/21099479) | `copy.copy` と `copy.deepcopy` の結果で要素が2回ずつ現れる | 変更記録 4603、test_copy | 提案された shallow_copy が識別 |
| [psygnal 219fd592](https://github.com/pyapp-kit/psygnal/commit/219fd592) | 長さ2の列で `del x[-3]` が例外にならず末尾を消す | test_delitem_out_of_range | 見逃し |
| [SQLAlchemy a93d1835](https://github.com/sqlalchemy/sqlalchemy/commit/a93d1835) | `x[0:1] = 5` を無視し、例外を出さない | 変更記録 12802 | 見逃し |
| [traits b0c013d0](https://github.com/enthought/traits/commit/b0c013d0) | スライスにイテレータを代入すると TypeError になる | test_setitem_iterable | 見逃し |

[直接検査](confirm.py)は生成コードを使わず、5件すべてで親だけの失敗を確認した。
見逃した3件はどれも添字かスライスによる代入または削除で、9検査はこの操作を
呼ばない。

a93d1835 の上流のテストはネストした値の代入を確かめる。変更記録が型付け時の
動作変更をすべて戻すと述べるため、整数だけで起きる上の差を分母に含めた。
b0c013d0 は上流の件名ではリファクタリングで、根拠は同じ変更で追加されたテスト
だけである。どちらか一方を除くと順に 0/4、1/4、2/4 になる。

## 候補が出なかった理由

cfd3e5bc の親は `typing` から MutableSequence を読み込む。CLI が継承元として
たどるのは、同じファイルのクラス、組み込みの list、dict、set、および `collections` と
`collections.abc` の Sequence、MutableSequence に限る。このため継承した append が
見えず、浅いコピー、extend、pop の候補が出なかった。
`typing.List` を継承する SQLAlchemy の4組と、UserList を継承する persistent の
4組では、9検査のどれも提案されなかった。39組×11行のうち提案は297行。

事前に決めた判断に当てはめると次のとおり。

- 追加検査だけによる識別が2件あるため、テンプレートを足す方針は止めない。
  ただし分母はちょうど下限の5件で、上の境界例を1件でも除けば、この標本では
  方針の良し悪しを判断しないことになる。
- 提案の有無を問わない識別数（2）が提案された検査（1）を上回るため、
  検査を足す前に候補の選び方の改善を優先する。この結論は境界例を除いても同じ。

## 分母以外の34組

| 分類 | 組数 | 変更 |
|---|---:|---|
| list 以外の契約の修正 | 5 | SQLAlchemy 5479e0ee、e8ad3988（変更の記録）、psygnal adaf6c99（pydantic）、traits 2b95e24a、e3485a6b（通知） |
| 整数以外の要素だけで起きる不具合の修正 | 1 | SQLAlchemy 99da5eba（文字列を添字で代入できない） |
| 通知の仕様変更 | 3 | traits 99d83bd8、d1f72d8a、dd8a91e8 |
| 機能追加 | 4 | SQLAlchemy b98403f0、psygnal 0a6f41a4、8bf2d823、traits fd87e9e5 |
| 互換性 | 2 | persistent 7185959d、d127c962 |
| 型注釈、書式、文書、内部の整理 | 19 | 残り |

SQLAlchemy b98403f0 の親は `sort(reverse=True)` で TypeError になる。
上流が機能追加に分類しているため除いた。含めると検査の見逃しが1件増える。
SQLAlchemy ba0e5081 は型付けの変更で、上の a93d1835 が直した不具合を持ち込んだ。
9検査の結果は前後で変わらず、この混入も見逃す。

開封後に、整数の列へのさまざまな操作を両版と組み込みの list で比べ、差分を読んで
選んだ分母に漏れがないかを確かめた。親だけで list と異なる操作があったのは、
上の5件と b98403f0 だけだった。比べた操作の範囲に限る。このコードは保存して
いないが、レビュー担当の別コンテキストの AI が別に書いた乱数の操作列でも同じ
6件になった。

両版での失敗は次のとおりで、識別には含めていない。

- 加算とスライスの型の検査: SQLAlchemy の10組と traits の10組で、通常の list が返る。
  この2つのクラスで結果の型が保たれるという上流の約束は調べていない。
- shallow_copy: 上のコピーの修正より前の psygnal 6組と SQLAlchemy 3組。
  同じ不具合が残る版なので重ねて数えない。

setup_error と resource_limit はなかった。

事前条件に書き漏らした点が2つある。候補を探す段階で protobuf のクローンも
試みたが、途中でやめてクラスの列挙には使っていない。また、実行コードは
環境変数 PURE_PYTHON=1 を設定するため、persistent は純 Python 版で測った。
レビューでこの指定を外して測り直した44行は同じ結果だった。

## 再現

M39 の版で Linux、ホスト Python 3.13.5、uv、gcc を使った。対象のコードと
ビルドを実行するため、信頼する履歴だけで行う。リポジトリのルートで両 release
バイナリをビルドしてから実行する。

```bash
(
set -eo pipefail
p=research/unseen-lists
w=$(mktemp -d)
git clone -q --no-checkout https://github.com/zopefoundation/persistent.git "$w/persistent"
git clone -q --no-checkout https://github.com/pyapp-kit/psygnal.git "$w/psygnal"
git clone -q --no-checkout https://github.com/sqlalchemy/sqlalchemy.git "$w/sqlalchemy"
git clone -q --no-checkout https://github.com/enthought/traits.git "$w/traits"
for v in 3.11.17 3.9.25; do
  uv venv -q -p "$v" "$w/py$v"
  uv pip install -q -p "$w/py$v/bin/python" -r "$p/requirements.txt"
done
set -- "$w" "$w/py3.11.17/bin/python" "$w/py3.9.25/bin/python"
python3 -B "$p/select_pairs.py" "$w" | diff - "$p/changes.pairs"
python3 -B "$p/measure.py" "$@" | diff - "$p/results.jsonl"
python3 -B "$p/confirm.py" "$@"
)
```

両 diff は空になる。confirm.py は親の失敗と変更後の成功を10行で表示し、
すべて一致すると終了値0になる。

## M40 での候補の再確認 (#558)

M40 の版では、CLI が `typing` の List、Sequence、MutableSequence と
`collections` の UserList の継承もたどる。上の再現手順で作った作業ディレクトリ
（クローンと Python 3.11.17 の環境）のパスを `w` に入れて実行する。

```sh
python3 -B research/unseen-lists/suggested_bases.py "$w" "$w/py3.11.17/bin/python"
```

```text
persistent 0 -> 22 of 44
psygnal 121 -> 165 of 165
sqlalchemy 66 -> 110 of 110
traits 110 -> 110 of 110
psygnal b0d20570 AssertionError('original after appending to the copy: size or iteration differs from list')
psygnal cfd3e5bc pass
```

提案は429行中297行から407行になり、失われた提案はない。cfd3e5bc の修正も、提案された
shallow_copy だけで識別できる。提案が出ない persistent の2組（4aff22b3、
d127c962）は、プロジェクト内の互換モジュール `persistent._compat` から UserList を
読み込む。別の意味の名前を誤ってたどらないよう、この形は対象外とした。

修正を知った上での変更なので、M39 の得点は変えない。M40 以降の版で measure.py を
実行すると `suggested` の110行だけが保存値と異なる。M39 の再現には M39 の版を使う。

## M41 での代入と削除の再検査 (#560)

M41 の版で、`w` に上と同じ作業ディレクトリのパスを入れて実行する。

```sh
python3 -B research/unseen-lists/item_edits.py "$w" "$w/py3.11.17/bin/python" "$w/py3.9.25/bin/python"
```

39組の親から提案された `list_item_edits` の候補を、同じ組の両版に適用した。
persistent の2組は候補がなく、37組×4検査の148件を比べた。

| 変更 | 検査 | 親 | 変更後 |
|---|---|---|---|
| psygnal 219fd592 | `__delitem__` の check | 失敗 | 成功 |
| SQLAlchemy a93d1835 | `__setitem__` の check_slices | 失敗 | 成功 |
| traits b0c013d0 | `__setitem__` の check_slices | 失敗 | 成功 |
| SQLAlchemy ba0e5081 | `__setitem__` の check_slices | 成功 | 失敗 |

M39 で見逃した3件をすべて識別した。ba0e5081 は a93d1835 が直した不具合を
持ち込んだ変更で、その混入も見分ける。両版とも同じ失敗になった16件は、
この3件の不具合が残っている版だった。ほかの128件は両版で成功した。

同じ検査を M33 の FrozenList と BoxList の81版、M37 の UserList の10版にも
適用し、すべて成功した。この確認のコードは保存していない。

修正を知った上で作った検査なので、M39 の得点は変えない。未見の修正に対する
検出率は不明。
