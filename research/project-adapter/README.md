# プロジェクト専用アダプターと LSP の接続設計

**研究用の試作。** [汎用の記録・照合手順](../../docs/api-audit.ja.md) を参照。
[audit.py](audit.py) は [dsfl_audit.py](../../scripts/dsfl_audit.py) の互換入口。照合器は draft-2 のファイルと既存の直列 Plan を
オフラインで照合し、判定に至る操作列を同じ DSFL で再検査する。正式 CLI には未搭載。
対象の言語やフレームワークに依存する処理は呼出し記録を提供する側に置く。

追加契約の [DSFL と設計検査結果](contract.md) では、API 条件と試行の帰属を扱う。
draft-1 から引数の形式と実効値を分け、記録に run_id と inventory_sha256 を追加した。
旧例の supplied から実効値は復元できない。移行時は不明なキーを欠測にし、
試行を確認できない古い記録は静的な見直しに限定する。

## 試す

[ビルド済みのチェックアウト](../../selftest/README.md) で Python 3.11 以上と CaDiCaL を使う。
リポジトリ直下で次を実行する。新しい試行ごとに異なる名前のディレクトリを使う。

```sh
p=research/project-adapter
d=$(mktemp -d)
run="$d/$(basename "$d")-payment"
python3 -B "$p/payment_demo.py" "$run"
python3 -B "$p/audit.py" --domain workflow "$p/payment.json" \
  examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml \
  --plan examples/conformance/payment/plan.json --run "$run"
```

[実行例](payment_demo.py) は既存の payment.step を上限1で駆動し、呼出し直前の
操作名と再試行回数を記録する。内部の conformance は4手目の ENABLED_REJECTED で終了1。
デモはこの違反を確認して report.json と calls.json を保存すると終了0。
照合器は実装や入力内のコマンドを実行しない。以下は出力の要点。

```text
3 conditions, 3 bound, 1 reached
conformance CONFORMANCE_VIOLATED exit 1
reached payment.step retry second_retry #4 rejected
different payment.step third
absent payment.step settle
```

4手目は拒否されたが、再試行回数が1の状態での呼出しは確認できた。回数が2の状態では
呼び出されず、決済確定操作は Plan にない。受理や決済の成功は主張しない。
試作の終了0は照合完了、不正な入力や DSFL との不整合は終了2。
元のテスト結果は conformance に別記する。機械処理では `--json` を付けて hold、
results、unlisted、scope.unresolved も確認する。

- `--run` を省くと操作の対応と Plan 上の位置まで、さらに `--plan` を省くと
  [一覧](payment.json) と公開操作の対応までを調べる。どちらも実測の到達は加算しない。
- `--run DIR` には固定 Plan と同じ実行の report.json が必要。calls.json がなければ
  実行済みの手でも API 到達は unknown。未実行の手だけなら skipped。
  途中停止時は当該ケースの violation.log と observations の共通部分を照合する。
  run_id、target、各ダイジェスト、手順の不一致は試行全体の帰属を保留する。
  別の記録ファイルに ID を付け替えたり、同じ試行名を使い回したりしないこと。
- `--null-default API PARAM` で、既定値が null と確認した引数だけを
  [arguments.dsl](../../scripts/api_audit/arguments.dsl) に投影する。複数指定できる。記録には
  `PARAM_form` と `PARAM_effective` を使う。[5通りの入力](contract.md) 以外の
  組合せはこのオプションでは扱えない。指定なしでは各分類を文字列として比較する。
- [evidence.py](../../scripts/api_audit/evidence.py) は各条件を判定し、根拠と trace を返す。
  照合器は判定モデルを check し、重複を除いた実測列を capability に渡す。
  各列の成立と evidence.dsl の終端状態を照合し、検査した列数を checked_paths に示す。
  0 は該当列なし。これは入力の真実性や全入力に対する実装の正しさの証明ではない。
  同じ分類の繰返しは冪等なので1回にまとめて渡す。異なる列が多く、OS の引数長や検査予算を
  超える場合はエラーになる。
