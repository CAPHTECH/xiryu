# 修正を読む前に作った12ケースは何を見逃したか (#524)

**主集計は0/1件検出、`|=` を含めると0/2件検出、未判定1件**。
演算子の追加と既存の更新不具合の修正が重なる場合の優先順位は事前に決めておらず、
開封後に機能追加を除く条件を優先した。値ビューを列挙しても、そのビューの
`count` メソッドを検査したことにはならなかった。修正履歴から既知の入力を
与えた [M24](../paired-replay/README.md) と対象・入力が異なり、検出率の比較はできない。

## 手順と結果

候補8件から過去の研究資料に SHA がある3件を除外した。
公開履歴の開始版で疎通を確認し、候補の差分や件名を見る前に
[条件](PROTOCOL.md)、[対象5組](pairs)、入力と判定コードを
[abef5e0](https://github.com/CAPHTECH/xiryu/commit/abef5e0) で固定して push した。
コミットは検査内容を固定した記録で、開封順は担当者の申告による。
同じ担当が選定と開封後の判断を行い、履歴にアクセスできた。
別の評価者を使った独立盲検ほどの情報隔離はない。

2成分の差分24行から12ケースを生成した。旧モデルはすべてを拒否する仮説で、
実際の親版の仕様を表さない。両版に同じ要求側プランを使用したため、
M23 の新旧別プラン用の集約は使っていない。検査は各回の初期化と投入の後に
1操作だけを行う。整数の入力、例外の扱い、値と順序の期待は
[ドライバー](driver.py)で指定した。CLI に渡るのは合否を表す段階と操作結果。
確認できるのはこのドライバーが調べた範囲に限る。

呼び出した更新は代入、削除、pop、setdefault、update、引数なしの popitem、
clear、コピーへの代入。長さ、キーの存在と検索、順逆の列挙、各ビューの列挙を調べた。
各版で利用できる API は異なる。未検査の例は位置指定の popitem、peekitem、
bisect 系、irange、index、ビューの count・index・集合演算、辞書結合演算子。
違反が出た場合は対象とドライバーの例外を結果だけでは区別できず、原因の追試が要る。

[結果](results.jsonl)は各組で親、修正版の順。各版2回、全20実行で
12ケースがすべて PASS、CONFORMS (0)。修正版の警告は0/5。反復は独立標本に数えない。
開封後に上流の変更を調べ、次のように集計した。

|修正|変更と判断|
|---|---|
|[008fa623](https://github.com/grantjenks/python-sortedcontainers/commit/008fa62317d71a448c274b14e93a4a1db6015f02)|静的検査対応。説明、警告の書式、仮引数名の変更。対象外。|
|[1fa41688](https://github.com/grantjenks/python-sortedcontainers/commit/1fa416889c70c3ba4071d0563aa164805baf27c3)|値ビューの count で辞書参照を修正。対象内、見逃し。|
|[2678a78b](https://github.com/grantjenks/python-sortedcontainers/commit/2678a78b6dacbe2352bff7876a26759d84971dac)|辞書の結合演算子3種を追加。機能追加として主集計から除外。下記も参照。|
|[2b037039](https://github.com/grantjenks/python-sortedcontainers/commit/2b037039bb16c81ddc1ee94e88c44aa85eed2810)|参照循環によるメモリと GC の負荷を改善。性能は対象外。|
|[ccec8d4b](https://github.com/grantjenks/python-sortedcontainers/commit/ccec8d4beb31b6d46142e2a051db60088671d756)|内部のメソッド名と呼び出し箇所の変更。公開操作の不具合を示す例がなく未判定。|

## 開封後の追試

[追試](confirm.py)は別に保存した。どちらも初回の検出には含めない。

- 2個のキーに同じ値 7 を設定し、values().count(7) を呼ぶと親で
  未定義の _dict による NameError、修正版で 2。初回は値ビューの列挙までだった。
- 同じ辞書に `d |= {0: 9}` を行うと、Python 3.9 では親も演算を受け付ける。
  長さは3で 0 を引くと9だが、キーを列挙すると [1, 2]。修正版は [0, 1, 2]。
  親で継承した演算の不整合を既存動作の修正に含める場合でも、初回は update しか
  使わずこの演算を見逃しており、検出は0/2になる。

ccec8d4b の変更には上流テストの変更がなく、update、copy、列挙、
シリアライズの呼び出しを確認した。開封後に両版で {3:4, 1:5} に {2:9} を
update し、元の辞書、copy、pickle で保存・復元した辞書の items と values が
ともにキーの昇順で一致した。これ以外の入力での不具合の有無は分からない。

## 再現

Linux x86_64、CPython 3.9.25、xiryu 19a583e の release ビルド。
信頼できる環境で行う。過去の外部 Python コードを実行する。
リポジトリ直下で次を実行する。既に完全な clone があれば再利用できる。

```sh
git clone https://github.com/grantjenks/python-sortedcontainers.git /tmp/sorted || exit $?
p=research/blind-dict
python3.9 -B "$p/replay.py" /tmp/sorted > /tmp/m25.jsonl &&
  diff -u "$p/results.jsonl" /tmp/m25.jsonl &&
  python3.9 -B "$p/confirm.py" /tmp/sorted
```

再生は10行の JSON を出力する。違反は記録されるため、再生スクリプトの終了値0
だけで適合を判断しない。保存結果と一致すれば diff は無出力で0。
追試は親、修正版の順に各2行、上記4結果が一致すれば終了値0。
