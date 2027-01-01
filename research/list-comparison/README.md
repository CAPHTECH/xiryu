# M33 別の OSS での list 参照検査 (#541)

**直接再現できた BoxList の修正4組は、M32 の例ではすべて見逃した。**
同じ extend でも、自分自身を引数にする差があった。ほかの3件は異なる操作で、
うち2件は BoxList 固有の戻り値の型を期待する。比較先を list に固定するだけでは
この期待を表せない。

| ライブラリ | 変更組 | 生成した検査 | 対象外 | 未判定 | 検出 / 確認 |
|---|---:|---:|---:|---:|---|
| [FrozenList](frozenlist.pairs) | 33 | 132 | 33 | 0 | 分母なし |
| [BoxList](box.pairs) | 14 | 56 | 10 | 0 | 0 / 4 |

[事前条件](protocol.md)と変更組を 0afafb5、[実行コード](evaluate.py)を
[6e78d6b](https://github.com/CAPHTECH/xiryu/commit/6e78d6b) までに固定して push した。
[結果188行](results.jsonl)を保存後に件名と差分を開いた。開封順は自己申告で、
第三者による盲検ではない。結果は開封前に単独で push せず、開封後の直接検査と
同じコミットに記録した。CLI やテンプレートの変更はない。

各親版から extend、insert、pop、reverse の4検査を生成できた。
同じ検査を各組の前後で実行した376回はすべて成功し、生成なし、準備障害、
両版失敗はなかった。成功はこの入力と観測に限る。変更組にはリリースや型の変更も
含まれるため、47組を検出率の分母には使えない。C 拡張や凍結後の挙動は未評価。

## 開封後の確認

Box 側の各版の CHANGES.rst と test/test_box_list.py で要件を確認した。
[直接検査](confirm.py)では次の4件で親だけが失敗した。
これらの検査は候補の得点には使っていない。

| 変更 | 親で確認した挙動 | 生成例との差 |
|---|---|---|
| [25caeb5d](https://github.com/cdgriffith/Box/commit/25caeb5d9b33143c4829fc4dae5b7eb8b14fae9a) | 自分自身を extend すると、追加済みの要素を再び追加しようとする | 別のリストを渡していた |
| [70794d11](https://github.com/cdgriffith/Box/commit/70794d11a115dbc15dce54da764e7d3ac84f2133) | 引数なしで再初期化しても元の2要素が残る | 生成時に一度だけ初期化していた |
| [e6d83100](https://github.com/cdgriffith/Box/commit/e6d83100b32019eca1f53bc14544e8e353229217) | 加算結果の内容は合うが型が通常の list になる | 連結と型保持を試していない |
| [ec0be743](https://github.com/cdgriffith/Box/commit/ec0be743d556dd453b83fb95b7c1420edb241ef7) | スライス後の内容は合うが型が通常の list になる | スライスと型保持を試していない |

自己追加の親版は伸び続けるため、2要素から始めて3回目の append に入った時点で
プロファイルフックが停止させる。上流の実装は書き換えない。
再初期化は上流の公開テストと変更記録が list の再初期化に合わせると明記した
操作として含めた。

事前条件の除外項目「型」の範囲は曖昧だった。開封後に「型」を型注釈などと解釈し、
上流の変更記録とテストで要求される実行時のクラスは「返り値」に含めた。
この2件を除けば0/2、さらに再初期化を除けば自己追加だけが残り0/1となる。
再初期化だけを除くと0/3。未知の障害一般の検出率は推定できない。

[全47組の判定根拠](decisions.md)に上流の差分と対象外43組の理由を示す。
FrozenList では条件に該当する修正がなく、検出率を算出できない。

## 再現

信頼する公開履歴を実行できる環境で、xiryu のルートから実行する。
ホストは Python 3.13.5、対象用に CPython 3.11.17 と uv を使用した。

CPython が未導入なら先に `uv python install 3.11.17` を実行する。

```bash
(
set -eo pipefail
git worktree add --detach /tmp/m33-xiryu 8458b8eb4a5c5a1b8930d3ad1c5f4cb0ad487b33
cd /tmp/m33-xiryu
git clone --no-checkout https://github.com/aio-libs/frozenlist.git /tmp/m33-frozenlist
git clone --no-checkout https://github.com/cdgriffith/Box.git /tmp/m33-box
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
p=research/list-comparison
py=$(uv python find 3.11.17)
git -C /tmp/m33-frozenlist log --no-merges --format='%H %P' v1.0.0..v1.8.0 -- frozenlist/__init__.py | LC_ALL=C sort | diff - "$p/frozenlist.pairs"
git -C /tmp/m33-box log --no-merges --format='%H %P' 5.0.0..8.3.0 -- box/box_list.py | LC_ALL=C sort | diff - "$p/box.pairs"
out=$(mktemp)
python3 -B "$p/evaluate.py" /tmp/m33-frozenlist /tmp/m33-box "$py" >"$out"
diff -u "$p/results.jsonl" "$out"
python3 -B "$p/confirm.py" /tmp/m33-box "$py"
)
```

抽出した2ファイルと結果188行の diff は空になる。直接検査は8行を表示し、
親の失敗と変更後の成功を確認すると終了値0になる。

## M34 での自己追加の再検査 (#543)

M33 で見逃した既知の1組を回帰例にした。M34 のコードを含む作業ツリーで、
上記の Box のクローンと CPython を使う。次の手順は Linux 用。

```sh
python3 -B research/list-comparison/self_extend.py /tmp/m33-box "$(uv python find 3.11.17)"
```

親版のソースから生成した同じ `BoxList.extend` の例を両版で実行する。
通常の `check` は両版で成功した。別途 `check_self_extend` を呼ぶと、
a4c10e97 では3回目の append を外部の監視で止めた際の RuntimeError を
生成例が list との違いとして報告し、25caeb5d では成功した。スクリプトは
この組み合わせを確認すると終了値0を返す。メモリや時間の上限に達しただけでは
検出としない。生成例自体に実行制限はない。

この結果は M33 の得点を変更しない。未見の修正に対する検出率は不明で、
再初期化、加算、スライスの3件はこの例の対象外。

## M35 での再初期化の再検査 (#545)

reinitialize.py を追加した版で、上記の信頼済み Box のクローンと CPython を使う。
対象コミットは `git log -1 --diff-filter=A --format=%H -- research/list-comparison/reinitialize.py` で確認できる。

```sh
python3 -B research/list-comparison/reinitialize.py /tmp/m33-box "$(uv python find 3.11.17)"
```

親版 e6d83100 から生成した `check_reinitialize` を両版に適用した。
同じオブジェクトの `__init__()` を引数なしで呼ぶと、親版では元の2要素が
残る。検査は長さまたは反復結果の不一致を報告し、70794d11 では成功した。
この組み合わせを確認するとスクリプトは終了値0を返す。

```text
e6d83100 AssertionError('step 1: size or iteration differs from list')
70794d11 pass
```

M34 と合わせて既知の4件中2件を個別の追加検査で再現した。M33 の通常検査の
得点は変えない。加算とスライスの戻り値の型、引数付きの再初期化、内部の
メタデータは対象外で、未見の修正に対する検出率は不明。

## M36 での加算とスライスの再検査 (#547)

result_types.py を追加した版で、上記の信頼済み Box のクローンと CPython を使う。

```sh
python3 -B research/list-comparison/result_types.py /tmp/m33-box "$(uv python find 3.11.17)"
```

各親版で生成した候補を同じ組の両版で実行する。期待する型は Box の
test/test_box_list.py に従って別に指定する。上流テストの型の条件を
M33 の整数入力に適用した。両テストはそれぞれの親版にはなく、表の修正版で
追加された。修正内容を知った上での回帰検査であり、辞書の変換やオプションの継承は調べていない。

| 操作 | 型の条件 | 親版 | 修正版 |
|---|---|---|---|
| `x + [3]` | test_add_keeps_boxlist_and_converts に従い BoxList の派生型も可 | 25caeb5d は list | e6d83100 は成功 |
| `x[1:]` | test_slice_returns_a_box_list に従い BoxList と完全一致 | faddb385 は list | ec0be743 は成功 |

両親版で期待した型の不一致が報告され、両修正版が成功するとスクリプトは
終了値0を返す。通常の list サブクラスにこの型保持を一律に要求しない。
M34〜M36 で既知の4件をすべて個別に再現した。M33 の通常検査の得点は変えず、
未見の変更での検出率は推定しない。

実行結果

```text
25caeb5d __add__ AssertionError("result type: expected <class 'box.box_list.BoxList'> (exact=False), got <class 'list'>")
e6d83100 __add__ pass
faddb385 __getitem__ AssertionError("result type: expected <class 'box.box_list.BoxList'> (exact=True), got <class 'list'>")
ec0be743 __getitem__ pass
```