- 回帰テストは `python3 -B tests/run_tests.py -p 'test_adapter*.py'`。実際の payment
  のほか、2キーの条件について一致、片側だけの2種、両方欠測、不一致という5分類の
  全32部分集合を制御した記録で確認する。一致を含む16件だけが reached。

## 既存の仕組みを DSFL で表す実験

新しいデータ契約を導入する前に、現行の直列 Plan の一部を2段階でモデル化した。
[従来の自己テスト](../../selftest/conformance/requirements.dsl) は実行全体の件数や判定を照合する。
ここでは通信の順序も検査する。リポジトリ直下で [ビルド](../../selftest/README.md) 後に実行する。

```sh
python3 -B research/project-adapter/check.py
```

[記録スクリプト](check.py) が native CLI と既存の payment.py の間で要求と応答を一時記録する。
元の Plan と実際の操作名の順、2回の reset のスナップショットの一致、拒否時の
スナップショット保存、ケース判定と終了値も確認する。各要求と応答の組を1つの遷移にし、
ケース完了と最終判定はレポートから追加する。これらは stdio の追加メッセージではない。

|モデル|役割|実測結果|
|---|---|---|
|[serial.dsl](serial.dsl)|接続、ケースごとの初期化、操作の受理・拒否、ケース完了と全体判定。操作数に依存しない|check は VERIFIED、明示探索10状態|
|[session.dsl](session.dsl)|payment の2ケースに限定し、受理回数と再初期化位置、必須操作と試行操作の拒否を区別|check は VERIFIED、明示探索16状態|

両方とも帰納法と1ステップ翻訳検証を使用する。共通モデルの初稿では
`forbid_state active when failed_required` がなく、帰納段階で「必須操作を拒否済みだがまだ実行中」
から始まる列が残り INCONCLUSIVE となった。初期状態から到達した実装の不具合とは判定できない。
拒否後は失敗状態へ移るという規則を補助不変条件として明示し、帰納検証が成立した。

- 上限2では最初の4手が受理され、再初期化後に4手受理、最後の試行で拒否。CONFORMS、終了0。
- 上限1では最初の3手が受理され、必須の4手目が拒否される。CONFORMANCE_VIOLATED、終了1。
  後続ケースは NOT_RUN。この失敗の報告自体は正しい。
- capability で上の2列を両モデルに照合し、4件とも SATISFIED。共通モデルで初回または
  2回目の reset を除いた列と誤った成功報告、個別モデルで2回目の reset を1手遅らせた列と
  誤った成功報告の計5件は UNSATISFIED。
- 一時コピーで個別モデルの report_success のガードだけを外すと check は終了1、VIOLATION。
  反例は handshake → first_reset → apply_first × 3 → reject_required → report_success。
  以上の判定がすべて期待どおりならスクリプトは終了0。

共通モデルは受理、許容された拒否、違反となる必須操作の拒否に分類した後の順序を検査する。
拒否の分類はこの例の Plan と支払い仕様に限る。任意の required_path で拒否が常に違反とは限らない。
case_pass はケースが実際に完了したという外部入力であり、共通モデルだけでは予定した総ケース数を
検査できない。capability は観測列と一致するモデル経路の存在を示す。通信の抽象化の正しさ、
任意のドライバーの正しさ、終了の保証、並列、PBT、通信エラー、内部 API の到達、LSP は対象外。

## 決定案

利用者AIがプロジェクト内で、対象API・入力条件と DSFL の操作の対応を管理する。
実行は既存のドライバーで行う。静的な情報が必要なときだけ、手元の LSP クライアント、
既存のソース解析、API 定義、手書きの一覧などを使う。最初はファイルで受け渡す。
言語サーバーの起動、設定、依存関係やビルドの管理を xiryu 本体に追加しない。

```text
利用者AI / IDE / 任意の LSP クライアント
  └─ 定義候補と出典 ──→ 利用者AIが対象と条件を確認 ──→ API一覧
                                                        │
DSFL + obs.toml + Test Plan ──→ conformance ──→ 実行レポート ─┤
                                  ↕                      ├─→ 照合 → 次に調べる項目
                         xiryu-stdio/v1                  │
                                  ↕                      │
プロジェクト専用ドライバー ──→ 実装の呼出し境界 ──→ 任意の実測記録 ─┘
```

