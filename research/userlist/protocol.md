# M37 UserList の追加検査の評価条件 (#550)

M36 (740f020) の通常4検査と M34〜M36 の追加4検査を、設計に使っていない
[CPython](https://github.com/python/cpython) の collections.UserList で比べる。
2017年1月1日 UTC 直前の first parent 上の版 06c0dca5 から v3.14.0
(ebf955df) まで。[抽出コード](select_pairs.py)の範囲で開始版を除く
Lib/collections/__init__.py の非マージ変更73組から、トップレベルの
UserList の class 行から AST の終端までの文字列が変わった全5組を残す。
[変更 SHA と親 SHA](userlist.pairs)の順。件名での絞り込みはしない。
変更 SHA の先頭8文字は 740f020 の research に一致がなかった。

開始版のクラス、Doc/library/collections.rst と Lib/test/test_userlist.py、
対象数と SHA を確認した。開始版の文書は、新しい列を返す演算が実装クラスの
インスタンスを作ろうとすると述べる。加算はその型で返り、スライスは list
だった。開始版のスライステストは値だけを比べている。この差を知った上での
仮説検査であり、独立した盲検ではない。条件、標本と実行コードを push し、
生成検査の実行結果も別途 push してから変更の件名、差分、テストを開く。
同じ担当者が履歴にアクセスでき、開封順は自己申告。

## 測定

- 親のクラス定義のみをソースとして既存の comparison_report を使用。
  test source --api-coverage --compare-list、domain protocol と examples/api/coverage、
  ドライバー・対応指定なし。COVERAGE_INSUFFICIENT（3）を要求する。
- 通常は extend、insert、pop、reverse の check。追加は check_self_extend、
  check_reinitialize、加算とスライスの check_result_type。両方の期待型を
  UserList、exact=True とする。対象は派生クラスを作らず UserList 自身。
  操作の仕様と適用可否は開封後に照合する。型の仮説だけでバグと決めない。
- 信頼する履歴に限り、親から生成した同一の例を両版で実行する。各実行は
  Linux CPython 3.11.17 の別プロセス。標準の MutableSequence と
  _collections_abc を利用し、切り出したクラスのコードは変更しない。
  各5秒、仮想メモリ256 MiB。候補なし、準備失敗、資源制限、検査の例外、
  成功を区別する。5組×8行の JSON Lines。歴代の Python 全体は実行しない。

## 採点

整数要素、既定設定の既存の公開 list 操作（自己追加、再初期化、重複、
コピー、スライス、返り値の実行時クラスを含む）の契約違反が親だけで起こると
上流の要件と独立の直接検査で確認できた変更組を分母にする。新機能だけ、
互換性、型注釈、書式、表示、性能だけの変更は対象外。混在時は対象優先。
判別・直接再現不能は未判定。分母ゼロなら率は出さない。

通常4件と追加4件の各群で、同じ原因により親だけ失敗し変更後に成功した
生成例があればその組を検出。候補なしも見逃し。資源・準備の障害は未判定。
両版での失敗、仮説と仕様の差は検出に含めず別記。開始版ですでに見えた差を
除いた集計も記す。対象が小さく、未知の修正一般への検出率は推定しない。
