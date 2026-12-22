# プロジェクトの API 条件と DSFL・テストの照合

利用者の AI が「公開 API のどの操作を、どの入力条件で調べたいか」を整理し、
xiryu が仕様、計画、実測のどこまで根拠があるかを返す。ビルド済みのチェックアウトで使う
実験用スクリプト。Python 3.11 以上と CaDiCaL が必要。プロジェクトの実装言語は問わない。

## 責務とデータの流れ

|担当|入力と成果物|
|---|---|
|利用者と AI|公開契約・ソース・既存テストから候補と出典を挙げ、対象範囲、除外理由、観測可能な条件、対応操作をレビューして一覧を固定する。IDE や LSP の利用は任意|
|プロジェクトのドライバー|既存の xiryu-stdio/v1 を実装する。実測が必要なときだけ、実際の呼出し境界で分類した入力を別ファイルに記録する|
|[dsfl_record.py](../scripts/dsfl_record.py)|明示したドライバーを conformance で起動し、直列の固定 Plan と実行順から実測にケース ID と手番号を付ける|
|[dsfl_audit.py](../scripts/dsfl_audit.py)|プロジェクトのコマンドを実行せず、一覧と公開操作、任意の Plan と実測を照合する。判定列を [DSFL](../scripts/api_audit/evidence.dsl) で再検査する|
|利用者と AI|不足の理由を確認し、要求、観測、ケース、ドライバーを必要に応じて修正する。前の結果を保存して新しい試行で再評価する|

## 最小の実行例

リポジトリ直下で実行する。対象プロジェクトで使うときは scripts へのパスを絶対パスにし、
プロジェクト直下から実行できる。spec と obs は既存の宣言的 DSFL と観測定義を使う。

```sh
p=research/project-adapter
d=$(mktemp -d)
run="$d/$(basename "$d")-payment"
set -- "$p/payment.json" --domain workflow examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml
python3 -B scripts/dsfl_audit.py "$@"
set -- "$@" --plan examples/conformance/payment/plan.json
python3 -B scripts/dsfl_audit.py "$@"
python3 -B scripts/dsfl_record.py "$@" --run "$run" --cmd "python3 -B $p/payment_demo.py --driver"
# この例は意図した違反で終了1。別途、照合を実行する。
python3 -B scripts/dsfl_audit.py "$@" --run "$run"
```

静的照合では3条件が対応済み、Plan 追加後は2条件が実測待ち、1条件は操作なし。
記録では上限1のサービスが4手目を拒否し CONFORMANCE_VIOLATED、終了1。
照合は終了0で reached 1件、different 1件、absent 1件となる。
拒否を確認した条件も呼出しには到達している。ケースの成否は conformance で読む。
記録の終了値を別に保持し、後続の照合成功でテスト失敗を消さない。

## 接続契約

[一覧の例](../research/project-adapter/payment.json) の schema は xiryu-api-inventory/draft-2。
target には対象の版と構成を識別できる名前を使う。scope の include、exclude、unresolved
に範囲を残す。apis の各要素は固有の id、出典 origin、review、modes を持つ。
candidate は未判断、excluded は reason 必須。どちらも modes は空で分母に入らない。
included は1件以上の条件を持つ。条件は API 内の id、公開操作名の配列 actions、
文字列の分類値を並べた when で表す。空の when は呼出し自体を確認する。
分類キーの末尾 _form は supplied か omitted、_effective は null か value だけに使える予約語。
別の意味の分類には key_shape など他の名前を使う。
複数の条件を同じ操作に割り当ててもよい。実行結果や期待値を入力条件に混ぜない。

記録は任意。--cmd には信頼できるコマンドだけを明示する。--check-properties と
--timeout 秒を指定できる。記録先 --run には毎回末尾の名前も異なる新規ディレクトリを指定する。
ドライバーは起動時に XIRYU_AUDIT_RUN_ID を読み、XIRYU_AUDIT_EVENTS が指すファイルに
次の形式で UTF-8 の JSON を1行ずつ書く。stdout は従来のプロトコル専用とする。

```jsonl
{"run_id":"trial-17"}
{"op":"reset"}
{"op":"step","action":"prepare","calls":[]}
{"op":"step","action":"publish","calls":[{"api":"post","facts":{"channel":"mail"}},{"api":"post","facts":{"channel":"web"}}]}
```

- 先頭は渡された ID。各 reset に1行、拒否を含む各 step に1行を実際の順で記録する。
  calls は同じ手の呼出しを順に並べる。呼出し直前にその時点の facts を保存する。
  1手に0件でも行を省かない。キー欠測は省略し、生の引数や機密値を残さない。
- 同じ呼出しの全キーが一致するときだけ条件を満たす。別の呼出しの部分一致を合算しない。
  省略と明示的 null を区別する場合は [追加契約](../research/project-adapter/contract.md)
  に従い、既定値が null の引数だけ --null-default API PARAM を指定する。
- 記録側は report.json に元の JSON を保存し、試行 ID、reset、操作名、件数を照合後、
  [calls.json](../research/project-adapter/README.md#最小のデータ契約案) に対象、試行、
  一覧・Plan・レポートのダイジェストと呼出し列を保存する。既存の同形式の記録も照合可能。
- 記録成功時は conformance の終了値 0、1、3 を返す。INVALID_TRACE は5で帰属を保留する。
  入力不正、起動失敗やイベント不整合は終了2。記録失敗時は calls.json を照合に使わない。
  照合の終了0は処理完了、終了2は入力または検査エラー。--json で結果を取得できる。

## 再検証の判断

|判定|次に確認すること|
|---|---|
|unmapped / unresolved|操作の未指定、名前違い、既存操作との意味の重複を確認してから要求を追加する|
|no_plan / absent|Plan を用意する。対応操作が現れない場合は必要な前提操作からケースを作る|
|held / skipped|hold にある帰属の矛盾、先行する違反や未実行ケースを先に調べる|
|unknown / different|未観測のキーや欠測を確認する。既知の別条件なら入力や前提状態を見直す|
|reached|元の判定、観測値、違反理由を確認する。誤った結果を区別できる対照実験も行う|

同じ一覧で再評価し、API ID と条件 ID ごとの差を見る。一覧を変えた場合は分母や条件の変更を
別に報告する。unlisted、scope.unresolved、candidate も残す。全条件への到達だけでは
一覧の網羅性、意味の正しさ、内部の分岐通過、記録の真正性は保証できない。
自己検証例では [終了コードの取り違え](../research/project-adapter/README.md#終了コードが同じ判定の照合)
を両条件に到達したまま DSFL が検出した。並列、PBT、自動的な条件生成とソース変更は対象外。