|利用目的|必要なもの|分かる範囲|
|---|---|---|
|従来のテスト|[既存の実行契約](../../docs/conformance-driver.en.md) と仕様・観測定義|駆動した応答の適合性。固定 Plan と PBT は現状のまま|
|仕様の棚卸し|API一覧と検査対象の DSFL|提供された対象のうち未対応のもの。実行は不要|
|テスト設計の点検|上記と固定 Plan|どのケースに対応操作があるか。具体的な引数は未確認|
|実行後の点検|上記と対応するレポート、必要な箇所の実測記録|どの呼出しと条件を実際に観測したか|

新しい一覧や記録がなくても従来のコマンドは実行できる。[SDK](../../sdk/README.md) は
テストランナーとの橋渡しを続ける。追加データを stdio の応答や Plan の未知フィールドに
入れない。現行の [Plan 読み込み](../../xiryu-forge/test_plan.py) は未知フィールドを拒否する。
[bindings](../../scripts/plan_bindings.py) の別ファイル方式を参考にする。ID の作成と使用の
照合には既存の bindings を使い、今回の記録に複製しない。

## LSP から得る情報

対象ファイルとビルド構成を先に決める。最初は既存の IDE や利用者AIから取得した結果を使う。
専用の収集器を作る場合も、以下を実装する任意の外部ツールとする。

|取得手段|利用方法|判断を保留するもの|
|---|---|---|
|[documentSymbol](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_documentSymbol)|対象ファイルごとの関数・メソッド候補、位置、階層を取得|平坦な結果から所有関係を断定しない。公開範囲、再エクスポート、動的生成は別途確認|
|[signatureHelp](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_signatureHelp)|呼出し位置の候補と引数表示を照合|省略可能性、既定値、オーバーロードの識別を表示文字列だけで確定しない|
|[callHierarchy](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_prepareCallHierarchy)|呼出し元やテスト候補の探索|実行済みかどうか、実際の引数、永続化や副作用|

サーバーの対応機能を確認し、未対応・取得失敗・解決不能な範囲を一覧に残す。
対象範囲を横断する名前検索は調査の補助とする。結果が空でも公開APIがゼロとは判定しない。
同名関数や別の型のメソッドは候補を分ける。安定した ID は利用者AIがプロジェクト内で割り当て、
行番号をキーにしない。名前だけの自動結合は行わない。ソースの変更時は対応を再確認する。

[既存のソース解析](../../scripts/dsfl_source.py) の operations と signals も候補にできる。
`xiryu-source-review/v1` の静的な推測を実測として流用しない。LSP のない CI では
レビュー済み一覧と対象リビジョンを照合して再利用する。

## 最小のデータ契約案

以下は [NetworkX の比較](../reach-blind/README.md) から作った説明用の架空のプロジェクト。
操作名、ケース、実測値は設計例。実験で得たログではない。

### 1. プロジェクトに保存する一覧

```json
{
  "schema": "xiryu-api-inventory/draft-2",
  "target": "graph-demo@r1",
  "scope": {
    "include": ["graph.public"],
    "exclude": ["graph.internal"],
    "unresolved": ["graph.generated"]
  },
  "apis": [
    {
      "id": "graph.shortest_path",
      "origin": "lsp:graph.py:42",
      "review": "included",
      "modes": [
        {"id": "pair", "when": {"source_effective": "value", "target_effective": "value"}, "actions": ["find_pair"]},
        {"id": "all", "when": {"source_effective": "null", "target_effective": "null"}, "actions": []}
      ]
    },
    {"id": "graph.johnson", "origin": "manual:public-api", "review": "candidate", "modes": []}
  ]
}
```

- target の識別子は同じソース・構成を表すプロジェクト定義の値。実運用ではコミットとビルド構成を含める。
  出典は再調査用の参照。収集器を使う場合はサーバー名・版と取得範囲も保存する。
