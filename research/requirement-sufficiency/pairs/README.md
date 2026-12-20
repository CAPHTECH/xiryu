# 単独で試した観点の間に何が残るか

**別々に試した条件を同時に満たす列を生成できた。** 新規対象 pyee では12件で実行可能な2因子の組を41組中40組カバーした。履歴上の追加検出は乱択・単一値優先と同数だった。登録のタイミングを変える不具合は全30候補でも見逃した。

## 次の1件を提案する

リポジトリ直下で、ビルド済みバイナリと CaDiCaL を使って実行する。

```sh
p=research/requirement-sufficiency/pairs
python3 -B "$p/check.py" -v
python3 -B "$p/gaps.py" blinker "$p/tested.json"
python3 -B "$p/gaps.py"
```

[入力例](tested.json)では、一時接続の正常終了・通常の例外と、ミュート中の中断を確認済みと仮定する。出力は remaining 3、next が temporary と abort、seen_separately が true。利用者の AI が返せる質問は「一時接続中に BaseException で中断しても、後の通知から受信者を外す必要がありますか」。実験の完全な操作列では終了後の emit を加える。引数なしでは凍結した比較と各群で残った組を出力する。終了0は集計成功。未検査は不具合を意味しない。

- [plan.py](plan.py) の AXES に人が定義した因子と値を置く。入力はこの順序で値を並べた配列のリスト。実際に確認したものだけを渡す。繰り返しは重複除去し、候補外の列は拒否する。検査済みという申告自体は検証しない。
- 直積から操作列を作り、[Blinker](blinker.dsl) と [pyee](pyee.dsl) の workflow で check と capability を実行する。後者で到達できた列だけから全ペアを計算する。[gaps.py](gaps.py) は保存した候補集合を使い、未検査の組が最も多く増える1列を選ぶ。同点のときは候補順。全組を試した後の提案は null。全列の網羅とは異なる。
- DSFL が検査するのは実験条件の整合性と列の存在まで。pyee の throwing は実際にコールバックが例外を投げる場合に限る。登録解除後は投げられないため48列中18列を除外した。実装上の効果は独立した [trial.py](trial.py) がログ、登録状態、例外、戻り値を照合する。DSFL が実装への適合を証明したとは解釈できない。

## 既知の事例での確認

[前回](../perspectives/README.md)の Blinker の G と H に muted × abort を対照として加え、全5値を単独で試した状態から開始した。欠けていた3組の一つが temporary × abort である。上の入力例はこの3組のうち一つを先に表示する別の例で、実験の開始集合は [plan.json](plan.json) に保存した。

[00e3d22](https://github.com/pallets-eco/blinker/commit/00e3d22) の親では一時接続中に通常の Exception を継承しない中断を受けると、例外は伝播したが受信者が残り、外側でも通知された。修正版は内側だけに通知。終了時の自動解除という説明と旧実装が食い違った。ほかの5組では差なし。既知の事例であり、生成器が abort という概念を発見したわけではない。

## 新しい OSS に対する盲検予備評価

[開封前の計画](protocol.ja.md)と[凍結記録](freeze.sha256)を参照。pyee 9.0.4 の EventEmitter の公開契約に基づき、イベント名3種、登録方法2種、解除方法4種、実行時の例外の有無を定義した。実装本体・テスト本文・修正差分を開く前に生成と期待値を固定した。ローカルのハッシュであり第三者の事前登録ではない。過去の学習情報を除外できない。

| 12件の選び方 | seed 7 | seed 19 | seed 31 | U が見逃した変更の検出数 |
|---|---:|---:|---:|---:|
| 乱択 | 35/41 | 32/41 | 32/41 | 各1件 |
| 未試行の単一値を優先 | 35/41 | 34/41 | 35/41 | 各1件 |
| 未試行の2因子の組を優先 | 40/41 | 40/41 | 40/41 | 各1件 |

各シードで同じシャッフル順を使い、同点をその順で解決した。plan.json の群名末尾は順に 0、1、2。30列の結果から各群を抽出し、複数列が同じ変更を検出しても1件とした。実行時間を揃えた比較ではない。

**このモデルでは全41組を試すには最低13件必要。** イベント名×解除方法だけで12列が必要になる。さらに3種類のイベント名で throwing を試すには、解除せずに維持する keep の3枠を全て使う。keep × normal にはもう1枠必要となる。各シードで追加提案1件を含む13列でこの下限に到達した。開封後の網羅度の確認で、表の比較には含めない。一般の最適性は主張しない。

### 何を検出したか

v16.1.1 までに pyee/base.py が変わる第1親系列18変更を確認した。各親と変更後に、親の tests/test_sync.py（U）と全候補を別プロセスで各2回実行した。[結果](results.json)の changes は親、変更後、対応する outcomes 添字2個。cases は feasible と同じ順で、不一致を期待値と実測値の順に保存した。

- [41f2cb8](https://github.com/jfhbrook/pyee/commit/41f2cb8) の親では特定イベントを全解除すると、受信者は0人になっても event_names() がその名前を返した。購読中のイベント集合という説明と食い違う。開始版から存在し、解除方法を remove_event とした6列で同じ差が出た。修正後は解消。イベント名の一覧を観測しなければ、この6列でも差が出なかった。
- U はこの親で12件成功。変更後に旧テスト test_listener_removal が1件失敗した。旧テストが解除済みの内部辞書のキーを参照し、修正版ではそのキーが削除されたため。旧実装で通るテストであり、不具合の検出には数えない。修正後に追加されたテストは採点に使わなかった。
- 残る変更では固定した30列に差がなく、後続の退行検出は確認できなかった。18変更には型や文書の変更もあり、障害の分母ではない。単一の事例で検出力の差は推定できない。

### 開封後の追試

[345aff3](https://github.com/jfhbrook/pyee/commit/345aff3) を見てから、通知前または通知中に同じ関数を解除し、once または on で再登録する[4列](replacement.py)を加えた。[実測](replacement.json)は各通知の戻り値、累積呼び出し番号、残る登録数。通知前の再登録では差なし。通知中の再登録では親が新しい登録を1回目に消費してしまい、修正版では2回目から呼ばれた。3回目も呼ばれたのは on だけだった。初期の因子に「通知中の操作」がなかったため、全ペアを網羅してもこの違いは表現できない。次の独立評価候補は、状態を変える操作を処理前・処理中・処理後のどこに挿入できるかを検査する方法である。

## 全再現

Python 3.12.13、pytest 9.2.0、mock 5.2.0、typing-extensions 4.16.0 を使用した。外部の過去版コードを実行するため、信頼する取得先を隔離環境で使う。上の check.py は外部コードを実行せず、モデルからの計画再生成と保存結果の検査を行う。

```sh
cd research/requirement-sufficiency/pairs
tmp=$(mktemp -d)
git clone --no-checkout https://github.com/jfhbrook/pyee.git "$tmp/pyee"
git clone --no-checkout https://github.com/pallets-eco/blinker.git "$tmp/blinker"
uv venv --python 3.12 "$tmp/env"
py="$tmp/env/bin/python"
uv pip install --python "$py" pytest==9.2.0 mock==5.2.0 typing-extensions==4.16.0
"$py" -B plan.py > "$tmp/plan" && cmp plan.json "$tmp/plan"
"$py" -B score.py "$tmp/pyee" "$tmp/blinker" > "$tmp/results" && cmp results.json "$tmp/results"
"$py" -B replacement.py "$tmp/pyee" > "$tmp/replacement" && cmp replacement.json "$tmp/replacement"
```
