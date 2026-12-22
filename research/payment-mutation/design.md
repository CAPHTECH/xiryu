# アプリケーションの実装変異を評価する設計案

[実証結果](README.md) ｜ [実行手順](poc/README.md)　以下の新コマンド、設定、JSONは提案。現行CLIでは実行できない。

## 1　言語別の判断

2026-12-20 時点の調査。実験に用いた版と、外部ツールの公開リリースの確認を区別する。

| 対象 | 実現性と根拠 | 推奨する接続と残る検査 |
|---|---|---|
| Python / pytest | [mutmut](https://mutmut.readthedocs.io/en/latest/) 3.10.0はテストとの対応付けが障害。生成後の個別指定はPoCで成功 | 子のimportモジュール、生成物、実行環境を揃える。内部名に依存する回避策は版固定の研究用途に限る。まずファイルに変異を適用し任意のテストコマンドを動かす [Cosmic Ray](https://cosmic-ray.readthedocs.io/en/latest/concepts.html) と同一プロセス実行を比較。Cosmic Ray自体は未実行 |
| TypeScript / Vitest・Jest | [StrykerJS](https://stryker-mutator.io/docs/stryker-js/configuration/) 10.2.0のcommand実行は両方成功。共通の実装ファイルを変異。TSの型消去可能な構文を使用 | 初期はcommand、coverageAnalysis off、1ワーカー。[Vitest](https://stryker-mutator.io/docs/stryker-js/vitest-runner/)・[Jest](https://stryker-mutator.io/docs/stryker-js/jest-runner/)専用ランナーの親側のカバレッジを子の実装の到達根拠には使わない。通常のtsc・bundlerで実際の出力パスを検証。commandは失敗理由を区別しないためCLIの別記録必須 |
| Rust / cargo test | [cargo-mutants](https://mutants.rs/how-it-works.html) 27.1.0で自動生成・テストの両方が成功 | SDK例はcrate外のbridge・Planも読む。標準の[コピー範囲](https://mutants.rs/build-dirs.html)を点検し、モノレポ全体の使い捨てコピー内だけで [--in-place](https://mutants.rs/in-place.html) を直列使用。アプリを独立crateに置ければpackage・file・関数で限定。cargo nextestはテストごとにプロセスが変わるため共有条件を再確認 |
| Kotlin / JUnit 5 | [PIT 1.31.0](https://github.com/hcoles/pitest/releases/tag/1.31.0) と [JUnit 5プラグイン1.2.2](https://github.com/pitest/pitest-junit5-plugin/releases/tag/1.2.2) が候補。ソース変異3件は検出。PIT実行は未検証 | [PITはバイトコード変異と行カバレッジで選択](https://pitest.org/quickstart/basic_concepts/)。現例はテストソース内のPaymentを別のjavaで起動し、親の変異は自然には届かない。アプリをmainの独立クラスにし、PITのテストJVM内に実装を保持する方式と、変異済みクラス・ソースを子に明示する方式を比較。動的テスト検出、クラスローダー、coroutine生成コードを検査。[Arcmutate](https://docs.arcmutate.com/docs/kotlin.html) はKotlin特有の不要な変異の抑制候補。費用と利用条件を別途確認 |
| Swift / Swift Testing | [Muter 17](https://github.com/muter-mutation-testing/muter/releases/tag/17) が候補。SwiftPMのLinuxホストで手動変異を検出。自動連携は未実証 | [Muter](https://github.com/muter-mutation-testing/muter) の環境変数による切替がSwiftPMからFoundation.Process内の実行ファイルへ渡ることを確認する。.build/debugの固定参照、生成先、テスト検出とカバレッジが要点。[swift-mutation-testing v1.7.1](https://github.com/ericodx/swift-mutation-testing/releases/tag/v1.7.1) は [Swift Testing対応](https://github.com/ericodx/swift-mutation-testing) の比較候補。子のカバレッジとスイッチ伝播は個別に検査。macOS・Xcode・端末は未検証 |
| Go / testing | [元のgo-mutesting v1.2](https://github.com/zimmski/go-mutesting/releases/tag/v1.2) は2021年公開。[avito-tech版 v2.3.1](https://github.com/avito-tech/go-mutesting/releases/tag/v2.3.1) と [Gremlins v0.9.2](https://github.com/go-gremlins/gremlins/releases/tag/v0.9.2) を優先比較。手動変異3件は検出 | [avito-tech版の --exec](https://github.com/avito-tech/go-mutesting) で対象を一時ツリーに適用し、go test -count=1 とdriver再ビルドを実行する案を先に試す。親のgo test専用のoverlayやcoverprofileは子のgo runに自動適用できるとは限らない。[Gremlins](https://gremlins.dev/latest/usage/commands/unleash/) はワーカーとカバレッジ制御を評価。どちらも未実行 |

最初の試行で採用する連携判定は、既知の変異1件で原本成功、変異子プロセスでの適用確認と意図した失敗、復元成功が揃うこと。ビルド成功やテストランナー終了1だけでは採用しない。

## 2　現在の責務と変更範囲

現状の呼び出しはテストランナー → [SDK共通bridge](../../sdk/bridge.py) → ネイティブxiryu → [委譲されたConformance](../../xiryu-forge/conformance.py) → 利用者のstdioドライバー → アプリ。外側のテストとアプリが別プロセスになる。既存の [Test Plan](../../xiryu-forge/test_plan.py) はケース、目的、操作、必要に応じた事前状態と入力ハッシュを持つ。実行コマンドは含まない。通常テストはアプリを直接呼んでよい。

| 役割 | 再利用と追加案 |
|---|---|
| 言語別アダプター | 各ツールの生成、差分・ID取得、選択、適用、対象のビルド、復元を担う。SDKやモデルへの依存は持たせない。単一変異を選べないツールは群を再実行し、位置と置換内容で照合する |
| 実験制御 | モノレポ内の任意導入モジュールとして実装。3群の固定、作業コピー、環境、時間・並列枠、復元と再試行を管理。通常のSDK実行に外部ツールを要求しない |
| SDKと観測 | 既存のlist/run、テスト名とケース対応、stdioのreset/stepを維持。最初はXIRYU_BINで透過的な記録プロセスを指定。後にオプトインの証拠出力を検討。runnerのstdoutに生状態を流さない |
| 結果統合 | ツール固有レポート・実際の終了値・CLI JSON・証拠を突合。変異単位で判定、アプリ行とrequirement/ケースへリンク。ネイティブ表記と再分類を併記 |
| 改善支援 | 既存のcapability、境界探索、extract/minimizeを呼ぶ。候補Planを別ファイルに出し、採用前に原本・対象変異・全コホートで比較する |

[pytest](../../sdk/python/xiryu_testing/plugin.py)はsession stash、[TS](../../sdk/typescript/src/index.ts)はPromise、[Rust](../../sdk/rust/xiryu-testing/src/lib.rs)はOnceLockで結果を共有する。[Go](../../sdk/go/xiryu.go)は親テスト、[Swift](../../sdk/swift/Sources/XiryuTesting/Xiryu.swift)はTask、[Kotlin](../../sdk/kotlin/src/main/kotlin/Xiryu.kt)はPlan内で共有する。変異ごとに新しいテストプロセスを作ればこの契約を変えずに済む。テスト名フィルターは業務操作の範囲を限定しない。変異とPlanを同じプロセスで切り替える高速化は後回しにする。

初期版は新規の実験用ツールとアダプター、データ型、文書、fixtureのみ。安定化後にRustのコマンド層から任意アダプターを呼べるようにする。カーネル、DSFL文法、既存CLI終了値、xiryu-conformance/v1、xiryu-test-plan/v1、SDKのデフォルト、metaは維持。各パッケージを既存モノレポ内に置く。独自の6言語パーサーは作らない。

## 3　設計比較

同一の変異集合、完全なPlan、正しい子への適用、同じ時間上限で比べる。以下は相対見積もり。速度と検出力の方式別ベンチマークは未実施。

| 案 | 初期開発費 | 維持費 | 速度 | 検出力 | 保証の根拠 | 言語追加 |
|---|---|---|---|---|---|---|
| A 各ツールがSDKを実行 | 小 | 個別設定が分散 | 同一プロセスは速い。子の追跡がなければ全件 | 実行できた変異には有効。選択漏れあり | ツール固有。終了値だけでは弱い | 対応ツールがあれば容易 |
| B xiryuが各ツールを統括 | 中〜大 | ツール版ごとの変換が必要 | 起動と3群比較の費用。並列制御可能 | 同じ候補ならAと同じ。検査漏れを記録可能 | 共通集計できるが適用確認は別途必要 | アダプター追加 |
| C 独自エンジン | 最大 | 構文・型・ビルド追従が継続 | 初期は再ビルド主体。最適化は高コスト | 独自変異の余地。既存演算子を再現する負担大 | 制御範囲は広いが新しい変換器も検証対象 | 各言語で大 |
| D 既存生成器＋共通観測・再探索 | 中から段階導入 | 薄い接続と共通部分を保守 | 一次選別後に再探索。総実行数に上限 | 固定評価は同等。生存変異に追試を追加可能 | 対象証拠と独立したCLI判定、復元確認 | 共通手順＋言語固有の適用部 |

**推奨はD**。単一プロジェクトの開始点にはAを許容する。Bのうち必要な結果突合だけ先に共通化し、変異を生成できない言語にもソース差分の適用で対応可能にする。Cは既存演算子が実際の欠陥を取り逃す証拠が出た場合に範囲を絞って再検討する。

## 4　実行契約と評価

1. 変異一覧をテスト結果を見る前に固定する。識別子は対象revision・相対パス・元の範囲・演算子・置換内容のダイジェストで照合し、ツールの通し番号は補助情報にする。アプリの関数のみ許可し、SDK、ドライバー、モデル、テスト、生成コード、外部依存を除く。同じファイルに混在する例はシンボルや行範囲を固定し、実際の差分で検査する。
2. 原本で全群を実行し、予定ケース数、検査の実施、結果、reset、対象パスを確認。原本失敗時は比較を開始しない。初期は変異ごとに専用作業ツリー、ランナー、DBスキーマ・作業ディレクトリ・ポートを分ける。各ケースの順序はPlan通り、並列化は別変異間だけ。外部決済に接続しない。
3. 適用前後のソース・成果物の識別子と、実プロセスからの読み込み確認を突き合わせる。切替型ではバイナリが同じでもよいので、対象プロセスでの有効IDと切替箇所への到達を優先する。親に環境変数を入れただけの場合は適用未確認。カバレッジは実装を実行した子で取得し、操作の網羅と実装行の網羅は別に保存する。
4. 変異、依存lock、ビルド条件、観測定義、Plan、SDK、テスト、ツール版、seedを記録。結果キャッシュは初回無効。Pythonの既存pycを持ち込まず、TSの変換済み出力とwatchを制御し、Cargoのbuild.rsの入力とバイナリ、SwiftPMの実行ファイル、GradleのUP-TO-DATEとテストキャッシュ、Goの -count=1 と子のビルドを確認。共有するのは検証済みの不変依存だけ。
5. 変異ごとにU、D、併用を同じ条件で実行し、テストプロセス間は初期化。片方の失敗で後続群が未実行にならないようにする。併用結果が和集合と違えば順序依存、fail-fast、テスト選択、共有サービスを調査。タイムアウト層をビルド、テスト、CLI、driver応答に分ける。処理を中止した場合は子孫終了と作業領域の破棄を確認する。
6. 検出時は同じ変異で再現し、原本に戻して再検査。不一致は不安定として保留。記録は許可した状態変数だけを既定にし、生ログは明示選択で保存。PoCの詳細ログは公開fixture限定。

| 分類 | 条件と集計 |
|---|---|
| Killed | 原本成功、変異適用確認、対象のアサーション失敗または業務上の仕様違反。再現し復元後成功。1変異1票 |
| Survived | 対象変異を適用し、選択したテストがすべて完了・成功。到達情報がなければ coverage=unknown と併記 |
| No Coverage | 対象プロセスでの十分な計測により変異位置への未到達を確認。未検出の分母に入れる。計測不能と区別 |
| Timeout / Invalid | 時間超過、構文・コンパイルエラー、ロード不能は理由別の保留。検出成功にしない |
| Error / Incomplete | CLI終了2、環境不備、テスト未収集、証拠欠落、終了3、実行不能、変異未適用は原因を分けて保留。終了5は観測不成立。NOT_RUNは個別ケースについて未実行 |
| Crash / Flaky | panicや予期しない例外は別集計。アプリ起因のクラッシュを指標に含める場合も厳格な仕様違反率を残す。不安定な結果は再試験 |
| Equivalent | 指定した入力・状態・観測範囲で同値と証明または根拠付き審査したものだけ別記して除外。有限探索の不発は同値の証拠にならない |

Kを各群の検出集合、Nを全群で比較可能な非同値の固定集合とする。No CoverageはNに含める。厳格スコアは |K|/|N|、追加検出率は |K_D ∖ K_U|/|N|、残存回収率は |K_D ∖ K_U|/(|N|−|K_U|)。併用で再現した件数と逆方向の |K_U ∖ K_D| も出す。分母0は未定義。全候補数、除外数、理由、全候補を分母にした下限、追加1件当たり時間・保守費も併記する。今回の測定は単回の観測値で、全変異の再現ゲートを通したリリース用スコアではない。

## 5　利用者向けインターフェース案

既存のpytest利用者は次のように通常テストとSDK登録を同じテスト群に置ける。アプリのdriverはreset、step、snapshotを既存SDKに渡す。テストやdriverのコードは変異対象にしない。

```python
# tests/test_unit.py
from myapp.payment import payment

def test_first_retry():
    reset, step, snapshot = payment()
    reset()
    for action in ("submit_payment", "dispatch_async_checks", "retry_gateway_timeout"):
        assert step(action)[0] == "applied"
    assert snapshot()["auth_retries"] == 1

# tests/test_payment_plan.py
import sys
from pathlib import Path
from xiryu_testing.plugin import plan_test

root = Path(__file__).resolve().parents[1]
test_payment = plan_test(root / "sdk/bridge.py", root / "tests/payment.json",
                         [sys.executable, "-B", root / "tests/payment_driver.py"])
```

想定配置はSDKを同じcheckoutから参照する例。外部アプリではbridgeを絶対パスで指定。現行の他言語の登録例は [Vitest](../../sdk/typescript/payment.vitest.test.mjs)、[Jest](../../sdk/typescript/payment.jest.test.cjs)、[Rust](../../sdk/rust/tests/payment.rs)、[Swift](../../sdk/swift/Tests/PaymentTests/PaymentTests.swift)、[JUnit 5](../../sdk/kotlin/src/test/kotlin/PaymentTest.kt)、[Go](../../sdk/go/payment_test.go)。新しい関数を必須にしない。

**以下は未実装**。既存のsuite設定に新キーを混ぜず、別ファイルで対象と比較方法を宣言する。

```toml
schema = "xiryu-implementation-mutation/v1"
engine = "patch"
manifest = "mutants.jsonl"
include = ["myapp/payment.py"]
exclude = ["tests/**", "sdk/**"]
suite = "tests/payment.json"
jobs = 1
timeout_seconds = 90
[commands]
unit = ["python3", "-m", "pytest", "tests/test_unit.py"]
dsfl = ["python3", "-m", "pytest", "tests/test_payment_plan.py"]
combined = ["python3", "-m", "pytest", "tests/test_unit.py", "tests/test_payment_plan.py"]
```

```sh
xiryu mutation run --config mutation.toml --out results
xiryu mutation replay --run results --id M1 --arm dsfl
xiryu mutation suggest --run results --id M8 --budget 100 --out candidates
xiryu mutation compare --base results --candidate candidates --out comparison
```

提案する終了値は0が実験完了かつ指定ゲート通過、1が指定ゲート未達、2が設定・実行エラー、3が比較不成立。内側CLIの終了値とは独立。結果例はM1の抜粋で、実データはCSVと証拠ZIPにある。

```json
{
  "schema": "xiryu-implementation-mutation-result/v1",
  "id": "M1",
  "target": {"path": "examples/conformance/payment/payment.py", "change": "< to <="},
  "evidence": {"artifactMatched": true, "runtimeTagMatched": true, "siteCoverage": "unknown"},
  "unit": {"outcome": "Survived", "runnerExit": 0},
  "dsfl": {
    "outcome": "Killed", "runnerExit": 1, "cliExit": 1,
    "verdict": "CONFORMANCE_VIOLATED", "case": "reject_third_retry",
    "requirement": null, "step": 5, "action": "retry_gateway_timeout",
    "reason": "GUARD_FALSE"
  },
  "combined": {"outcome": "Killed", "runnerExit": 1},
  "restored": true,
  "addedByDsfl": true
}
```

ケースIDと要求IDは区別する。既存手書きPlanには要求IDがない。推測で補わずnullとし、生成時は requirement、requirements_sha256、spec・model・obs・planの識別子、操作列、直前状態、観測差、元レポート参照を保持する。全体判定のNEVER_APPLIED等は case=null として別記する。全件網羅が不足しただけの終了3や後続NOT_RUNには検出を帰属しない。

## 6　生存変異からの改善

- [meta](../../xiryu-forge-rs/src/decl_meta.rs) はDSFLの制約監査。[distinguish](../../xiryu-forge-rs/src/cli/distinguish_cmd.rs) は2つの有限決定的なモデルを観測の下で探索し、候補を実装に再生できる。実装のpatchを --mutant に入れることはできない。対応する振る舞いがモデル化できた場合だけ、候補操作列の生成に利用する。2つの実行ファイルに対する完全探索の保証はない。
- [capability](../../xiryu-forge-rs/src/cli/capability.rs) で要求の実行可能性を確認し、[既存生成器](../../scripts/dsfl_plan.py) のwitness、must_enable、boundaryを優先する。実装を直接扱うときは、対象入力を選び、モデル上の短い到達列に拒否境界も付け、原本・変異双方で試す。予算は壁時計、リセット数、試行数の三つで制限する。外部状態を復元できない対象は除外する。
- 原本と変異に差があっても、両方が仕様に適合するなら判定を自動変更しない。候補列で元が適合し変異だけが違反すればテスト不足。内部状態に差があるが投影後に消えるなら観測不足の候補。差が投影後にも残り両方許容されるなら要求不足または意図した非決定性。モデルで経路が実行不能なら前提・環境・要求を見直す。予算内で差がない場合は未解決。
- 違反はextract後、元の理由、最終操作、観測値、直前状態サンプルを維持したminimizeで再実行する。単一episode向けで最短保証はない。M7のように前ケースが必要なら順序を含むPlan全体を保持する。候補は元Planに追加し、原本成功、対象変異の再現、既存検出の維持、未使用変異と既知バグでの再評価を経て採用する。要求・観測の変更は人が判断する。

## 7　段階的な実装案

| 段階 | 成果と終了条件 |
|---|---|
| M0 比較設計 | 実アプリの既存テストを凍結。対象関数、除外、変異群、時間枠、既知バグ、評価前に伏せるデータを決める。今回の例を調整用に限定 |
| M1 証拠と再現 | patch方式で3言語を再現し、変異未適用、ビルド失敗、CLIエラー、カバレッジ不明を負例で判定。元SDKの契約と通常テスト不変 |
| M2 生成器連携 | cargo-mutantsとStrykerJSを先行。PythonはCosmic Rayとmutmutを比較。差分同一性、収集、適用、復元を各版で検査 |
| M3 評価 | 3群、強化通常テスト、同じ時間枠の追加テストを比較。順序を交替し複数回測定。言語・プロジェクト・演算子別の差、再現率、費用、失敗保留を出す |
| M4 改善ループ | 予算付き候補探索、反例抽出、縮小、追記後の再採点。保持データで改善が残るか、既存検出の後退がないか確認 |
| M5 言語拡張と運用 | Go、Swift、Kotlinの外部ツール別に変異位置の到達を検査。合格した組合せだけ任意QAへ。導入初期は情報提供に限定し、費用と不安定性の実績を見てゲートを選ぶ |

次の意思決定には、通常の回帰テストが既にある複数アプリで、開発者が書いたテストと既存DSFLを変更前に固定して比較する。変異の類似性や同じ根因に由来する相関があるので、単純な全件平均に加えてプロジェクト別の差と重複除外後の差を示す。追加検出が安価な通常テスト数件で再現できる場合はその費用も比較する。
