# DSFL が区別できない変化を調べる

`xiryu test source --structure` で公開操作の対応とモデルの構造を一緒に確認します。
通常の `test source` と同様、ソースを読みます。アプリを実行するには別途
`--probe-python` の指定が必要です。既存の `structure` と kernel の判定基準は変わりません。

## まずモデルとソースを見る

ビルド済みのチェックアウトと CaDiCaL を使います。

```sh
x=xiryu-forge-rs/target/release/xiryu
p=research/observation/outbox
"$x" test source --structure --domain protocol --source "$p/service.py" \
  "$p/initial.dsl" "$p/initial.toml"
```

終了3です。`structure.summary` に native の `structure --strict` の要約、
`structure.result` に判定を記録します。例では登録後に有効な操作がなく FAIL です。
終端として許すかは仕様の判断です。詳細な証拠は単独で `structure --strict` を実行して確認します。
coverage が COVERED でも、未記述の API や入力までは調べていません。

Python では既定の抽出に添字の取得・代入・削除も含めます。`operations` の
`missing_action` はモデルに同名の操作がないことを示します。別名には
`--operation Class.method=action` を使います。指定すると対象は列挙した操作に限られます。
`boundary_sites` は引数の先頭・末尾参照、slice の型検査、大小比較の行と検査候補です。
`review_inputs` はメソッド名からの提案です。入力の型、事前条件、ガードによる保護は要確認です。

## 実行して照合する

信頼できるテスト専用の Python ドライバーでのみ使用します。通常の権限でコードが実行されます。
書き込みや外部通信は隔離されません。初期化可能な使い捨てのデータを使ってください。

```sh
w=$(mktemp -d)
"$x" test source --structure --domain protocol --source "$p/service.py" \
  --driver "$p/service.py" --probe-python python3 \
  "$p/initial.dsl" "$p/initial.toml" >"$w/report.json"
jq '.probe.plan' "$w/report.json" >"$w/plan.json"
"$x" conformance --domain protocol "$p/initial.dsl" "$p/initial.toml" \
  --plan "$w/plan.json" --cmd "python3 -B $p/service.py" --check-properties
```

上の source は終了3、submit の dispatch は observed です。再生は CONFORMS、終了0です。
登録を繰り返せないモデルなので比較した法則は0件です。

- ドライバーは標準入力が終端の状態でスクリプトとして起動し、トップレベルに
  reset()、step(action)（applied または rejected と詳細の組）、snapshot() を残す必要があります。
  標準出力への独自ログや実行中の終了は使えません。各操作列の前に reset() を呼び、
  全体を2プロセスで反復します。各30秒です。結果不一致や例外は終了2です。
- 到達可能な各操作、native の stutter 型の冪等性と COMMUTES の各組について、
  幅優先で最初の実行可能な前置列を1つ選びます。初期状態1個、決定的な入力操作16個以下、
  状態変数の値の組合せ1024以下、既存 Plan の長さ・件数制限内に限ります。
  反復は1回と2回、順序は AB と BA の最終状態を比べます。到達できない組は no_path、
  拒否されたケースは rejected に分け、差の件数には含めません。
- `dispatch` は step 中の同一スレッドで、指定ソースの Python 関数本体に入ったかを示します。
  observed は間接呼び出しを含みます。not_observed は今回の呼び出しを観測できず、
  not_exercised は操作自体を試せなかった場合です。別ファイル・別スレッド・ネイティブ実装は追跡しません。
  `probe.calls` は操作別の呼び出し集合です。`observed_inputs` は組み込みの引数に見つかった
  空・非空、負整数、slice の特徴の和集合です。値の網羅性や個別引数との対応は保証しません。
- `probe.differences` の cases は `probe.plan.cases` と `probe.traces` の0始まりの添字です。
  比較にはマッピング前の JSON スナップショットのハッシュを使います。
  `--watch-sequence data` は step のグローバル変数 data をリスト化し、長さと内容の
  ハッシュも比べます。有限で読み出しに副作用がなく JSON にできる列だけを指定します。
  隠した状態や表現の違いも検出するため、要求として区別すべき差かを確認してください。

出力は `xiryu-source-review/v1` の追加フィールドです。終了3は確認事項あり、0は今回の範囲で
指摘なし、2は入力・監査・実行のエラーです。適合性の判定は再生した conformance で確認します。

## 過去に見逃した操作での再評価

[OSS 評価の準備](../research/oss-blind/reproduce.md)で Sorted Containers の履歴と
BLIND_PYTHON を用意し、ルートで次を実行します。

```sh
python3 -B research/oss-blind/after/structure.py "$w/sorted"
```

元のモデルで24ケース・12組を生成し、リスト内容に冪等性4組と可換性4組の差が見つかります。
例えば先頭を削除すると長さが4011→4010→4009と変わりますが、モデルではすべて非空です。
通常の投影で再生すると修正前後とも CONFORMS です。スライス代入は missing_action、
extend は not_observed で、実際には update を呼んでいました。

開封後に人が追加した2操作で再検査すると、逆順の範囲と空入力で対象 API に到達します。
各障害に対応する1ケースを取り出して再生し、親で ENABLED_REJECTED（終了1）、
修正版で CONFORMS（終了0）を確認するとスクリプトは終了0です。
この検査は既知事例の再検証です。盲検での追加検出は0件のままです。
