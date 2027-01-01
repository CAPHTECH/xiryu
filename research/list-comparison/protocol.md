# M33 list 参照検査の事前条件 (#541)

M32 (e882848) の4検査が、設計に使わなかった OSS の修正を識別するか。
M31 でメッセージによる抽出漏れがあったため、対象ファイルの非マージ変更をすべて残す。

- [FrozenList](https://github.com/aio-libs/frozenlist) の Python 実装
  frozenlist/__init__.py、v1.0.0 (d93b82b4) から v1.8.0 (48324aff) の33組。
  FROZENLIST_NO_EXTENSIONS=1 で凍結前の FrozenList(iterable)。
- [BoxList](https://github.com/cdgriffith/Box) の box/box_list.py、
  5.0.0 (1289508a) から 8.3.0 (ee7d668d) の14組。BoxList(iterable)。
  Box は過去の model-oracle の候補一覧にあり、本評価のクラスは未使用。

開始版を除き終端版を含む。変更 SHA、親 SHA の順。変更 SHA 先頭8文字が
e882848 の research にある組はなかった。開始版のファイル、生成対象と
初期化、タグ、パス、件数、SHA を確認した。変更の件名、差分、追加テストを
開く前に条件、組、実行コードを push して結果を保存する。
同じ担当者が履歴を参照でき、開封順は自己申告。第三者の盲検ではない。

```sh
git -C /tmp/x33/frozenlist log --no-merges --format='%H %P' v1.0.0..v1.8.0 -- frozenlist/__init__.py | LC_ALL=C sort
git -C /tmp/x33/box log --no-merges --format='%H %P' 5.0.0..8.3.0 -- box/box_list.py | LC_ALL=C sort
```

## 検査と採点

- 各親の対象ファイルのみから test source --api-coverage --compare-list を生成。
  モデルと観測は examples/api/coverage、domain protocol。ドライバー・対応付けなし。
  COVERAGE_INSUFFICIENT (3) を要求。モデルの照合は行わない。
- 4操作 extend、insert、pop、reverse の check(make) を変更せず両版へ適用。
  各操作、各版で別の CPython 3.11.17 プロセス、標準ライブラリのみ。
  信頼済み履歴と固定テンプレートに限る。1組4行、計188行を記録する。
  候補生成なし、準備障害、検査例外、成功を区別する。
- 分母は既定の可変状態、整数要素で、既存の公開 list 操作の内容、長さ、
  返り値、例外、順序、位置、所属が親で契約違反となり、変更後に解消することを
  開封後の別の直接検査で確認できた組。生成例にない操作、スライス、重複も含む。
  API 固有の仕様は上流の文書・テストで確認する。機能追加だけ、凍結専用、
  設定依存、辞書・ネスト変換専用、型、表示、シリアライズ、性能、互換性、
  テスト・文書・版番号だけの変更は除く。混在時は対象優先。
  対象の判別や直接再現ができない組は未判定とする。
- 確認した修正のうち同じ原因で1候補以上が親だけで失敗すれば検出、他は見逃し。
  生成なしも見逃しに含める。準備障害で判別できない場合は未判定。
  分母ゼロでは率を出さない。両版失敗や前提差は加点せず別記する。
  4操作の全成功は list との同値性や他の入力での正しさを保証しない。
