# M42 別の未見標本で list 検査を測り直す (#562)

**確認した11件の修正のうち、いまの版が提案する検査は3件を識別した。
M39 の時点の検査では1件だった。** 増えた2件は、M41 で加えた代入と削除の検査による。

| 検査 | 識別 / 確認済み修正 | omegaconf | urwid |
|---|---:|---:|---:|
| M39 の時点（f9fcd10）が提案する9検査 | 1/11 | 1/7 | 0/4 |
| 現在（cd92659）が提案する10検査（主な結果） | 3/11 | 1/7 | 2/4 |
| 提案を問わない全10検査 | 3/11 | 1/7 | 2/4 |

[事前条件](protocol.md)と実行コードを 3708a7d、[結果](results.jsonl)を d809839 として
順に push してから、全285組の件名と差分を開いた。開封順は自己申告。担当者（AI）が
上流の履歴を学習済みの可能性があり、第三者の盲検ではない。分母は2つの
プロジェクトに偏るため、一般の検出率は推定しない。

## 確認した修正

| 変更 | 親の挙動 | 上流の根拠 | 結果 |
|---|---|---|---|
| [omegaconf b3d68af3](https://github.com/omry/omegaconf/commit/b3d68af3) | `x.copy()` と `copy.copy(x)` が要素を共有する | test_shallow_copy | shallow_copy が識別（M39 の時点でも） |
| [urwid 2985ed71](https://github.com/urwid/urwid/commit/2985ed71) | `del x[-1]` が削除後に IndexError になる | 件名 | delete_index が識別 |
| [urwid 50680a57](https://github.com/urwid/urwid/commit/50680a57) | スライスへのイテレータの代入と `extend` が TypeError になる | 本文「list との互換性を壊さない」 | set_slice が識別 |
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

[直接検査](confirm.py)は生成コードを使わず、11件すべてで親だけの違反を確認した。

## 見つかった検査側の問題

1. **例外の派生クラスを失敗とする（誤検出）。** omegaconf の ConfigIndexError は
   IndexError の派生クラスで、`except IndexError` で捕まえられる。検査は例外の型の
   完全一致を求めるため、現在の版が提案した検査のうち pop、set_index、set_slice が、
   正しい動作をそれぞれ40組の変更後の版で失敗とした。失敗するとそこで検査が止まり、
   続きの手順にある不具合も隠れる。
2. **途中から候補が出なくなる。** omegaconf の ListConfig は2021年3月の f221ae61 で
   `__len__` を別ファイルの基底クラスへ移した。それ以降の39組では、MutableSequence を
   継承しているのに候補が1つも出ない。確認した修正のうち4件がこの範囲にある。

どちらも別の変更で直す。上の得点は変えない。

事前に決めた数え方では、終端の版で提案された検査の失敗は9件あり、誤検出は0件。
加算とスライスの結果が通常の list になる8件は、型の約束が見当たらず前提外とした。
残る1件は napari の TypedMutableSequence で、`copy.copy` の結果への append が元の列に
現れる実際の差。終端の omegaconf には候補が出ないため、この数え方では上の誤検出が
見えない。

## 事前に決めた判断

- 確認した修正は11件で、目標の10件に届いた。
- 見逃しのうち、`pop` に整数型でない添字を渡す操作が a7e0a5a2（omegaconf）と
  283327e2（urwid）に共通する。`__index__` を持つ値を受け入れ、文字列を TypeError で
  拒むという list との比較で表せるため、この検査を1回だけ加える。
- その後は list 検査の拡張を終える。負の刻みのスライスの読み取りと削除、負の添字の
  insert、index の範囲、`==` の見逃しは1プロジェクトずつなので、検査を加えない。

共通と判断した根拠は `pop` だけで、両者の症状は違う（前者は正しい値を拒み、後者は
例外の型が違う）。同じ症状に限る読み方なら、該当なしになる。

## 分母から除いた差

操作の比較で差が減ったが、除いたもの。

- 機能追加: omegaconf f676e1e5（extend、index など）、4e81e63a（+）、c28ed3e5（右側の +）、
  f3e5b2b7（スライスへの代入）、5e862af0（reverse、+=、index の範囲指定）。
- 仕様変更: omegaconf b7aaf58e（extend の例外）、66e00b42（ハッシュ不可にした）。
- 上流の根拠がない: napari 5c100223 はスライスへのイテレータの代入で要素が消える
  不具合を直したが、根拠は差分内のコメントだけだった。set_slice は識別したが、
  提案されていない。omegaconf の 8eca8951 と 9976bdbf は例外の型だけが変わった。
- 読み込み方による見かけの差: omegaconf 6b5ed3f8 の deepcopy。親パッケージの初期化を
  省いたときだけ ImportError になり、通常の読み込みでは差がない。

どの環境でも読み込めなかった27組は測っていない。差分を読んだ範囲で list の契約に
関わる修正は urwid c5eb9667 だけだった（`remove` が値の代わりに位置を渡す）。
Python 2 だけで動くため未判定とした。

不具合を持ち込んだ変更も1件あった。mongoengine 6a4c342e 以降は、長さ3の列で `x[-4]` が
例外にならず `x[-1]` を返す。添字で読む操作はどの検査にもない。

## 限界

- 凍結した[操作の比較](operations.py)は、列を読めなくなると途中で止まり、例外の
  派生クラスも差とする。開封後にこの2点を直した[比較](explore.py)を両版へ適用し、
  151561ba はこれで見つけた。比べた操作の範囲に限る。
- 7クラスのうち5クラスでは、分母に入る修正がなかった。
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

両 diff は空になる。confirm.py は親の違反と変更後の成功を22行で表示し、続けて上の表の
得点を出す。すべて一致すると終了値0になる。
