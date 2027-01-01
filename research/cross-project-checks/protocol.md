# M31 検査候補の横断評価の事前条件 (#537)

M30 の静的選択で、別の OSS の未見の修正をどこまで検出できるか。
候補の生成範囲、選択で残った範囲、固定例が実際に識別した修正を分けて報告する。

## 固定した範囲

- [collections-extended](https://github.com/mlenzen/collections-extended) の
  collections_extended/setlists.py、v1.0.0 (05f6c811) から v2.0.2 (310129b1)。
  setlist に iterable を渡す。CPython 3.9.25。
- [python-utils](https://github.com/WoLpH/python-utils) の python_utils/containers.py、
  v3.6.0 (dbfcb6a5) から v4.2.2 (8f835ace)。UniqueList は iterable を
  位置引数に展開し、SlicableDeque は iterable をそのまま渡す。
  CPython 3.11.17 と typing_extensions 4.16.0。
- 各開始版を除き終端版を含む。次の結果を extended.pairs、utils.pairs に
  修正、親の順で保存。修正 SHA 先頭8文字は edd1133 の research に該当なし。
  8組と12組をすべて残す。

```sh
git -C /tmp/x31/extended log --no-merges -i --grep='fix\|bug' --format='%H %P' v1.0.0..v2.0.2 -- collections_extended/setlists.py | LC_ALL=C sort
git -C /tmp/x31/utils log --no-merges -i --grep='fix\|bug' --format='%H %P' v3.6.0..v4.2.2 -- python_utils/containers.py | LC_ALL=C sort
```

件数、SHA、タグ、パス、開始版の API と候補、初期化を確認した。
過去に扱った more-itertools は除いた。件名、差分、候補版のテストを読む前に
条件と実行コードを push し、実行結果を保存する。担当者は履歴にアクセスでき、
開封順は自己申告。情報を隔離した独立盲検ではない。

## 実行と採点

- 各親の対象ファイルだけで test source --api-coverage --select-checks
  --suggest-sequences を使う。domain protocol、examples/api/coverage の model.dsl と
  obs.toml、ドライバー・対応指定なし。COVERAGE_INSUFFICIENT (3) を要求する。
  これは候補生成用で、モデルの正しさやプランの評価を含まない。
- 対象は通常の整数、既定設定での公開操作。setlist は __setitem__、add、discard、
  UniqueList は __setitem__、SlicableDeque は __getitem__ を調べる。
  順序違反を拒否する仕様を求めないため rejected_slice は適用しない。
  通常の sequence について選択・保留・生成なしを区別する。各組3行または2行、
  計48行。選択と保留の両方で親からの同じコードを両版の別プロセスで実行する。
  保留分は --suggest-sequences の未選別例を使う比較用で主検出には含めない。
  候補の内容と対象のコードは変更しない。信頼した履歴に限る。
- 開封後に対象クラスの公開操作による内容、順序、検索、長さ、返り値、
  例外、コピーの修正を別の直接検査で確認する。固定例が覆わない操作も含む。
  通常の整数を使うスライスも対象。機能追加のみ、互換性、性能、型・文書、
  内部検査、他のクラス、明示的な非既定設定のみの変更は除外。混在は対象優先。
  同一コミットは一組。直接検査で親の契約違反と修正版の解消を確認できた組が分母。
  対象の有無や再現性が確定できない場合、対象の実行環境障害は未判定。
- 当該原因で選択済みの例が親で失敗し修正版で成功すれば検出、他は見逃し。
  比較用も同条件で別記。両版失敗、前提不一致、生成なしも明記する。
  分母ゼロでは率を出さない。標本外の検出率や優位性を推定しない。

開始版での疎通時、setlist.add のコピー独立性と UniqueList.__setitem__ の
検索・列挙の検査が失敗した。両方とも保留分で、これらの入力は既知である。
開始版の例外を検出に数えず、該当する修正があれば事前に観測済みと明記する。
