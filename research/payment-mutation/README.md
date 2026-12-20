# 利用者の実装に対するDSFLテストの追加検出力

2026-12-20　Linux x86_64　[CAPHTECH/xiryu 870436e](https://github.com/CAPHTECH/xiryu/tree/870436e84bfc0ae7689327fe506d7c74e6b5afe4)

**結論**　実装コードを変異させ、既存SDK経由で検出できる。導入の判断材料は、同じ変異群で既存テストが逃したうち何件を、どのコストで追加検出したか。paymentの共通8変異で、通常テストの強さを変えると既存Planの上積みは **4件、1件、0件** と変わった。自動生成変異でも追加検出を確認した。最初は既存ツールとSDKを利用し、判定の突合と生存変異の再探索にxiryuを使う構成Dを推す。

[設計・段階計画](design.md) ｜ [再現手順とコード](poc/README.md) ｜ [固定変異の全240実行](runs.csv) ｜ [外部ツール33変異](external.csv) ｜ [ログと変異差分](evidence.zip)

この調査で変更したのは使い捨てコピーの利用者実装。既存のDSL、SDKの判定、カーネルは固定した。TypeScript版の準備と観測用コード、独立テストの追加は対照群でも同じ。今回の通常テストは実験用に書いたもので、利用者の実プロジェクトのテスト水準を推定していない。

## 1　同じ実装変異で比較した結果

既存の [決済モデル](../../examples/api/payment_v2_design.dsl) と [観測](../../examples/api/payment_diff_obs.toml)、[固定Plan](../../examples/conformance/payment/plan.json) を使用。Python、TypeScript、Rustに同じ意味の変異を1件ずつ入れた。Rust例にある受付、非同期確認開始、リトライに範囲を揃えた。3言語で検出集合が一致したため表は各言語あたり。独立な24種類とは数えない。

| 通常テストの内容 | 単独 | DSFL単独 D | 併用を実行 | 新規検出 | 通常で逃したうち回収 |
|---|---:|---:|---:|---:|---:|
| U　受付、処理開始前のリトライ拒否、開始、初回リトライ成功、回数1 | 3/8 (37.5%) | 6/8 | 7/8 (87.5%) | 4件、+50.0ポイント | 4/5 |
| Uplus　Uに2回目成功、3回目拒否、回数2を追加 | 6/8 (75%) | 6/8 | 7/8 (87.5%) | 1件、+12.5ポイント | 1/2 |
| Ureset　さらに再初期化後の回数0を確認 | 7/8 (87.5%) | 6/8 | 7/8 (87.5%) | 0件、+0ポイント | 0/1 |

Dは2ケース計9操作。Dplusは早過ぎるリトライと重複受付の拒否を試す2ケースを後から手で追加した別のPlan。8/8になったが、変異を見てからの改善例であり評価用の未知データではない。UとDの併用は和集合の推定に頼らず、各言語のテストランナーで実際に一緒に実行し、どの比較でも和集合との一致を確認した。

| ID | 利用者実装への変更 | U | D | U+D | Dの最初の検出、またはDplusによる追加検出 |
|---|---|:---:|:---:|:---:|---|
| M1 | リトライ境界 < を <= に | – | K | K | reject_third_retry、5手目 GUARD_FALSE |
| M2 | 上限を1回分厳しくする | – | K | K | second_retry、4手目 ENABLED_REJECTED |
| M3 | リトライの上限条件を削除 | – | K | K | reject_third_retry、5手目 GUARD_FALSE |
| M4 | リトライ数の加算漏れ | K | K | K | second_retry、3手目 EFFECT_MISMATCH |
| M5 | 非同期確認開始後の状態更新漏れ | K | K | K | second_retry、2手目 EFFECT_MISMATCH |
| M6 | 非同期確認開始前にもリトライを許す | K | – | K | Dplusの early_retry、2手目 GUARD_FALSE |
| M7 | resetでリトライ数を持ち越す | – | K | K | reject_third_retry の初期化 INIT_VIOLATED |
| M8 | 受付直後の再受付を許す | – | – | – | Dplusの duplicate_submit、2手目 GUARD_FALSE |

Kは該当するアサーションまたは仕様違反、–は未検出。全8件に元と違う挙動の具体例があった。行単位カバレッジは採っていないため、–を未到達や同値とは決めない。M1とM3は今回の操作列では同じ挙動。1種類に束ねると U 3/7、D 5/7、併用6/7、+42.9ポイント。M7の上積みは同一サービスに対する連続resetをDが試した結果。通常テストに同じ確認を入れると消える。入力数・実行時間を一定にした比較ではないので、DSFL固有の効果とテスト量の効果は分離できない。

### 実行と復元

- Python 3.12.13 / pytest 9.2.0 は [payment.py](../../examples/conformance/payment/payment.py) を別プロセスでロード。TypeScript 5.9.3 / Node 26.13.0 / Vitest 4.1.12 は [元のJavaScript](../../examples/conformance/payment/service.mjs) を型付き .mts にして毎回コンパイルし、SDKのドライバーが同じパスの .mjs をロード。Rust 1.99.1 は [PaymentのService実装](../../sdk/rust/src/bin/payment.rs) を変異させ、cargo testのCARGO_BIN_EXE_paymentで起動。Rustのテストは同じファイルに #[test] で追加し、対象範囲を実装に限定した。
- 各言語で原本→M1〜M8→復元の10状態×8通り。各変異は原本から作り累積させない。原本・復元は48実行すべて終了0。変異中のユニット失敗はアサーション、DSFL検出は実CLIのCONFORMANCE_VIOLATED/1を要件とした。pytestとVitestの失敗は1、cargo testは101。結果の1行を1変異と数えない。
- 各変異ソースのSHA-256をstep内の記録処理に埋め込み、実行時の値・PID・操作列を別ファイルに出した。併用では別の2プロセスを確認。実行したファイルとビルド成果物のハッシュを記録し、復元後は原本と一致。これは対象モジュール実行の根拠。変異箇所の命令到達や全分岐を証明しない。原本復元の検査は一連の実行の最後。各変異の直後に原本を走らせてはいない。
- 追加実証としてGo 1.27.3、Swift 6.2.1、Kotlin 2.2.21 / JUnit 5.13.4 / JDK 21 / Gradle 8.14.3でも、元のSDKで原本→M1→M3→M4→復元を実行。各言語とも終了値は0、1、1、1、0。M1とM3はGUARD_FALSE、M4はEFFECT_MISMATCH。前後のソースハッシュは一致。こちらは実行時タグを用いず、変異差分と実CLIの挙動で確認した。通常テスト比較はこの3言語では未実施。

| 固定8変異の合計秒数 | U | D | U+D | 共通事前ビルド |
|---|---:|---:|---:|---:|
| Python | 2.10 | 4.61 | 4.63 | 0 |
| TypeScript | 2.42 | 4.92 | 5.61 | 3.53 |
| Rust | 0.75 | 2.80 | 2.28 | 0.69 |

ビルドは変異ごとに1回、表の各群の時間に加算していない。ランナー内の再コンパイルは含む。言語間は並行、各言語の群は固定順、同一変異内でキャッシュを共有。Rustの併用がDより短いことも順序の影響を受ける。ツールの速度順位や一般的なコスト比は出せない。

## 2　既存ツールが生成した実装変異

固定8件とは別実験。3言語で生成規則も対象範囲も違う。比較内で同じ変異だけを突き合わせ、通常、DSFL、併用のいずれかで環境・例外・観測不成立になったものを共通分母から外した。分母を小さくするとスコアが上がり得るので、全候補数と除外理由も併記する。

| ツールと対象 | 候補 | 比較可能 | U | D | 実測併用 | DSFLの追加検出 |
|---|---:|---:|---:|---:|---:|---:|
| mutmut 3.10.0 生成物を個別起動、retry条件の11件 | 11 | 9 | 8/9 | 9/9 | 9/9 | 1件、+11.1ポイント |
| StrykerJS 10.2.0 command + Vitest 5.1.2、retry行 | 10 | 9 | 4/9 | 8/9 | 8/9 | 4件、+44.4ポイント |
| cargo-mutants 27.1.0、resetとstep | 12 | 11 | 8/11 | 11/11 | 11/11 | 3件、+27.3ポイント |

- **Python**　通常の mutmut run は統計取得時のpytestが2件成功した後、変異と対応するテストが0件で停止。子プロセスで実装を呼ぶため、親の関数とテストの対応に反映されなかった。生成済みのツリーで MUTANT_UNDER_TEST を子のimport名に合わせ、70〜80を個別実行。80の <= はUで生存、Dで5手目の拒否違反。78と79は辞書キーの変更によるKeyErrorとCLI終了2、仕様違反には数えない。Uplusで9/9となりD追加は0。通常のmutmutコマンドだけでの連携成功とは扱わない。
- **TypeScript**　Nodeで型を消去できる .ts を子が直接読んだ。command runnerで __STRYKER_ACTIVE_MUTANT__ が子へ到達し、実装に挿入された切替コードが機能。VitestとJest 30.5.2のDSFL単独は同じ結果。標準表示は9/10だが、ID 9の retries-- は -1 が観測定義0..3の外に出る INVALID_TRACE / MAP_NOT_TOTAL。Uではアサーションが失敗したが、比較から全群一律で外した。残るID 3のみ生存。Uplusで8/9となり追加0。専用Vitest/JestプラグインのperTestモードは未検証。
- **Rust**　元のモノレポ構造をコピーしてその中だけで --in-place を使用。標準集計はU 9/12、D・併用 12/12。+= を -= に変えた1件はデバッグ時の符号なし減算パニック、DではCLI終了2。例外を仕様違反から分離した。Uが逃した3件はreset消去・ガードのtrue化・<=。ビルド失敗はなかった。
- 上記の分母は調査用の共通集合。全生成候補を分母にする保守的な追加検出は順に1/11、4/10、3/12。未判定を成功に数えない。手動例の結果と合算しない。外部ツールの全候補を原本で挟んで個別再実行したわけではない。診断の帰属を厳密にする正式版では、再現・復元確認を必須化する。

## 3　生存変異を起点とした改善の実証

StrykerのID 3は retry の操作名比較だけを true に変えた。未承認の決済に complete_authorization を要求したとき、誤ってリトライとして受理する。元Planにはこの操作がない。対象操作の選択は人が行った。

1. [dsfl_plan.py](../../scripts/dsfl_plan.py) の generate と --boundaries complete_authorization で32ケースを生成。原本成功、変異は episode 11、boundary/complete_authorization/2 の3手目で GUARD_FALSE。既存Planと置き換えると上限違反のID 6と7が新たに生存した。
2. extract で該当ケースだけ取り出し、計装済み変異の実ドライバーで minimize。4回起動し、3操作のまま。順序は submit_payment → dispatch_async_checks → complete_authorization。無変異・ID 3・解除の終了は0、1、0。一度の削除試行でこれ以上縮まらなかったことを示す。
3. 元の2ケースにこの1件を追加。Stryker表示は9/10から10/10、観測不成立のID 9を保留した比較は8/9から9/9。全変異追試で元の検出を維持した。探索用のPlanに置換しない根拠となった。探索に用いた母集団での改善であり、未知の欠陥に対する精度ではない。

## 4　証拠の読み方

evidence.zip 内の full/<言語>/runs.json と各実行の runner.log、trace、cli.json、差分、base.txt を参照。Go、Kotlin、Swiftは full 以下の原本と各変異のJSON・ログ、logs/extra-* にソースハッシュ。外部ツールは forced、strU、Vitest、strUD、Jest、rsU、rsD、rsUD、改善試行は BFS、Merged、extract.json、min.json、replay-*.json。空のCLI出力は起動・ドライバー異常の証拠として保持した。ローカルのホーム名を置換している。external.csv のKは検出、Sは未検出、Iは観測不成立、Eは例外・実行エラー。RustのIDは差分名のソート順で割り当てた実験内番号。

```sh
# このディレクトリで実行
W=$(mktemp -d)
unzip -q evidence.zip -d "$W"
python3 -B poc/summarize.py "$W/full" "$W/runs.csv"
python3 -B poc/external.py "$W" "$W/external.csv"
cmp runs.csv "$W/runs.csv"
cmp external.csv "$W/external.csv"
```

小規模かつ既知の決済例に限る。反復性能、確率的な不安定性、実製品コード、macOS・Windows・端末、PIT・Muter・go-mutestingの実動作、変異位置の網羅率と等価性の自動証明は未確認。正式実装、Issue、PR、CI変更は行っていない。
