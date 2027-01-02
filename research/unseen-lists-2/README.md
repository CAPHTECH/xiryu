# M42 別の未見標本で list 検査を測り直す (#562)

**確認した14件の修正のうち、いまの版が提案する検査は3件を識別した。
M39 の時点の検査では1件だった。** 増えた2件は、M41 で加えた代入と削除の検査による。

| 検査 | 識別 / 確認済み修正 | omegaconf | urwid | mongoengine | napari |
|---|---:|---:|---:|---:|---:|
| M39 の時点（f9fcd10）が提案する9検査 | 1/14 | 1/8 | 0/4 | 0/1 | 0/1 |
| 現在（cd92659）が提案する10検査（主な結果） | 3/14 | 1/8 | 2/4 | 0/1 | 0/1 |
| 提案を問わない全10検査 | 4/14 | 1/8 | 2/4 | 0/1 | 1/1 |

[事前条件](protocol.md)と実行コードを 3708a7d、[結果](results.jsonl)を d809839 として
順に push してから、全285組の件名と差分を開いた。開封順は自己申告。担当者（AI）が
上流の履歴を学習済みの可能性があり、第三者の盲検ではない。14件のうち12件が2つの
プロジェクトに偏るため、一般の検出率は推定しない。

採点は一度 1/11、3/11、3/11 とした後、独立レビュー（別コンテキストの AI）の指摘で
見落とし1件（a7658c75）と誤って除いた2件（5c100223、b7aaf58e）を分母に加えた。

## 確認した修正

