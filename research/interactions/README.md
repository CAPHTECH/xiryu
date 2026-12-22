# 要求が重なったとき、どのケースが失敗するか

[#327](https://github.com/CAPHTECH/xiryu/issues/327) の結論。**重なる条件を指定すれば、正解の優先順位や混在 Plan を渡さずに #326 と同じ4操作を生成できた。**
全体の判定だけを観測すると差が消える。操作の役割、拒否する実装、観測対象は人手で与えた。
別題材では既存テストを組み合わせ優先で置き換えると検出が1件減った。
既存コマンドと[スキル](../../skills/xiryu/references/adequacy-review.md#when-requirements-overlap)を使い、既存例を保護して確認候補を追加する。自動採用や新しいCLIは導入しない。

## 再現

[事前計画](protocol.md)を 0c45118 で固定。Linux、Python 3.13.5、CaDiCaL、両ワークスペースを release ビルドしたルートで実行した。
通常の検査は履歴を必要としない。各コマンドは終了0。内部の違反・不一致も期待どおりか確認する。

```sh
python3 -B research/interactions/search.py
python3 -B research/interactions/replay.py
python3 -B research/interactions/delivery.py
python3 -B tests/run_tests.py -p test_interactions.py
python3 -B tests/run_tests.py -p test_verification_adequacy.py
python3 -B tests/run_tests.py -p test_skill_contract.py
```

履歴がある信頼済みチェックアウトでは `bash research/interactions/history.sh` で修正前 4e6dfc4 と修正後 368f839 を別の一時領域に展開する。
各ツリーで cargo build --release --locked --offline を実行してから比較する。終了0。
探索には現在のCLI、再生には各版のCLI、決済実装とSDKを使う。両版の実行を別展開で反復して全行が一致した。現行 258d379 の再生も修正後と一致した。
この研究は過去の公開コミットを読み込む。CIで過去のコードは実行しない。

## どこまで自動か

|入力の出典|指定した意味|有効範囲と観測|
|---|---|---|
|[決済モデル](../../examples/api/payment_v2_design.dsl)、[決済実装](../../examples/conformance/payment/payment.py)|送信、非同期処理開始、再試行、認証通知、不正検査の5操作に射影。再試行は確実に有効でも拒否する設定|再試行の拒否で [payment.owed](payment.xry) が立つ。実行全体で同じ操作が一度でも適用されると義務が消える|
|[逐次Plan](../../xiryu-forge/conformance.py) の _planned_case と drive|不正検査をドライバーから駆動できない環境操作に指定。実行可能段階で要求すると [env.stopped](environment.xry) が立つ|そのケースの呼出しを止める。ドライバーのリセット、操作名と応答順を別ログに記録|
|[SDK](../../sdk/bridge.py) の normalize|全体の失敗に対応するケースが必要|全体・個別の status、理由、終了値、SDKの正規化結果を照合。全ランナーの表示は未検査|

[search.toml](search.toml) は開始順と停止の制約を持つ。二つの述語の共存は禁止しない。個別義務のモデル化は分析者による。
[探索器](search.py) は compose --json --graph の初期状態と辺だけを幅優先でたどる。
同じ状態でも履歴を統合せず、末尾で**両方がまだ成立**する列を取る。両方を過去に通っただけでは除外する。
一つの最長例の部分列から、実行可能かつ二条件を残す最短例を選ぶ。探索入力はこの積と2述語だけ。
実装からの規則抽出、引数生成、未指定APIへの一般化は行っていない。

- compose は SAFE（0）、10状態12辺。深さ6まで、空列を含む27履歴中8履歴で共存。
  通知と再試行の重複を含む6操作から、送信 → 非同期処理開始 → 再試行拒否 → 環境操作の4操作に短縮。
  逆順では先に停止して再試行自体を呼ばない。拒否の反復があり履歴探索は打切り。深さ3の未到達は CUTOFF。
  全経路が閉じたときだけ UNREACHABLE とする。非決定的な積や同期した複数操作の変換は対象外。
- [判定モデル](alternatives.dsl)は、1件の拒否プローブで実行を終える場合の射影。
  拒否義務が残れば全体が失敗、停止しなければケースも同じ判定、義務がなければケース違反なし。
  未決の帰属だけを自由にし、記録操作 report を追加した。ケース違反なしの場合、停止していれば未完了と読む。
  適用による解消と複数ケースはこのモデル外で実際に再生する。
- check は VERIFIED（0）。structure --strict は FAIL（1）。報告後の停止12状態、report の非決定性と11競合。
  構造検査の例には到達不能な状態もある。meta --strict --verify-mutants-tv --check-properties は弱化21件中2件検出、19件生存（1）。生存数は不足数ではない。
- ambiguity はケース失敗を観測すると同じ4入力と報告で DIVERGENT（1）。全体だけでは NO_DIVERGENCE（0）。
  「停止を優先」「義務を優先」のどちらも元の単独条件で VERIFIED、正常経路と対象経路は capability SATISFIED（各0）。
  決定的な各案単独では NO_DIVERGENCE。両案は diff CHANGED（1）と distinguish DISTINGUISHED（0）で5操作目の報告が分岐する。
  #326 で採用済みの帰属条件を追加すると前者で VIOLATION（1）、後者は VERIFIED。diff 自体は性質の同値を証明しない。

## 再生結果と確認質問

[replay.py](replay.py) は生成した操作名から使い捨てのPlanを組み立てる。各版で8本。列は全体の判定・終了値、個別の理由または成功、SDKの順。
V は CONFORMANCE_VIOLATED / NEVER_APPLIED、E は INCOMPLETE / UNDRIVEN_ENV、W は INCOMPLETE / PATH_NOT_REACHED。SDKの受理は失敗を含む報告を読み取れた意味。

|条件|全体（両版）|修正前のケース → 修正後|SDK 修正前 → 修正後|
|---|---|---|---|
|生成した混在プローブ|V 1|E → V|missing case failure → 受理|
|環境操作と再試行を逆順|E 3|E → E|受理 → 受理|
|環境操作のみを発火|E 3|E → E|受理 → 受理|
|拒否だけ|V 1|V → V|受理 → 受理|
|再試行を受理して環境操作へ|E 3|E → E|受理 → 受理|
|次ケースで同じ再試行に成功|E 3|E, PASS → E, PASS|受理 → 受理|
|無関係な witness、混在、環境のみ|V 1|W, E, E → W, V, E|missing case failure → 受理|
|再試行に成功、停止なし|CONFORMS 0|PASS → PASS|受理 → 受理|

**AIが返す質問**　再試行を拒否したプローブが後で止まった場合、失敗をどのケースに記録するか。別ケースで適用済みならどうするか。
この例では単独条件だけで答えは決まらない。SDK の独立した整合条件と #326 の決定を根拠に該当プローブへ帰属する。
修正前の不整合は2列で再現した同一原因。未知の不具合には数えない。環境操作は呼ばれないのでSDKの step と操作名は直前の実行済み操作を指す。
停止の原因と呼出しログを混同しない。

## 別題材の測定

[delivery.py](delivery.py) は既存の Service と実ファイルを使い、実際の書込み、メモリ、再読込、応答、試行数を記録する。
既存群の正常・3故障×6履歴は元のドライバーの wrong と24/24で一致し、元のCLIの対照検査も通った。
全群共通の候補は初回3、再送11の14履歴。各群で6履歴10配送×4対象×2反復。
選択した全履歴を実行。予定した条件と実測の一致は各群23/24。
lost では保存後の再読込で記録が消え、処理済みという前提を失った。その再読込時点の消失を検出し、未到達の重複判定には加点しない。

|群|正常時に2条件以上が成立|検出した既知故障|既存比 追加 / 喪失|誤警報|判断保留の履歴|再生時間|
|---|---:|---|---|---:|---:|---:|
|既存|1/6|late, lost, duplicate|0 / 0|0/6|0|7.65 ms|
|単独|1/6|late, lost, duplicate|0 / 0|0/6|0|4.03 ms|
|組合せ|3/6|late, lost|0 / 1（duplicate）|0/6|2|3.00 ms|

時間は最初の測定の各群48履歴の直接再生と一時ファイル操作。ビルド、候補生成、CLIと人の判断を除く。順序固定の小標本で速度差は結論にしない。
独立に確認された新しい要求不足は全群0件。未判定は組合せ群の保存後中断と再配送で現れた同一の問い1件。
**期限ちょうどの処理済みキーには expired と duplicate のどちらを返すか。** 実装は expired を返す。
両方を許す対照ではどちらの応答も通し、同じ内容の再書込みを追加した対照は検出した（採点外）。
書込みの禁止と応答の優先順位を分ける。組合せ群は再送がすべて期限に達し、重複処理の分岐を通れない。
未確認の優先順位を決めず、期限前の再送を残す。実障害の未知検出率、実プロセス中断、並行実行、ストレージ耐久性は未測定。