- review は candidate（要確認）、included（対象）、excluded（理由必須）のいずれか。
  included には1件以上の条件を要求する。引数の区別が不要なら空の when で1件登録する。
  例では片側だけ実効値が null になる2条件が未登録。未登録条件の網羅性は保証しない。
- キーは API ID と条件 ID の組。when は呼出し境界で観測できる分類名と値の完全一致を
  指定キーごとに要求する。例では明示的な null は supplied。既定値適用後にしか記録できず
  省略と区別できないときはキーを欠測にする。任意式、ソースコード、実データは渡さない。
- actions は対応する DSFL の公開操作名の配列。空は未対応。複数条件が同じ操作に対応してもよい。
  その場合、操作名だけで具体的な条件を計画済みとしない。対象 API の範囲と要求上の意味は
  利用者がレビューする。対応付けだけでは要求の十分性を示せない。

### 2. 1回の実行に付随する任意の記録

```json
{
  "schema": "xiryu-api-calls/draft-2",
  "target": "graph-demo@r1",
  "run_id": "trial-17",
  "inventory_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "plan_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "report_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "calls": [
    {"case": "simple", "step": 1, "action": "find_pair", "api": "graph.shortest_path",
     "facts": {"source_form": "supplied", "target_form": "supplied", "source_effective": "value", "target_effective": "value"}}
  ]
}
```

ハッシュは例示用。最初は直列の固定 Plan に限定する。実行ラッパーが試行ごとに新規の
作業ディレクトリを用意する。ラッパーは試行ごとに異なる run_id を発行し、
実行開始前にドライバーへ渡す。ドライバーは開始時にその値を記録する。ラッパーは別途
保持した試行IDと照合し、事後の記録にIDを補わない。オフラインでは試行ディレクトリ名に
元のIDを残し、対応を確認できなければ保留する。inventory_sha256 は起動時に固定した
一覧ファイルの生バイトの SHA-256。ドライバーは reset と step の順を記録し、呼出しの直前に
実引数から facts を取得する。実行後にラッパーが同じ実行の case ID、Plan レポートの
plan.sha256 と、保存したレポートの生バイトの SHA-256 を付ける。stdio は case ID を
渡さないため、リセットとケース順の一致を確認できない場合は結合しない。

step は reset を除く1始まり。同じ手で複数の API を呼ぶ場合は発生順に別行とし、
異なる呼出しの facts を合成しない。実装の応答と副作用は引き続き obs.toml と
conformance で検査する。呼出しを試みたことと、受理・状態更新・内部の分岐到達を分ける。
記録はドライバーによる申告。ハッシュは取り違えの検査に使い、実行バイナリの同一性や
申告の真実性を保証しない。生の引数と具体的な利用者IDはローカルに留める。

## 照合と利用者AIへの返却

1. 一覧の版、必須キー、ID の一意性を検査する。不明な版や矛盾した入力では集計を中止する。
   target、run_id、inventory_sha256、plan.sha256、report_sha256 を照合する。さらに plan.document.inputs を
   現行の domain、spec、obs、model の入力ダイジェストと照合する。対応が確認できない場合は
   動的な評価を保留し、静的な結果と分ける。
2. DSFL から既存の公開操作を取得し、各条件に結び付けた操作名の存在を照合する。
   操作が存在しても、効果の記述や観測の正しさは別に確認する。
3. Plan の case、step、action と、実際のレポートの実行済み範囲を照合する。
   NOT_RUN は実行済みに含めない。中断後の手は推測しない。観測配列に失敗した手が
   ない場合は対応を一意に決められる violation.log も参照する。
4. 対応する手の同じ API 呼出しで when の全キーが一致した場合だけ条件到達とする。
   比較可能な不一致、キー欠測、記録なしを区別する。未登録の呼出しは一覧見直しの候補。
   対応外の操作で同じ API を呼んでも自動的に対応を追加しない。