| 変更 | 親の挙動 | 上流の根拠 | 結果 |
|---|---|---|---|
| [omegaconf b3d68af3](https://github.com/omry/omegaconf/commit/b3d68af3) | `x.copy()` と `copy.copy(x)` が要素を共有する | test_shallow_copy | shallow_copy が識別（M39 の時点でも） |
| [urwid 2985ed71](https://github.com/urwid/urwid/commit/2985ed71) | `del x[-1]` が削除後に IndexError になる | 件名 | delete_index が識別 |
| [urwid 50680a57](https://github.com/urwid/urwid/commit/50680a57) | スライスへのイテレータの代入と `extend` が TypeError になる | 本文「list との互換性を壊さない」 | set_slice が識別 |
| [napari 5c100223](https://github.com/napari/napari/commit/5c100223) | スライスへイテレータを代入すると要素が消える | 本文「do not consume generators」 | set_slice が識別。CLI は提案しない |
| [mongoengine a7658c75](https://github.com/MongoEngine/mongoengine/commit/a7658c75) | 反復しながら `pop` すると IndexError になる | test_iter_allow_modification_while_iterating_withou_error | 見逃し |
| [omegaconf b7aaf58e](https://github.com/omry/omegaconf/commit/b7aaf58e) | `x.extend(5)` が TypeError でなく AssertionError になる | test_extend_rejects_unsupported_input_type | 見逃し |
| [omegaconf f8e55cea](https://github.com/omry/omegaconf/commit/f8e55cea) | `x == [1, 2, 3]` が AssertionError になる | test_list_eq_raw_vs_any など | 見逃し |
| [omegaconf eadcce96](https://github.com/omry/omegaconf/commit/eadcce96) | `x[-2:]` などが ValueError になる | #248、test_getitem_slice | 見逃し |
| [omegaconf f5f5d559](https://github.com/omry/omegaconf/commit/f5f5d559) | `x[2:0:-1]` に余分な要素が入る | 変更記録 755 | 見逃し |
| [omegaconf 151561ba](https://github.com/omry/omegaconf/commit/151561ba) | `x.insert(-1, 9)` の後、列を読めなくなる | 変更記録 750 | 見逃し |
| [omegaconf fb19cb71](https://github.com/omry/omegaconf/commit/fb19cb71) | `x.index(3, -2)` が AssertionError になる | 変更記録 1456 | 見逃し |
| [omegaconf a7e0a5a2](https://github.com/omry/omegaconf/commit/a7e0a5a2) | `x.extend(x)` が止まらず、`__index__` を持つ添字を拒む | 変更記録 1471、1475 | 見逃し（下記） |
| [urwid 1971c631](https://github.com/urwid/urwid/commit/1971c631) | `del x[::-2]` が削除後に IndexError になる | test_delete_contents_with_negative_step | 見逃し |
| [urwid 283327e2](https://github.com/urwid/urwid/commit/283327e2) | `x *= 1.5` を受け入れ、`x.pop("a")` が ValueError になる | test_monitored_containers.py | 見逃し |

a7e0a5a2 では self_extend が親だけで上限に達した。事前条件に従い識別には含めない。
この検査は、どちらの時点でも提案されていなかった。

b7aaf58e の主な目的は機能追加だが、混在時は対象を優先する条件に従って含めた。
f8e55cea は、直前の変更 473a16f6 が持ち込んだ開発途中の不具合を直したもの。

[直接検査](confirm.py)は生成コードを使わず、14件すべてで親だけの違反を確認した。

## 見つかった検査側の問題

1. **例外の派生クラスを失敗とする（誤検出）。** omegaconf の ConfigIndexError は
   IndexError の派生クラスで、`except IndexError` で捕まえられる。検査は例外の型の
   完全一致を求めるため、現在の版が提案した pop と set_index が、正しい動作を
   それぞれ40組の変更後の版で失敗とした。同じ40組の set_slice も例外の型の不一致で
   止まるが、こちらは続く手順に、スライスへの代入が未対応という実際の差がある。
   例外の派生クラスを認めても、得点は変わらない。
2. **途中から候補が出なくなる。** omegaconf の ListConfig は2021年3月の f221ae61 で
   `__len__` を別ファイルの基底クラスへ移した。それ以降の39組では、MutableSequence を
   継承しているのに候補が1つも出ない。確認した修正のうち5件がこの範囲にある。

どちらも M43 で直した（[下記](#m43-での修正の確認-564)）。上の得点は変えない。

事前に決めた数え方では、終端の版で提案された検査の失敗は7件あり、誤検出は0件。
加算とスライスの結果が通常の list になる6件（mongoengine と urwid の2クラス）は、
型の約束が見当たらず前提外とした。残る1件は napari の TypedMutableSequence で、
`copy.copy` の結果への append が元の列に現れる実際の差。bokeh の終端の版は
読み込めず、測っていない。測れた最後の版では、上と同じ前提外の失敗が2件あった。
終端の omegaconf には候補が出ないため、この数え方では上の誤検出が見えない。

## 事前に決めた判断

- 確認した修正は14件で、目標の10件に届いた。
- 2つ以上のプロジェクトの見逃しに共通する操作はない。このため検査を追加せず、
  list 検査の拡張を終える。
- 上の2つの問題は別の変更で直す。検査の追加には数えない。

近い組み合わせはあった。a7e0a5a2（omegaconf）と 283327e2（urwid）は、どちらも整数型
でない添字を扱う。ただし前者の親は `__index__` を持つ正しい値を拒み、後者の親は
文字列に対する例外の型が違う。両方の親が違反する呼び出しは見つからなかった。
負の刻みのスライスも、omegaconf は読み取り、urwid は削除で、操作が違う。

## 分母から除いた差

操作の比較で差が減ったが、除いたもの。

- 機能追加: omegaconf f676e1e5（extend、index など）、4e81e63a（+）、c28ed3e5（右側の +）、
  f3e5b2b7（スライスへの代入）、5e862af0（reverse、+=、index の範囲指定）。
- list の操作に含めていない: omegaconf 66e00b42（ハッシュ不可にした）。条件に挙げた
  操作にハッシュはない。含めると見逃しが1件増える。
- 上流の根拠がない: omegaconf 8eca8951 と 9976bdbf は、スライスへの代入での例外の型
  だけが変わった。ed3a5572 は反復中の `pop` が IndexError になる不具合を消したが、
  上流の説明は性能改善だけだった。
- 読み込み方による見かけの差: omegaconf 6b5ed3f8 の deepcopy。親パッケージの初期化を
  省いたときだけ ImportError になり、通常の読み込みでは差がない。

どの環境でも読み込めなかった27組は測っていない。差分を読んだ範囲で list の契約に
関わる修正は urwid c5eb9667 だけだった（`remove` が値の代わりに位置を渡す）。
Python 2 だけで動くため未判定とした。

不具合を持ち込んだ変更は、少なくとも5件あった。網羅はしていない。

| 変更 | 持ち込んだ不具合 |
|---|---|
| mongoengine 6a4c342e | 長さ3の列で `x[-4]` が例外にならず `x[-1]` を返す |
| omegaconf 473a16f6 | `==` が AssertionError になる（f8e55cea で解消） |
| omegaconf 1bda0d74 | `x.copy()` が要素を共有する（b3d68af3 で解消） |
| omegaconf d8397428 | 反復中の `pop` が IndexError になる（ed3a5572 で解消） |
| urwid 50680a57 | `x["a"] = 9` が ValueError になる（283327e2 で解消） |

今回の15行に、添字で読む操作はない。レビューでは、別の `--suggest-sequences` の検査が
6a4c342e の混入を検出した。

## 限界

- 凍結した[操作の比較](operations.py)は、列を読めなくなると途中で止まり、例外の
  派生クラスも差とする。開封後にこの2点を直した[比較](explore.py)を両版へ適用し、
  151561ba はこれで見つけた。反復中の変更は含まず、a7658c75 はレビューで見つかった。
  10秒の上限があるため、負荷が高いと napari で見かけの差が出る。
- 7クラスのうち、bokeh の PropertyValueList、napari の TypedMutableSequence、urwid の
  MonitoredList には、分母に入る修正がなかった。
- 候補の提案は4275行中、M39 の時点が1860行、現在が2771行。napari の EventedList は、
  基底クラスが別ファイルにあるため候補が出ない。

## 再現

M42 の版で Linux、ホスト Python 3.13.5、uv を使った。対象のコードを実行するため、
信頼する履歴だけで行う。リポジトリのルートで両 release バイナリをビルドしてから
実行する。測定は16並列で5分ほどかかる。

```bash
(
set -eo pipefail
p=research/unseen-lists-2
w=$(mktemp -d)
for r in bokeh/bokeh MongoEngine/mongoengine napari/napari omry/omegaconf urwid/urwid; do
  git clone -q --no-checkout "https://github.com/$r.git" "$w/${r##*/}"
done
for e in new:3.11.17:new mixed:3.11.17:old old:3.9.25:old; do
  IFS=: read -r n v d <<< "$e"
  uv venv -q -p "$v" "$w/env-$n"
  uv pip install -q -p "$w/env-$n/bin/python" -r "$p/requirements-$d.txt"
done
set -- "$w" "$w/env-new/bin/python" "$w/env-mixed/bin/python" "$w/env-old/bin/python"
python3 -B "$p/sample.py" "$w" | diff - "$p/changes.pairs"
python3 -B "$p/measure.py" "$@" | diff - "$p/results.jsonl"
python3 -B "$p/confirm.py" "$@"
)
```

両 diff は空になる。confirm.py は親の違反と変更後の成功を28行で表示し、続けて上の表の
得点を出す。すべて一致すると終了値0になる。

## M43 での修正の確認 (#564)

M43 の版で、`w` に上の再現手順で作った作業ディレクトリのパスを入れて実行する。

```sh
python3 -B research/unseen-lists-2/fixed_checks.py "$w" "$w/env-new/bin/python" "$w/env-mixed/bin/python" "$w/env-old/bin/python"
```

読み込めた258組の両版に、上限まで止まらない self_extend を除く14行を適用し、M42 の結果と
比べた。

- omegaconf の pop と set_index は、両版を合わせて157件ずつ失敗から成功に変わった。
  ほかの成否は変わらない。
- 候補の提案は、self_extend を含む15行で数えると omegaconf で613行増え、失われた提案はない。
- M42 で識別した4件（提案なしの napari 5c100223 を含む）は、いまも親だけで失敗する。
  新しく識別した修正はない。

修正を知った上での変更なので、M42 の得点は変えない。M43 以降の版では、
生成コードが M39 の時点と異なるため measure.py はエラーで止まる。M42 の再現には
M42 の版を使う。
