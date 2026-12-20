# 通常の PBT と未観測操作への誘導を OSS の修正履歴で比較する

**旧版で通った操作列を使う3方式のいずれも、通常テストに対する追加検出は確認できなかった。** 一方、旧版で見つけて別枠で残した2入力の差は、後の同一コミットで解消した。旧版での違反を候補から捨てるとこの情報を失う。

## 結果

| 対象 | 実装・テスト変更 | 修正後のテストで再現 | 共通比較対象 | 通常テストで検出 | 通常 PBT の追加 | 誘導の追加 | 混合の追加 |
|---|---:|---:|---:|---:|---:|---:|---:|
| [ordered-set](results.json) | 4 | 0 | 0 | 算出不可 | 算出不可 | 算出不可 | 算出不可 |
| [python-dotenv](../dotenv/results.json) | 13 | 8 | 7 | 0 | 0 | 0 | 0 |

- [ordered-set の事前条件](protocol.md)を 4b20e84 で固定。32変更中の対象4件のうち3件は親でも確認テストが成功し、2ae3eff は親で例外となった。事前に定めた assertion 失敗の条件を維持した。
- [python-dotenv の事前条件](../dotenv/protocol.md)を 37aa41b で固定。3件は親でも確認テストが成功、2件は確認不完全、23509f2 は親のテストが修正版で失敗した。共通7件には空白、引用符、BOM、不正行の復旧などの修正が含まれる。これらの不具合がすべて評価開始後に混入したとは限らない。
- 旧版で通った通常探索と誘導探索の各24シードを固定し、混合には偶数シードの誘導と奇数シードの通常探索を使った。1方式あたり最大288操作。誘導候補はそれぞれ11操作と121組、10操作と100組で、すべての操作と隣接ペアが含まれた。通常テストとドライバーで呼び出しの計測単位も異なる。優先対象を絞れず、選択肢にない入力や観測を操作順の変更だけで補うことはできない。

### 旧版ですでにあった差

python-dotenv v0.10.3 では `B=a  b` の値が `a` に切り詰められ、`C=c\t# tail`（実際はタブ）の値にはコメントまで残った。旧版でこの違反を確認し、[別枠の2検査](../dotenv/existing/results.json)を開封前に固定した。どちらも [7b172fe](https://github.com/theskumar/python-dotenv/commit/7b172fe24830bb8fd8cd943b73570e8cd6515ba1) の親で2回違反、修正版で2回適合し、通常の親版テストは両版で成功した。開封後に確認した上流テストには連続スペースのケースも含まれる。タブとコメントの差の解消を別の障害とは数えない。

この別枠の共通比較対象は5件で、追加は1変更。同じ入力が修正版でも失敗した変更を除外しているため、主評価の7件と分母が異なる。**未知の退行検出率には加算しない。** 事前の独立障害15件、通常テスト見逃し10件に達せず、最適配分は決められない。履歴を開封済みのため次回は回帰用に限る。これは時系列で入力を隔離した比較で、AI の学習履歴からの独立性や AI 単独・汎用 PBT に対する優位性は未確認。

## 再現

Python 3.13.5、pytest 8.4.2、Git、tar、Bash とビルド済み checkout を使用。信頼できる [ordered-set](https://github.com/rspeer/ordered-set) と [python-dotenv](https://github.com/theskumar/python-dotenv) の完全な履歴を用意し、絶対パスをそれぞれ `ordered` と `dotenv` に設定する。旧版のコードを実行するため、使い捨て環境でリポジトリのルートから実行する。採点時のファイルは 37aa41b に固定した。操作列の再生成用シェルスクリプトは開封後に当時の実行コマンドをまとめたもの。

```sh
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONHASHSEED=0
bash research/ordered/regenerate.sh ordered "$ordered"
bash research/ordered/regenerate.sh dotenv "$dotenv"
out=$(mktemp -d)
python3 -B research/ordered/evaluate.py "$ordered" > "$out/ordered.json"
python3 -B research/dotenv/study.py "$dotenv" > "$out/dotenv.json"
python3 -B research/dotenv/study.py "$dotenv" --existing > "$out/existing.json"
```

再生成スクリプトは旧版で計測を行い、固定した操作列との一致で終了0。採点は固定ファイルのハッシュを照合してから実行する。終了0は集計成功を表す。各行の runs は親版、修正版の順に各2回。テスト実行は対象ファイルに限定し、未計測の入力に対する適合は保証しない。