5. 既存の適合判定と並べて短い差分を返す。未観測の条件や不明な対象は別掲し、
   すべてを一つの合格率にしない。対象の分母はレビュー済みの登録条件数。
   一覧が空、または実行情報がない場合に100%を返さない。

次は find_pair が実在し、上の記録と実行レポートが整合した場合の表示案。

```text
登録条件 2   対応あり 1   呼出し確認 1
要確認   graph.johnson                公開対象か確認
未対応   graph.shortest_path/all      両端の実効値が null の場合の戻り型を確認
到達     graph.shortest_path/pair     simple #1
範囲不明 graph.generated              取得範囲を再確認
```

利用者AIは対象外なら理由を残し、必要なら要求・操作・観測・テストを追加する。
例では「両端の実効値が null のとき、辞書として参照できるか」を対象バージョンの契約から確認する。
同じ条件で再実行し、差分と従来の適合判定を確認する。観測できた実装挙動をそのまま
要求に昇格させない。詳細の参照先には出典、ケース、手番号、欠測キーを残す。

## 現行実装で確かめた境界

ビルド済みのチェックアウトで次を実行できる。新しい契約の読み込みは行わない。

```sh
p=examples/conformance/payment
xiryu-forge-rs/target/release/xiryu conformance --domain workflow \
  examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml \
  --cmd "python3 -B $p/payment.py 1" --plan "$p/plan.json" --json
```

終了1、CONFORMANCE_VIOLATED。second_retry の4手目で ENABLED_REJECTED。
plan.results の observations は reset と3手目まで。violation.log には4手目の
rejected もある。後続の reject_third_retry は NOT_RUN。この結果だけでは、
実装内部のどの関数にどの引数を渡したかまでは判断できない。

## 試作の境界

最初の試作は研究ディレクトリ内のオフライン照合に限定する。入力ファイル内のコマンドを
実行したり、言語サーバーへ接続したりしない。静的な比較は既存の仕様読込みから得た
公開操作を受け取り、実行時の照合は既存レポートを読み取る。表示と判定処理を分け、
機械向けには条件ごとの根拠を返す。試作の終了0は集計完了、2は不正入力とする。
テストの終了値はレポートからそのまま引用する。

|条件ごとの出力|値の候補|
|---|---|
|mapping|対応あり、未対応、参照先不明|
|plan|操作あり、操作なし、Plan 未提供|
|runtime|到達、観測した呼出しでは条件不一致、観測不足、未実行、照合保留|
|evidence|出典、ケース、手番号、比較したキーと分類、欠測理由|

全記録の帰属を確認してから判定する。同一条件に複数の実測があれば、一度でも一致した条件を1件だけ到達と数える。
不一致と欠測も根拠に残す。一致がなく、記録が一部でも欠けていれば観測不足。
未実行は対応する手が全て未実行と確認できた場合に限る。版や試行の取り違えは
照合保留を優先し、到達数には含めない。

## 評価の順序と判断基準

1. LSP なしで、手書き一覧と既存の payment、NetworkX の例を使って静的な照合を試す。
   同名 API、未登録条件、未解決の範囲、未対応の操作を区別できるか確認する。
2. 実測ファイルを任意で追加する。省略と明示的な null、途中停止、異なる試行の混入、
   1手での複数呼出しをテストする。記録を外した場合の既存 verdict・終了値・SDK 結果は不変。
3. 同じ一覧形式を異なる2言語の LSP と非 LSP の情報源から作る。収集できた正しい候補数、
   見逃し、誤候補、利用者の修正時間を手作業と比較し、独立した収集器の保守価値を判断する。
4. 未知の修正を用いる評価では対象 API と引数モードを探索前に確認する。探索者に修正を
   開示せず、同じ予算で一覧提供の有無を比較する。条件到達数と追加検出数を分ける。

初期段階では汎用プラグイン管理、言語別サーバー配布、独自のテストランナー、
変異ツールの統括、PBT の縮小途中や並行実行との結合は扱わない。

## 自己テストへの適用

```sh
d=$(mktemp -d)
python3 -B research/project-adapter/selfcheck.py "$d/study"
```

