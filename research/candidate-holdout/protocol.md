# M28 事前条件 (#531)

M27 の固定 Python 例が、作成に使っていない修正を検出するか調べる。
[Sorted Containers](https://github.com/grantjenks/python-sortedcontainers) の
公開履歴で次を実行し、修正 SHA の先頭8文字が xiryu 8ebbf29 の
research に現れるものを除いた全10組を [pairs](pairs) に固定した。順は修正、第一親。

```sh
git -C /tmp/xiryu-m24-sorted log --no-merges -i --grep='fix\|bug' --format='%H %P' \
  3ac358631f58c1347f1d6d2d92784117db0f38ed -- sortedcontainers/sortedlist.py | LC_ALL=C sort
```

候補数、SHA、ファイル構成を確認した。件名、差分、上流テスト、実行結果を
見る前に条件と実行コードをコミットし push する。同じ担当が履歴を参照できる。
過去の資料に SHA がないことは、事前知識がないことを保証しない。

## 固定する検査

- 親版 sortedcontainers/sortedlist.py だけを source に指定し、
  examples/api/coverage の model.dsl と obs.toml、domain protocol で
  test source --api-coverage --suggest-tests を実行。ドライバーも対応付けも使わない。
  COVERAGE_INSUFFICIENT (3) を要求する。このモデルは CLI 入力用で SortedList の仕様ではない。
- SortedList.count は SortedList([7, 7])、SortedList.extend と
  SortedList.__setitem__ は各 SortedList([1]) にする。UNMODELED で生成された
  python の check を改変せず、同じコードを両版の新しい対象で実行する。
  生成されない場合は欠測として明示し、後から例を追加しない。
  実行は信頼する上流履歴とこの版のテンプレートに限る。対象は CPython 3.9.25。
- run.py REPO PYTHON は20版について修正 SHA、版、操作、成否または例外を
  標準出力に記録する。環境・準備エラーを検出に含めない。全候補の出力を保存後に開封する。

## 採点

対象は通常の整数 SortedList の公開操作による内容・順序・長さ・返り値・例外の修正。
生成対象以外の操作、複数手順や大きい入力も含む。キー付き専用、性能、内部検査専用、
互換性、文書やテストのみ、機能追加のみは対象外。混在時は対象の修正を優先する。
開封後に差分・上流例を調べ、別の直接検査で親の契約違反と修正版の解消を確認した組を分母とする。
同じ原因で生成例が親で失敗し修正版で成功した組を検出とし、他は見逃しとする。
直接再現不能や環境障害は未判定として分ける。例の前提不一致や両版失敗も別記する。
分母ゼロなら検出率を出さない。結果から未知の欠陥全般への検出率を推定しない。
