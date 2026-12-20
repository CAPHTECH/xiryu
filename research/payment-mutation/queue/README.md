# TypeScriptとRustで同じFIFO要求をテストする

[Pythonでの追試](../oss/holdout/README.md)を受けて、別の実装で、同じ操作列を通常テストとDSFLの両方に与えた。上流のQueueテストにDSFLを追加したときの増分はTypeScriptで3/15件、Rustで4/15件。直接書いたテストとDSFLの検出集合は両言語とも一致した。今回確認できたのは、言語間で操作列と判定基準を共有でき、同じ境界条件を追加テストに持ち込めること。

## 実測

|対象|U 上流|R 直接|S 戻り値を隠す|D DSFL|U∪S|U∪D|U∪R|UからDを加えた増分|
|---|---:|---:|---:|---:|---:|---:|---:|---:|
|TypeScript|12/15|14/15|12/15|14/15|15/15|15/15|15/15|80.0% → 100%（+20.0ポイント）|
|Rust|10/15|14/15|12/15|14/15|13/15|14/15|14/15|66.7% → 93.3%（+26.7ポイント）|

上流成功例に対してDが追加検出したのは3/3件、4/5件。両言語は同じ15種類の仮説を共有する。独立した30種類とみなさない。対象は小さな公開ライブラリの一部で、既知の実障害数、業務アプリ全体への増分、言語の優劣は推定できない。

|U成功、D違反の変異|TypeScript|Rust|最初の違反|
|---|---|---|---|
|1要素を空と判定|検出|検出|order 1手目 push_a|
|1要素で先頭を取得できない|検出|上流も検出|order 1手目 push_a|
|1要素の全消去を省略|検出|上流も検出|reuse 2手目 clear|
|最後の1要素を取り出したときに値を失う|上流も検出|検出|order 4手目 pop|
|1要素で取り出しを省略|上流も検出|検出|order 4手目 pop|
|全消去で先頭だけ削除|上流も検出|検出|purge 3手目 clear|

両言語でDはSより2件多く検出した。いずれも取り出した値を失う変異。Uの検出との重複を除くと、返り値観測による追加はTypeScript 0件、Rust 1件。Sは pop の値だけを隠す。空判定、サイズ、両端の値、TypeScriptの挿入成功も検査している。

## 作成負担と実行時間

同じ4ケース18操作、振る舞いの記述は各24物理行以内と[事前に設定](protocol.md)。Rは各言語の配列またはVecDequeで期待値を計算し、直接公開APIを呼ぶ。Dは[共通仕様](queue.dsl)・[要求](cases.txt)・[観測](D.toml)から生成する。どちらも初期状態と各操作後を確認。キューに投入する値はaとb、同時に保持する上限はテスト上2件。TypeScriptの末尾は公開forEachで取得した。直接テストとDSFLはこの入力範囲で同じ意味の観測を狙った。未知の値や型違反など任意の変異への同値性は未検証。

|作成範囲|直接テスト|DSFLとSDK|
|---|---:|---:|
|2言語分の振る舞い|[TS](direct.test.ts) 23行＋[Rust](direct.rs) 24行|共通22行（9＋4＋9）|
|ドライバーとSDK登録|不要|[TS](driver.cjs) 24＋[登録](sdk.test.ts) 6、[Rust](driver.rs) 33＋[登録](sdk.rs) 8|
|上記の合計|47行|93行|

生成器・生成済み設定・Plan、変異実験用コードは合計外。物理行は書式の影響を受ける。条件を揃えたのはケース数、操作数、観測と振る舞いの行数上限。人の作業時間やレビュー時間は測っていない。接続コード込みでは初期作成量は同じにならなかった。既存の接続を流用できる場合と初導入を分けて評価する必要がある。

|変異ごとの実行中央値（秒）|U|R|S|D|
|---|---:|---:|---:|---:|
|TypeScript|0.365|0.314|0.465|0.465|
|Rust|0.032|0.032|0.214|0.214|

事前ビルドを除き、テスト起動・計測・ドライバー通信・失敗時停止を含む。2言語を並列実行し、各変異ではU→R→S→Dの順。15変異各1回の中央値。実行時間の差から作成工数は推定できない。

## 生存変異への追加実験

3件目を無視する cap_two は両言語でRとDを通過。TypeScriptのUは3件以上を投入するので検出し、RustのUでは生存した。操作数を増やしても同時2件という制約を維持する限り、この不具合は発現しない。

