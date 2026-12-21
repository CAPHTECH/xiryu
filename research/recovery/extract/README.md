# 既存実装からの初稿と再生（#315）

基点 6f730ec の [Python](../../observation/outbox/service.py) 通常モード、ac3eb64 の [TypeScript](orders.ts) と [委譲先](store.ts)。注文は7、空から開始、各ケースは新しい状態に戻す。外部効果はメモリ上の通知待ちで、実際の送信・耐久性は対象外。
実装を知る担当が先に [照合表](gold.json) を固定した。復元担当とは分離したが、第三者の業務要件ではない。

## 測定と判断

操作名、状態変数と通知先を指定した対応付け課題。未知の項目を自由に発見する力は測れず、天井効果がある。独立した要求との比較は[辞書更新例](../README.md)を参照。
同じモデル設定の独立した3会話、各1回、3分以内、同一の [指示](prompt.txt)。
A は3ソースだけ（約20秒）、B は加えて初期 DSFL に対するファイル別 AST レポート（約30秒）、C はさらに [LSP結果](lsp.txt)（約30秒）。
各会話の提案を A.json、B.json、C.json に保存。事前の解答や実行結果は渡していない。
操作・代入は記号で照合し、ガードと効果は担当が読み合わせた。Python の submit は公開操作名であり、orders 非空による重複拒否の位置は service.py:33 の step。入口ラベルを step.duplicate に対応させた。3案が拒否位置を特定した証拠には数えない。TS の !saved は未保存、outbox.append と queued=true は各実装の enqueue、queued=false は dequeue。拒否は書き換えなし。

|種別|Python + TS の正解|A 対応|B 対応|C 対応|
|---|---|---|---|---|
|入口|1+2|3|3|3|
|更新|3+6|9|9|9|
|拒否分岐|1+2|3|3|3|
|通知効果|1+2|3|3|3|

各分類の静的な漏れ・誤対応・未確認は0、再現率と適合率は各100%。抽象化した初期化、診断、未対応の入力名、他モードや Preview は分母外。
全初稿の DSL は構文エラー（unknown directive、2）。実行可能な初稿は各0/2。読解の一致を実行成功に数えない。
文法を指示に含めなかった影響がある。各案で同じ遷移なので、担当が1回、共通の構文修正を施し [Python](implementation.dsl) と [TS](orders.dsl) を作成した。
各群に同じモデルとリプレイ結果を適用した。独立の試行を水増ししない。

|根拠と抽象化|静的な判定|実行確認|
|---|---|---|
|service.py:17–21 submit、step の receipt。注文一覧を saved、戻り値を receipt、通知を queued に投影|対応。初期 spec では queued 欠落、receipt は非観測|duplicate の1回目で3項目、2回目の拒否で不変を確認|
|orders.ts:7–11 submit → store.ts:5–8 Ledger.persist、別名 target|対応。AST でも代入2件。LSP 定義は Ledger のみ。Preview.persist は同名の到達対象外|submit と cancel 後の再 submit で3項目|
|orders.ts:14–19 cancel|対応。saved の8、15行は読取りで、16行が解除。queued の17行と receipt の18行も解除|withdraw の2操作目で解除し重複取消を拒否|

Node 26.13.0 が実際の TS を実行。ドライバーが未知の操作を取消に変換せず、エラーで停止することも確認する。Python 3.13.5 で replay.py は約2.2秒。両モデルの check は VERIFIED（0）、厳密な structure は両方 FAIL（1）。Python は受理後の行き止まり、TS は操作順で有効性が変わる。有限な操作の再生成功と別問題。
全群で正常版の警報0/2。実装側の固定対照は Python の missing_message と lost_on_retry、TS は一時コピーの target.queued への代入を false にする。saved だけなら0/3、同じ入力で全観測にすると3/3（書込み欠落2件で EFFECT_MISMATCH、重複拒否時の消失で REJECTED_STATE_CHANGED、各1）。固定 Plan と seed 7 の PBT で確認。
再生前は静的対応だけで実行確認0件、再生後に3件を実証。B−A、C−B は各分類・検出とも追加0、喪失0。同じ記述を得た小例なので新しい常駐 LSP や変換器を導入する根拠は得られなかった。

## 再現

ビルド済みのルート、Node 26、uv、npm と Python を使う。A と再生には LSP 不要。AST は既存の不完全な seed を入力し、終了3は要確認、2は失敗。

```sh
p=research/recovery/extract
o=research/observation/outbox
w=$(mktemp -d)
python3 -B "$p/replay.py"
uv venv --python 3.12.13 "$w/env"
uv pip install --python "$w/env/bin/python" -r scripts/source_review/requirements.txt
"$w/env/bin/python" -B scripts/source_review/verify.py
mkdir "$w/read"
cp "$p/orders.ts" "$p/store.ts" "$o/service.py" "$w/read/"
for f in "$w/read/"* "$o/languages/orders.rs"; do
  "$w/env/bin/python" -B scripts/dsfl_source.py --domain protocol --source "$f" "$o/initial.dsl" "$o/initial.toml" > "$w/$(basename "$f").ast" || test $? = 3
done
npm install --ignore-scripts --no-audit --no-fund --prefix "$w/lsp" typescript@5.9.3 typescript-language-server@4.3.4
b="$w/lsp/node_modules/.bin"
timeout 30 python3 -B "$p/lsp.py" "$b/typescript-language-server" "$w/read" "$b/tsserver"
```

verify.py の5テスト成功（0）。Python、TS、Rust、Swift、Kotlin、Go で queued と receipt、非Python 5例で cancel の欠落（Rust は Orders.cancel）を確認。
TS のみ言語サーバーの定義と参照を取得。型・呼出し階層と他言語の LSP は未計測、他4言語の実装実行も未確認。索引に出ない参照は不在とみなさない。
