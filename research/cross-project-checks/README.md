# M31 検査候補は別の OSS の修正を識別できたか (#537)

**直接再現した4組のうち選択済みの検査で検出できたのは0組。保留分を加えても0組。**
クラス名の変更と継承が候補選択に影響した。さらに、事前に指定した5操作の sequence の選択分と保留分を合わせても
修正対象の操作とその後の観測が欠けていた。小標本であり、一般の検出率は推定できない。

[事前条件](protocol.md)と対象20組を b554e59、開始版の観測と[実行コード](evaluate.py)を
[81f1ae4](https://github.com/CAPHTECH/xiryu/commit/81f1ae4) までに固定して push した。
[結果48行](results.jsonl)を保存してから件名と差分を開いた。開封順は自己申告で、
独立した第三者による盲検は行っていない。CLI の変更はない。

## 修正単位の主集計

| 対象 | 確認 | 検出 | 見逃し | 対象外 | 未判定 |
|---|---:|---:|---:|---:|---:|
| collections-extended | 2 | 0 | 2 | 6 | 0 |
| python-utils | 2 | 0 | 2 | 9 | 1 |

collections-extended の2組では対象の3操作がすべて保留で、主集計で実行できた検査は0件。
python-utils の2組では選択された UniqueList の代入検査が両版で成功した。

[開封後の直接検査](confirm.py)で次の4件は親だけで失敗した。履歴の対応は
[collections-extended](extended.pairs) と [python-utils](utils.pairs) にある。

| 修正 | 親の違反 | 固定例が観測しなかった点 |
|---|---|---|
| 7a02ba08 | setlist([1, 2]) の reverse が ValueError | 親でも継承した公開操作。反転後の並びと位置 |
| 976fcb21 | [1] に [2] を extend しても index(2) が1にならない | 追加後の位置検索 |
| 0af99360 | UniqueList から2を pop しても検索で残る | 末尾を取り出した後の所属 |
| 3e81909f | sys.maxsize + 1 への insert が OverflowError となった後、未挿入の3が検索で見つかる | 拒否された挿入後の所属 |

整数の範囲外添字も整数操作に含めた。最後の組を除いても0/3。
スライスの順序違反を拒否する前提はこの標本では採用していない。

## 候補単位の内訳

1行は1組の1操作で、親からの同じ検査を両版に適用した。件数は修正数と異なる。

| 操作 | 選択 | 保留 | 生成なし | 両版での結果 |
|---|---:|---:|---:|---|
| `setlist.__setitem__` | 0 | 8 | 0 | 全成功 |
| setlist.add | 0 | 8 | 0 | 全失敗 |
| setlist.discard | 0 | 8 | 0 | 全成功 |
| `UniqueList.__setitem__` | 9 | 3 | 0 | 5組成功、7組失敗 |
| `SlicableDeque.__getitem__` | 1 | 0 | 11 | 1組は親で成功、修正版で旧名の AttributeError |

- setlist の継承元にある長さや添字操作は同じクラスの静的一覧に現れなかった。
  保留でも実行できた。コピー後の追加では親8版とも copy.copy した先に2を加えると
  元も [1, 2] になった。開封後に同じ親8版で専用の x.copy() を使うと元は [1] のままだった。
  どちらのコピー操作に独立性を求めるか確認が必要で、この補足は得点に含めていない。
- UniqueList の両版失敗7組は選択4組と保留3組。これらの親では代入後に列挙が [2]
  でも1の検索が真だった。これと setlist のコピーの失敗は開始版でも観測済みで、
  今回の修正で解消したことを示さない。
- 6fd37040 で SlicableDeque が SliceableDeque に改名された。後続11組の「生成なし」は
  事前に固定した旧名との照合結果。開封後に改名時の1組は新旧の名前で、後続11組は新名で照合すると
  12組とも添字参照が選択され、両版で成功した。この補足は主集計に加えていない。

## 標本外で識別できた修正

開封後に UniqueList の失敗が消えた箇所を調べた。
[4d906880](https://github.com/WoLpH/python-utils/commit/4d90688095f6c23a8efe13a0ac98049e857d4e89)
は添字代入時に古い要素を検索用の集合から取り除く。親 334a829d から選択された
通常の代入検査が親で失敗し、修正版で成功した。開始版でも観測済みの現象である。
このコミットはメッセージに fix も bug も含まず、事前抽出から漏れた。
主集計に加えない。キーワードによる標本だけでは検出可能な修正も落ちる。

## 残りの組

- collections-extended の対象外は 068d1aad（タプル）、1d8dbb4f、26b42263、
  8cb4e5cc、933cee73（文書）、8e895e1c（swap 新設）。
- python-utils の対象外は 0490ccca（特殊なハッシュ・等価性と辞書、
  通常の整数の削除失敗は両版で同じ）、3d3df5ab、8fc4ffa6、ac6ea57c（型・インポート）、
  54f4c10b（辞書）、59a245ab、68c47d86、6ab25ca2（文書）、
  6fd37040（改名のみ。操作の変更なし）。
- python-utils の未判定は f7ae6e0d
  （カスタム型の変更に加え、並行削除の差を今回の単独実行では確認できない）。

## 再現

信頼できる履歴でのみ実行する。xiryu のルートから、対象用の CPython 3.9.25 と
3.11.17 を別途用意する。ホスト側は Python 3.13.5 を使用した。

```sh
git worktree add --detach /tmp/m31-xiryu e6c940948a03da31feefa568235e2c06f95893d2
cd /tmp/m31-xiryu
git clone --no-checkout https://github.com/mlenzen/collections-extended.git /tmp/m31-extended
git clone --no-checkout https://github.com/WoLpH/python-utils.git /tmp/m31-utils
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
uv venv --python 3.11.17 /tmp/m31-env
uv pip install --python /tmp/m31-env/bin/python typing_extensions==4.16.0
p=research/cross-project-checks
git -C /tmp/m31-extended log --no-merges -i --grep='fix\|bug' --format='%H %P' v1.0.0..v2.0.2 -- collections_extended/setlists.py | LC_ALL=C sort | diff - "$p/extended.pairs"
git -C /tmp/m31-utils log --no-merges -i --grep='fix\|bug' --format='%H %P' v3.6.0..v4.2.2 -- python_utils/containers.py | LC_ALL=C sort | diff - "$p/utils.pairs"
set -- /tmp/m31-extended /tmp/m31-utils "$(uv python find 3.9.25)" /tmp/m31-env/bin/python
out=$(mktemp)
python3 -B "$p/evaluate.py" "$@" >"$out" &&
  diff -u "$p/results.jsonl" "$out" &&
  python3 -B "$p/confirm.py" "$@"
```

改名による AttributeError が標準エラーに1件出る。これは記録内の setup_error に対応する。
一致すれば diff の出力はなく、直接検査8行と改名の補足1行、標本外の2行が表示され終了値0になる。

## M32 の回帰確認 (#539)

上記の4件を開封後の開発用に使った。各親版から `--compare-list` で生成した
同じ検査を両版で実行した。[回帰検査](regression.py)は次の差と修正版での成功を
照合する。反転の親版では例外だけでなく、失敗後の列挙も参照先と異なった。

| 修正 | 操作 | 親版で list と異なる観測 |
|---|---|---|
| 7a02ba08 | 継承した reverse | 長さまたは列挙順 |
| 976fcb21 | extend | 追加した2の位置 |
| 0af99360 | pop | 削除した2の所属 |
| 3e81909f | insert | 挿入を拒否した3の所属 |

M32 を固定した別の作業ディレクトリを使い、上記の信頼済みの上流履歴と対象用環境を指定する。
8行が一致すれば終了値0になる。4件は検査を設計するために使っており、M31 の集計には加えない。

```sh
git worktree add --detach /tmp/m32-xiryu 2340c85f6f20ecb0a4d4d408c589f0ef9eda3291
cd /tmp/m32-xiryu
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
python3 -B research/cross-project-checks/regression.py /tmp/m31-extended /tmp/m31-utils "$(uv python find 3.9.25)" /tmp/m31-env/bin/python
```