対象は [決済の自己テスト](../../selftest/conformance) から呼ぶ内側の
`xiryu conformance`。拒否時に状態を保存するか初期化するかで失敗理由が変わるため、
[照合条件](selfcheck.json) に上限とサービスの動作を手で登録した。
[旧仕様](baseline) は変更前の DSFL と Plan を固定し、観測設定で新しい理由フラグだけを無視する。
両モデルを check し、同じ現行ドライバーを使う。各試行は直列で各ケース1操作、
1操作につき内側の CLI を1回呼ぶ。起動直前の引数を記録し、実行順でケースと対応付ける。

| 試行 | 変更点 | 上限2 / 上限1 / 上限1で拒否時初期化 | 外側の結果 |
|---|---|---|---|
| baseline | 旧仕様・旧 Plan | reached / reached / unresolved | CONFORMS 0 |
| model | 新仕様・旧 Plan | reached / reached / absent | CONFORMS 0 |
| full | 新仕様・新 Plan | reached / reached / reached | CONFORMS 0 |
| old_swap | 旧仕様・旧 Plan の上限1で拒否時初期化 | reached / different / unresolved | CONFORMS 0 |
| new_swap | 新仕様・旧 Plan に同じ変更 | reached / different / absent | CONFORMANCE_VIOLATED 1 |

実験スクリプトは正常に集計できれば終了0。各試行の audit.json が照合結果、
calls.json が呼出し記録、report.json が外側の判定、run_*.json と .log が内側の判定と操作順。
swap ではサービスの動作を変更し、4操作・適用3・拒否1のまま
ENABLED_REJECTED が REJECTED_STATE_CHANGED に変わる。新仕様は EFFECT_MISMATCH を返す。
照合だけでも入力の違いを捕捉できるが、理由の検査には観測と DSFL が必要だった。
既存の Python テストは元の理由を検査済み。今回の差は外側の DSFL と Plan に限る。
条件の網羅性や未知の不具合に対する検出率は評価していない。

## 終了コードが同じ判定の照合

[公開契約](../../README.md#exit-codes) の check 終了3から、利用者側の AI が
「初期状態が存在しない」「帰納ステップが成立しない」の2条件を選んだ。
[既存の証拠テスト](../../tests/test_check_evidence.py) にも両方の入力例がある。
[照合条件](verdict/inventory.json) には入力ファイルとモードを登録した。
期待する判定は [DSFL](../../selftest/verdict/requirements.dsl) で指定する。

変更前の [判定モデル](verdict/requirements.dsl) に対する静的照合では
empty は no_plan、cti は unresolved だった。既存の Python テストは操作列を
直接再生しており、外側の Plan は今回の比較用に用意した。未解決の操作名に対応する
遷移が他の名前でも存在しないことを確認し、cti と終了3の制約を追加した。

```sh
p=research/project-adapter
d=$(mktemp -d)
python3 -B "$p/audit.py" --domain workflow "$p/verdict/inventory.json" \
  "$p/verdict/requirements.dsl" "$p/verdict/observation.toml"
python3 -B "$p/verdict_check.py" "$d/study"
```

| 試行 | empty | cti | 外側の結果 |
|---|---|---|---|
| baseline 旧モデルで empty のみ実行 | reached | unresolved | CONFORMS 0 |
| model 新モデルで empty のみ実行 | reached | absent | CONFORMS 0 |
| full 両方を実行 | reached | reached | CONFORMS 0 |
| collapse 終了3をすべて VACUOUS と解釈 | reached | reached | CONFORMANCE_VIOLATED 1 |

両スクリプトの正常終了は0。各試行の audit.json で到達、report.json で外側の判定を確認する。
full と collapse の empty.json は VACUOUS（sanity）、cti.json は INCONCLUSIVE
（inductive_step）でいずれも終了3。collapse は観測側だけを意図的に変更し、
cti で EFFECT_MISMATCH になる。入力への到達率が同じでも観測側の誤りを検出できた。
この実験は条件生成の自動化や未知の不具合に対する検出率を評価していない。