[追加実験](depth.py)では[件数だけを見る仕様](depth/model.dsl)で push_a を3回続ける要求を作った。両言語で原本はCONFORMS、変異版は3手目のEFFECT_MISMATCH、復元後はCONFORMS。変更後の仕様が扱うのは件数だけで、元の順序・返り値検査を代替しない。結果を見てから対象を選んだため主集計に含めない。次の探索で優先すべきなのは操作の長さと同時保持数などの入力上限を分けて記録すること。

## 対象・判定・証跡

- GitHub APIから [basarat/typescript-collections のQueue](https://github.com/basarat/typescript-collections/blob/309bb1b6955b403b212309531607b8d17df152e5/src/lib/Queue.ts) と[既存6テスト](https://github.com/basarat/typescript-collections/blob/309bb1b6955b403b212309531607b8d17df152e5/src/test/queueTest.ts)、[TheAlgorithms/Rust のQueueと同梱1テスト](https://github.com/TheAlgorithms/Rust/blob/976f1cdcdab3fab85301c38b28c28e6c5c503e9a/src/data_structures/queue.rs)を取得。TSの既存テスト本体はそのままVitestのglobalsで実行。Rustの1テストには複数のassertionがある。各プロジェクト全体のCIは対象外。
- [変異定義](edits.py)は人手で選んだ単一置換。既存ツールの変異分布や未評価の自然な欠陥に対する効果は未確認。空なら末尾も空となるpeekの既知等価対照は事前に除外。両言語の対照、原本、復元後は全群で成功。全15変異がビルドできた。SDK、テスト、DSFLは変異対象外。
- [実行器](run.py)は言語ごとの一時コピーで毎回原本から変更し、変異単位で原本へ戻す。メソッド入口に計測を追加して、計測前の変更ソースのハッシュと実行PIDを記録した。実行ファイル自体のハッシュや個別分岐の到達証明ではない。TSは出力を作り直しVitestのキャッシュを無効化。Rustはincrementalを停止、依存ビルドは再利用。各群の別プロセスでマーカーを検査。併用は集合和で、混在時の干渉は未検証。
- [集計](report.py)は直接テストのassertion失敗、またはSDKの失敗とCLIの違反が一致した場合に検出とした。Vitestの表示で未実行も失敗扱いになるため、CLI JSONの最初の違反とNOT_RUNを区別。ビルド失敗・原因不明の終了・タイムアウトは集計を中断する設計。
- [初回](initial.sha256)はRustの置換元を self の代わりに this と誤記し、pop_backの適用前に停止。edits.pyのtake行だけ修正し[再固定](freeze.sha256)して両言語を再実行した。初回の完了分92実行は時間以外の集計列が再実行と一致。主集計は[再実行144件](runs.csv)のみ。うち120件が変異、24件が対照・原本・復元。別途3件目の追試6実行。[集計JSON](summary.json)、[ログとCLI結果](evidence.zip)に記録。ログのホームパスは置換済み。

## 再現

このディレクトリから保存ログのみで監査できる。再集計時にCSVとJSONを更新する。

```sh
W=$(mktemp -d)
unzip -q evidence.zip -d "$W"
sha256sum -c freeze.sha256
python3 -B report.py "$W"
```

新規実行にはxiryu 870436eのビルド済みCLI、sdk/typescriptの依存とdist、Rust SDKの依存キャッシュ、ghを使う。検証時はLinux、Python 3.13.5、Node 26.13.0、TypeScript 5.9.3、Vitest 4.1.12、rustc 1.99.1。上流コードはローカルで実行する。再実行だけなら初回との比較件数は0になる。

```sh
W=$(mktemp -d)
gh api repos/basarat/typescript-collections/tarball/309bb1b6955b403b212309531607b8d17df152e5 | tar xzf - -C "$W"
gh api 'repos/TheAlgorithms/Rust/contents/src/data_structures/queue.rs?ref=976f1cdcdab3fab85301c38b28c28e6c5c503e9a' -H 'Accept: application/vnd.github.raw+json' > "$W/queue.rs"
python3 -B generate.py
sha256sum -c freeze.sha256
python3 -B run.py "$W" "$W/final"
python3 -B ../../../scripts/dsfl_plan.py generate --domain protocol --req depth/req.txt depth/model.dsl depth/obs.toml > depth/plan.json
python3 -B depth.py "$W" "$W/depth"
python3 -B report.py "$W"
```
