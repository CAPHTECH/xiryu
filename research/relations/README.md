# 同じ状態の観測から要求の候補を探す

観測名はプロジェクトごとに異なる。利用者AIが公開操作を選び、同じ対象・同じ時点の観測に下表の役割を割り当てる。
候補は要求の決定ではない。異なる鮮度の読み取り、意図的な順不同、部分成功などで成立しないことがある。

|分類|同じ行の入力|確認する関係|
|---|---|---|
|対応|member, readable|存在するなら読める|
|一致|left, right|型と値が一致する|
|保存|aborted, before, after|中断なら以前の値が残る|
|逆関係|forward, inverse|組を反転した多重集合が等しい|
|順序|keys, values, items|同じ位置を組にすると項目列になる|
|集約|count, items|件数が項目列の長さに一致する|
|帰属|global_failure, cases|全体の違反とケース違反の存在が同値であり、対象外に帰属しない|

## 使い方

[#337](https://github.com/CAPHTECH/xiryu/issues/337) の研究用スクリプト。
ルートで両Rustプロジェクトを release ビルドし、CaDiCaL を用意する。外部OSSの導入は不要。

```sh
p=research/relations
python3 -B "$p/review.py" "$p/example.json" --inventory
python3 -B "$p/review.py" "$p/example.json"
python3 -B "$p/review.py" "$p/networkx/example.json" --json
python3 -B "$p/examples.py"
python3 -B tests/run_tests.py -p test_relation_candidates.py
```

- [入力例](example.json)の rows は操作列 path と、末尾の観測 observations の配列。
  単一の時点で複数の対象を混ぜない。保存は操作前後の値を同じ行に入れる。
  cases は eligible と failed が真偽値のオブジェクトの配列で、同じ原因に限定する。
  一致と保存では null も有効な値。項目、正逆の対応は2要素配列のリスト。集約のみなら任意のリストと整数。
- 任意の source は Python、model は protocol DSFL。相対パスは入力ファイルの場所を基準にする。
  --inventory は flags の単純な宣言、Python 辞書の文字列キーと dict のキーワード、ログ名を突き合わせる。
  Python は実行しない。行番号は入力辞書や無関係な定数も拾い得る。実行の有無や意味の同一性は別に確認する。
- 役割名とフィールド名が一致すれば、必要な名前が揃った関係を選ぶ。異なる場合は bindings で
  役割から名前へ対応付ける。同じフィールド同士の比較は拒否。名前の意味や観測時点の自動推論は行わない。
  各行で観測が揃うかを改めて検査する。--json は最初の不一致、モデル証拠と質問を省略せず返す。
- 各コマンドの終了0は診断の完了。NO_CANDIDATES は名前から候補を作れなかった場合。
  ログの CONFLICT は実測の不一致、AGREE_ON_CHECKED は適用できた行だけの一致、
  PARTIAL は一致と欠測が混在、UNCHECKED は検査した行がない。missing は未取得・型の不適合、
  inactive は前件不成立。警告があるときにも欠測数を確認する。
- 真偽値の対応、一致、保存だけをモデルの一時コピーに invariant として追加する。
  元の induction が VERIFIED でない場合は停止する。前件付きの式は前件の否定を検査し、
  到達不能なら INACTIVE。候補の VERIFIED はモデル上で成立、VIOLATION は既存要求が許す
  反例。UNMODELED は未変換。この結果だけで実装の不具合を断定したり、意図的な非決定性を禁止したりしない。
  利用者が必要と認めた規則だけをDSFLに追加し、正常経路と反例を再検査する。

[前回](../observation-relations/README.md)の DiskCache は member と original の一致に
mark_delete → abort → reopen のモデル反例があり、実測でも6行中2行で不一致。
readable はモデル外で、存在した3行中2行で読めなかった。同一原因を二重に数えない。
bidict は修正前36時点のうち13時点で位置がずれ、修正後は0。これらは開発に使用した例。

## 別OSSでの評価

[#338](https://github.com/CAPHTECH/xiryu/issues/338)。
[比較条件](protocol.md)、[入力と役割](networkx/design.md)、[共通判定器](relations.py)を
[開封前のコミット](https://github.com/CAPHTECH/xiryu/commit/4817904)に固定した。
選定と検査作成を別のAI担当に分け、探索には a8c67db の networkx/classes のソースを使用。
選定した修正はその祖先にない。12列×6時点を両版2回ずつ再生。テストは修正側の該当ファイルを
親・修正側それぞれのライブラリで実行した。全3件とも親で2回失敗、修正側で2回通過。

|修正|通常検査 B|B と関係検査 E|根拠|
|---|---|---|---|
|[凍結後の clear_edges](https://github.com/networkx/networkx/commit/895963729231fe02153afe92ecc946a400247f1d)|見逃し|見逃し|凍結していない。別の件数・次数の警告は修正後も残る|
|[隣接先の和集合](https://github.com/networkx/networkx/commit/b17c43c8495f58a6b02abffa1471026a1650ab93)|見逃し|検出|列挙と件数・次数が一致しない。修正は UnionAtlas の長さの重複除去のみ|
|[多重辺のフィルター](https://github.com/networkx/networkx/commit/f21f284c7d985726878cd38195716b44e7d054b1)|見逃し|見逃し|非表示の隣接先が残るか直接調べていない。主辺の確認では足りない|

**0/3 → 1/3、追加1原因、喪失0。** B は頂点集合と主辺の有無のみ。
上流の既存ユニットテスト全体への追加効果ではない。
[操作列5の例](networkx/example.json)で DiGraph を無向ビューにし逆向きの辺を追加すると、
列挙4本に対し number_of_edges は5。修正後は4本。重複する隣接先を二重に数えていた。
列5と11（0始まり）の10時点で一致10件・集約7件の警告が解消した。
1件目でも同じ警告が両版にあり、3件目は両版で警告なし。
修正側の警告は計2/36列で、同じ別件の再現。独立した誤警報率は推定できない。
保存と帰属は未評価。適用した5種類で欠測や実行例外はなかった。

[集計](networkx/results.json)の extra と cleared は列番号・時点・関係名の組で、
検出への帰属は上流の差分とテストを見て判定する。全プロセスの経過時間合計は
検査3.993秒、回帰テスト7.692秒。git 展開、共通比較器の後処理、設計・判定を除く。
B と E は観測を共有し、個別の追加時間は未測定。条件は目的抽出で標本も小さい。

### 外部コードを含む再実行

信頼する履歴のみを隔離環境で実行する。CI は外部コードを取得・実行しない。

```sh
d=$(mktemp -d)
git clone --bare https://github.com/networkx/networkx.git "$d/networkx.git"
uv venv --python 3.11.17 "$d/py"
py="$d/py/bin/python"
uv pip install --python "$py" pytest==9.1.1
p=research/relations
"$py" -B "$p/evaluate.py" "$d/networkx.git" > "$d/raw.json"
"$py" -B "$p/summarize.py" "$d/raw.json"
```

正常終了0。regression_exit とログで失敗内容を確認する。3件目はソース展開で
テスト用 nx_loopback の登録がなく両版で警告が出た。
[設定](https://github.com/networkx/networkx/blob/f21f284c7d985726878cd38195716b44e7d054b1/networkx/conftest.py#L46-L70)
ではバックエンドを指定しなくても警告する。今回は標準実装で対象のアサーション失敗と解消を確認した。
