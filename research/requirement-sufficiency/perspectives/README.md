# 通知の要求から抜けた観点をどう見つけるか

**Blinker で、診断を AI に渡すだけでは固定チェックリストを上回らなかった。** 実行済みで期待にも合う項目を機械的に後回しにすると、新しく調べる候補は6枠中3件から6件になった。ただし、この方法でも履歴上の差を拾えなかった。

## 入力と診断

[事前計画](protocol.ja.md)に沿い、[Blinker 1.6.2 の公開契約](https://github.com/pallets-eco/blinker/blob/1.6.2/src/blinker/base.py)とドキュメントを使った。実装本体を読まず、ASTから Signal の公開メソッド名・行番号・docstring を抽出した。[対応表](cases.json)の16候補、操作名、期待値は人が与えた。AI が独自に考えた候補とは区別する。

[review.py](review.py) は宣言された操作名・状態変数、[観測設定](obs.toml)、[開始版の実行記録](baseline.json)を別々に調べる。check で元の安全性を確認し、記述された列は capability で到達可否を確認する。外部期待値は有限グラフの同じ列の全到達先と比較する。操作名が欠ける場合は unmodeled、宣言済みでも行けなければ unreachable。期待に対応する状態変数がなければ missing_observation。実装の実行と一致判定は独立に記録する。実行記録は指定した列全体の終点、観測設定は直接フィールドのみ扱う。名称が同じでも意味が同じかは人が確認する。

| [診断例](diagnosis.json) | 判定 | 次の確認 |
|---|---|---|
| C　2人に通知 | モデルでは2件、該当列は未実行 | 登録を2回行った後の呼び出し回数を確認する |
| J　引数と返却値 | 操作列は実行済み。件数のみ観測 | 受信者が受け取ったデータと返却ペアを調べる |
| M　送信元0 | 送信元を区別する操作も観測もない | 0で登録したとき1からの通知も届いてよいか |
| P　同期受信者への非同期送信 | ラップして呼ぶ操作と戻り値の識別がない | 返すのは登録した受信者か、ラッパーか |

16候補のうち9件は操作が未記述、3件は操作があるが期待項目がモデルにない。残る4件はモデルと一致。観測設定にない項目を要する候補は8件、記録に同じ操作列がない候補は12件で、両者は重複する。8観点のうち時間はミュート区間、並行性は非同期呼び出しだけを表す。時計や同時実行の競合は扱わない。

[自由回答](choices.jsonl)はメニュー提示前の1回。4案中、同一テストで接続と解除を行う案は既存。送信元指定・弱参照・複数送信元での解除は確認候補。いずれも挙げたメソッド名は架空のテスト名だった。後3件の行番号は disconnect に対応するが、他の前提までは裏付けない。自動採用できる要求は確認していない。

## 盲検比較

1.6.2 から 1.9.0 まで src/blinker を変更した第1親系列の26変更。開始版と各変更前後をそれぞれ別プロセスで2回実行した。修正履歴と実装本体を開く前に[候補、判定器と順位](freeze.sha256)を固定した。ローカルハッシュに第三者の時刻証明はない。モデルの事前学習で履歴を見ていた可能性も残る。

Qwen2.5-Coder-3B-Instruct Q4_K_M、温度0.65、seed 7/19。A は AI、P は A の先頭3件と Hypothesis が重複なしで選んだ3件、C は AI＋固定8観点、X は C＋診断。全方式に仕様抜粋、DSFL、初期ログを提示。P は有限メニューからの生成であり、適応的な探索や縮小は測っていない。予算は各6件。共通の16件を一括実行して選択分を採点した。プロンプト長、実行時間、実際の操作数は等しくない。

| 方式 | 通常順 seed 7 / 19 | 未確認の選択数 | 異なる観点数 | 不一致から一致に変わった候補 |
|---|---|---|---|---|
| A | ABDEFG / IKMPOJ | 3 / 6 | 4 / 5 | なし / M・P |
| P | ABDCEH / IKMANG | 3 / 5 | 6 / 4 | なし / M |
| C | ABDEFG / ABCDEF | 3 / 3 | 4 / 5 | なし / なし |
| X | ABDEFG / ABCDEF | 3 / 3 | 4 / 5 | なし / なし |
| X2（補助） | EFGHIJ / CEFGHI | 6 / 6 | 4 / 4 | なし / なし |

X2 は X の順位で、モデルと観測が期待に一致した候補を後回しにした。未確認数はこの操作で増えるため、精度の証拠にはならない。通常順の回答を見てから開封前に追加した[表示順反転](reverse.json)では A・C・X が全て ABCDEF。全方式で不一致から一致に変わった候補の選択は0件。文字順への偏りが大きく、AI単独の優位性も結論できない。

## 変更内容との照合

- [64423df](https://github.com/pallets-eco/blinker/commit/64423df) で M と P が両方とも改善。親版の test_signals.py は両版で20件成功。M は送信元0が全送信元用の内部識別子と重なり、1からも通知された。P は登録した受信者を返すという解釈に対してラッパーを返していた。変更後は元の受信者を返した。いずれも開始版から存在し、後から発生した退行の予測ではない。参照処理の変更で解消した仕様との差として、通常順 seed 19 の A と P に限り U が拾わない変更1件を捕捉した。上流がこの2件を個別に不具合認定した証拠はない。
- [0068cb4](https://github.com/pallets-eco/blinker/commit/0068cb4) で M は AssertionError になった。事前基準どおり検出成功から除外した。等値だが別インスタンスの整数を使うと、この変更で通知が復旧した。これは開封後の追試でのみ確認した。
- N は全版で内側のミュートを抜けた後に通知が届いた。入れ子の規定が不明で保留。K は評価コードが sender を位置とキーワードで重複して受けたため全版で TypeError。受信側の引数名を変えると全版で正常だった。K は凍結結果のまま評価不能とした。
- [00e3d22](https://github.com/pallets-eco/blinker/commit/00e3d22) の一時接続は BaseException で抜けると解除されなかった。G の通常終了と H の別の例外経路を個別に検査しても、この組み合わせを見逃した。開始版の connected_to の終了時解除という説明と実装の差である。
- U は親の tests/test_signals.py のみ。初回は非同期設定の欠落で失敗したため、親の pyproject.toml を復元して全て再実行した。[最終記録](results.json)では 7e2c85a と 783c338 で非推奨化に伴う旧テスト失敗が出た。障害の検出には加えなかった。変更数を分母とする不具合検出率は出さない。

[追試](followup.py)は別集計。開封後に送信元と返却ペアを[小さな別モデル](refined.dsl)に記述し、[再照合](refined.json)した。送信元0、続く1での呼び出し回数と、返却ペアの関数が元の受信者かを別々に確認した。開始版で後2つが mismatch、64423df で全て consistent、0068cb4 の例外時は送信元2項目を unchecked とした。固定した3列だけが対象である。これは改善の再現で、盲検での追加検出には含めない。

**研究判断**　AI に長い診断を渡せば優先順位が改善する、という仮説は支持されなかった。未確認の条件に予算を回す処理は機械化できる。次の独立評価では、候補を単独で並べる場合と、寿命×異常終了や識別×境界値のような組み合わせを作る場合を比較したい。開封済みの Blinker は開発用に限定する。

## 再現

ビルド済みのモノレポ、CaDiCaL、Python 3.11 以上で保存結果と診断ロジックを確認する。check.py は API の出典だけスタブを使う。終了0は意図した不一致を含めて実験の期待どおりという意味。

```sh
cd research/requirement-sufficiency/perspectives
python3 -B check.py -v
python3 -B audit.py
sha256sum -c freeze.sha256
```

全件の再実行は信頼するソースと隔離環境で行う。開始版の参照と既存テストを含む外部コードを実行する。Python 3.12.13 使用。results.json の changes は親、変更後、両者の outcomes の添字。followup.json も同形式で、refined.json はその outcomes と同じ順。

```sh
tmp=$(mktemp -d)
repo="$tmp/repo"
git clone --no-checkout https://github.com/pallets-eco/blinker.git "$repo"
uv venv --python 3.12 "$tmp/env"
py="$tmp/env/bin/python"
uv pip install --python "$py" hypothesis==6.177.1 sortedcontainers==2.4.0 pytest==9.2.0 pytest-asyncio==1.5.0
"$py" -B snapshot.py "$repo" 876a12a1988c1789799a1d6919abdce38a62a0ff "$tmp/base"
PYTHONPATH="$tmp/base/src" "$py" -B baseline.py > "$tmp/log" && cmp baseline.json "$tmp/log"
"$py" -B review.py "$repo" > "$tmp/diagnosis" && cmp diagnosis.json "$tmp/diagnosis"
"$py" -B select_cases.py > "$tmp/p" && cmp plans.json "$tmp/p"
"$py" -B select_cases.py --reverse > "$tmp/r" && cmp reverse.json "$tmp/r"
"$py" -B score.py "$repo" > "$tmp/results" && cmp results.json "$tmp/results"
"$py" -B score.py "$repo" --followup > "$tmp/followup" && cmp followup.json "$tmp/followup"
"$py" -B refined.py "$repo" > "$tmp/refined" && cmp refined.json "$tmp/refined"
```

生成を再試行する場合は[前回と同じ重み](../blind/README.md)と llama-cpp-python 0.3.38 で `MODEL=/path/to/qwen.gguf python -B generate.py "$repo"` を実行する。反転条件は `--reverse` を加える。推論の一致は保証しない。保存した回答を採点に使用した。
