# xiryu-domain-dsl 実装・改修・検証レポート (Round 8: 2 実装だけの判定の明示・サイズ包絡・深さ照合 / Round 7: semantics() の関門照合・サイズ網羅 / Round 6: 仕様ごとの 1 ステップ翻訳検証 / Round 5: 信頼できないコードの終了経路・反例照合 / Round 4: 仕様ごとの二重検証 / Round 3: D1/D2・体系的十分性・出力変換故障)

- Worktree: `/home/rizumita/workspace/xiryu-domain-dsl` (branch `feature/domain-dsl`, base `81806a6`, Round 2 commit `4eb8809` の改修)
- Main worktree (`/home/rizumita/workspace/xiryu`): 無変更 (`git status -s` 空)
- Trusted Kernel / Core Compiler (`xiryu-kernel/`, `xiryu-proof/`, `xiryu-forge/bmc_compiler.py`): 無変更 (`git diff 81806a6 -- xiryu-kernel/ xiryu-proof/ xiryu-forge/bmc_compiler.py` 空)

---

## 00000. Round 8: レビュー（bf54dbd）への対応

レビューは、同じ誤りを translator と `semantics()` の両方に入れた場合（`evaluate()` は正しいまま）にだけ誤った判定が出ることを示した。利用者の決定: BFS が予算超過のときの TV だけの判定は残すが、弱い判定だとはっきり示す。ドキュメントは実際の保証に合わせる。

| 項目 | 対応 | テスト |
| :--- | :--- | :--- |
| 1 TV だけの判定の明示 | ドメインの結果には必ず `[xiryu] Assurance: <水準> (...)` 行を `Result:` の直後に出す。水準は `translator+semantics+evaluate`（通常）、`translator+evaluate`（TV なし）、`translator+semantics`（BFS 予算超過。2 実装だけの一致）、`none`（判定ではない INCONCLUSIVE）。2 実装だけの判定は Result 行も `VERIFIED (2-implementation agreement; explicit reference skipped)`（VIOLATION も同様）。終了コードは変えない。`--require-reference` を足した（予算超過なら `INCONCLUSIVE`、終了 3）。docs/domain-dsl.en.md §3.2、skills（SKILL.md、domain-dsl.md、interpreting-results.md）、README.md / README.ja.md に書いた | `AssuranceLabelTest`（3 件）、`TVLargeSpecTest` |
| 2 ドキュメントの正直さ | 予算超過の仕様で判定が誤るのは translator と `semantics()` が同じ誤りをしたとき（別々に書かれた 2 つの AI プログラムの相関した誤り）で、関門の標本による `evaluate()` との比較ではそれを排除できないと書いた。docs §4 3b の「位置依存の誤りはコーパスで確かめられる」と spec.md の「すべての位置が判定に効く」を、実際に示していること（初期値・フレーム・値や遷移の存在・horizon の位置ごとの変異）に直した。Round 7 の「残ること」を書き直した | — |
| 3 `domain.json` の網羅の下限とサイズ包絡 | TV が required なら、各目標は `min(ENGINE_COVERAGE_MIN[key], コーパスが実際に達した最大値)` 以上でなければ関門が失敗する（エンジン最小値 bool 8、int 2、int_max 4、enum 8、horizon 8、遷移 8）。関門の報告に `coverage.exercised`（実際に達した最大サイズ）と `coverage.envelope`（宣言した目標）を記録し、`domain check` も表示する。BFS が予算超過で TV が通っても、仕様のサイズ指標のどれかが包絡（宣言した目標）を超えれば判定を出さず `INCONCLUSIVE`（終了 3、理由つき）。位置変異に `drop-int-value`（int の値 k+1 を消す）と `truncate-horizon`（horizon を k に切る）を足した（approval_flow で 69 → 91 個、すべて 3 本以上で区別）。horizon の目標が 0 なら遷移関係の変異は検査しない。mini テスト用ドメインの `domain.json` に `int_vars: 1` を足した（下限を満たすため） | `GateRoundCTest`（`{}` と horizon 2 で失敗、報告の記録）、`test_domain_dsl` の大きな仕様（包絡外で INCONCLUSIVE、`--emit-xry` を書かない） |
| 4 関門の `_judge_one` が違反の深さを見ない | `_run_pipeline_full` がパイプラインの最短違反ステップ（`_trace_depth`）も返し、`_judge_depth` が `evaluate()` の `violation_depth` と比べる。同梱例、生成コーパス、故障注入の判定、`--case` の再現で使う | `GateRoundCTest.test_gate_compares_violation_depth`（`evaluate()` の深さだけ 1 ずらした reference で `verdict_mismatch`、`at step` 付き） |
| 5 `os._exit` の危険 | 関門での同梱例の `semantics()` 検査をプールのワーカーで実行する。ワーカーが結果なしで死んだら（ワーカー集合の変化）直ちに関門を失敗にし、プールの作業全体に 900 秒の壁時計上限（`GATE_POOL_TIMEOUT_S`）を設けた（終了 2）。README.md の「exit 0/1 は照合済みの判定からだけ」に、メインプロセスで動くコードの意図的な悪意（`translate()` 内の `os._exit(0)` など）は対象外と書き足した | `GateRoundCTest`（generate の `os._exit` と無限待ち、例の `semantics()` の `os._exit` を別プロセスで） |
| 6 ドキュメントとコードの不一致 | 「15 transitions」は spec.md の宣言上限ではない（spec.md は遷移数もカウンタ数も制限しない）。関門の選んだ大きさとして書き直し、包絡を超える仕様は 2 実装だけの判定を受けないと書いた。「8 roles」は coverage のキーではない（ロールは Side B のデータに遷移の有無としてしか現れない）。コードに合わせ、キーは足していない | — |

**レビューの証人の再実行**（レビューの `var/<slip>/` の注入部分を現在のコードの translator.py と reference.py の末尾に足したコピーで、各 1 回。`--reference-timeout 1`）:

| 誤り | 全関門 | 証人（遷移 16） | 遷移 15 版（`s12` を除いた） | 正しい `evaluate()` |
| :--- | :--- | :--- | :--- | :--- |
| deny-guarded | 通過 | `INCONCLUSIVE`（終了 3、`transitions 16 > 15`） | `VIOLATION (2-implementation ...)`、終了 1 | VERIFIED（2.2 秒） |
| forbid-mixed-flip | 通過 | `INCONCLUSIVE`（終了 3） | `VERIFIED (2-implementation ...)`、終了 0 | VIOLATION（1.6 秒） |
| guard-3rd | 通過 | `INCONCLUSIVE`（終了 3） | `VIOLATION (2-implementation ...)`、終了 1 | VERIFIED（2.3 秒） |
| max10-le | 通過 | `INCONCLUSIVE`（終了 3） | `VERIFIED (2-implementation ...)`、終了 0 | VIOLATION（2.1 秒） |
| rb-flag-late | 通過 | `INCONCLUSIVE`（終了 3） | `VERIFIED (2-implementation ...)`、終了 0 | VIOLATION（1.6 秒） |

つまり、関門はこれらの共有された誤りを今も見逃し、証人が INCONCLUSIVE になるのは遷移が包絡を 1 つ超えるからにすぎない。包絡内の遷移 15 版では 5 件とも**誤った判定**が出る（ただし `translator+semantics` の印付き）。既定の予算（60 秒）では 5 件とも BFS が答えて `DOMAIN MISMATCH`（終了 2）になった。

**較正（作業ツリーのコピーで無効化して該当テストを実行。作業ツリー自体は変えていない）**: ラベルを出さない → `AssuranceLabelTest` 2 件失敗。`--require-reference` を無視 → 1 件失敗。包絡の検査を外す → 包絡外のテスト 2 件失敗。下限の検査を外す → 下限テスト 2 サブテスト失敗。関門で深さを比べない → 深さテストが失敗（`verdict_mismatch` ではなく `semantics_mismatch`）。死んだワーカーの検出を外す → `dies` サブテスト失敗（60 秒の上限で止まる）。同梱例の `semantics()` をメインプロセスで実行 → `os._exit` のテスト失敗（関門のプロセスが終了 0 で消える）。壁時計上限を外す（テストの待ちを 1 回 20 秒にした版）→ `hangs` サブテスト失敗（関門が通ってしまう）。

**関門の時間（32 コアのマシン、各 1 回）**: 同梱例 1 本の `check --domain` 全体 2.5〜2.7 秒（Round 7 は 2.7〜2.8 秒）。`domain check approval_flow`（150 + 100 本、全故障、位置変異 91 個）20 秒（Round 7 は 18〜20 秒）。

**検証（最終のコード変更後、CaDiCaL を PATH に置いて実行。skip 0 件）**: `cargo build` 0、`cargo test` 0（26 + 4 + 35）、`unittest discover -s tests` 0（220 件、213 秒）、`tests/differential` 0（16 件）、`run_diff.py --count 10000 --seed 2026` 0、`calibrate.py` 0、`domain check approval_flow` 0（260 本で `semantics()` 一致・TV PASS、位置変異 91/91、意味変異 59/59、故障 18/18）、同梱例 20 本の `check --domain` はすべて期待どおり。テストの出力に Python 3.13 の `DeprecationWarning: This process ... is multi-threaded, use of fork()` が 1 回出る（ワーカーが死ぬテストで、`mp.Pool` が死んだワーカーを補充するときと推測 [R]。未確認 [U]）。

**残ること**: 予算超過の仕様での判定は translator と `semantics()` の一致だけに乗る（印付き）。上のとおり、関門の標本が踏まない共有の誤りは実際に誤った判定を出す。拒みたい場合は `--require-reference` を使うか、`[xiryu] Assurance: translator+semantics` を判定として扱わない。メインプロセスで動くドメインのコード（`translate()`、同梱例の `evaluate()`、モジュールの読み込み）の `os._exit` などの意図的な悪意は対象外のまま。

---

## 0000. Round 7: TV レビュー（7f7ca92）への対応

レビューでは、TV そのものの穴は見つからなかった（新しい lowering・構文解析の故障 14 件はすべて検出）。指摘は、TV が頼る `semantics()` が `evaluate()` と照合されていないことなど 5 点。

| 指摘 | 対応 | テスト |
| :--- | :--- | :--- |
| 1 MAJOR: `semantics()` が `evaluate()` と照合されない。BFS が予算超過だと判定は `semantics()` だけに乗る（wt2: `semantics()` と translator がともに 13 番目のフラグを初期化しない → `big13.aflow` で誤った VIOLATION） | (a) `semantics()` と新しい `domain.json` を必須にした（なければ関門が構造エラー。`domain new` の束にも `domain.json` を加えた）。(b) 関門は同梱例と生成プログラムのすべてで、`semantics()` のデータを汎用の明示状態インタプリタ（`domain_tv.explore`。`reference.py` とも CNF エンコーダともコードを共有しない）で読み、判定と最短違反ステップが `evaluate()` と一致することを要求する。translator の `.xry` もすべてのプログラムで TV に合格する必要がある。食い違いは `seed:index` 付きで `semantics_mismatch` / `translation_validation` として失敗する。(c) サイズ網羅: `domain.json` の `coverage`（approval_flow: フラグ 16、カウンタ 3、カウンタ上限 10、状態 16、horizon 12、遷移 15）に達するプログラムがそれぞれ 3 本以上あること、上限までの位置ごとの汎用変異（k 番目の bool / int を初期状態で自由にする、各遷移の後で自由にする、k 番目の enum 値を消す、k 番目の遷移を無効にする。計 69 個）が 3 本以上のプログラムで判定か最短深さを変えることを要求する。generator には上限サイズで到達状態の少ないプログラムを 5 種類（mod 16, 17, 19, 20, 22）加えた。(e) ドキュメントに残る範囲を書いた | `TVGateSemanticsTest`（wt2 の再現で関門が失敗し `check --domain` も通らない、`semantics()` だけの故障が `seed=… index=…: SEMANTICS_MISMATCH`、サイズ用プログラムを抜いた generator で網羅が失敗、位置変異、例でのインタプリタ一致、`semantics()`・`domain.json` の必須化） |
| 2 MINOR: 補助宣言を足せば TV を「not applicable」で逃れられる | `domain.json` の `translation_validation: "required"`（approval_flow は required）。required の場合、仕様ごとの not applicable は `DOMAIN MISMATCH`（終了 2）、TV ERROR は判定なし（終了 2）。関門でも not applicable は失敗。spec.md の「ほかに何も現れてはならない」を実際の検査内容に合わせて書き直した | `TVRequiredTest` |
| 3 MINOR: `semantics()` 出力の親プロセス側検証の上限 | JSON を 256 MiB から 64 MiB に下げた。式ノード 200 万・深さ 100 の上限は従来どおり。上限付近（38 MiB、200 万ノード）で JSON 復号 0.25 秒 + 検証 0.93 秒（1 回計測）。その後の TV のソルバ・カーネル呼び出しには独自の時間上限がない（パイプラインの BMC と同じ）ことを明記。`--reference-timeout` は `evaluate()` 用で、`semantics()` には max(それ, 60 秒) を与えることを CLI ヘルプとドキュメントに書いた | — |
| 4 ドキュメントとコードの不一致 | `--emit-xry` は TV に基づく判定のときも書く（ドキュメントをコードに合わせた）、終了 0 の意味、spec.md Guarantee Scope 冒頭、`_cross_check` の docstring、spec.md の top-level `trans`（エンジンは受け付けて各 action に連言する）を修正 | — |
| 5 [U]: ラベルの制御文字 | `semantics()` のラベル、reference の witness・detail・エラーメッセージの非印字文字（改行、ESC、bidi 制御など）を `\u{..}` にエスケープしてから表示する | `TVLabelSanitizingTest` |

ほかに: horizon 0 では遷移の責務を生成しない（どのステップも取られないため。対応関係の検査は残す）。関門の故障注入フェーズは、早期打ち切りのない `domain check` では故障ごとのコーパスを 25 本ずつに分けて並列化した。関門の順序は、判定の比較をすべて済ませてから `semantics()`・TV の検査をする（判定の食い違いは従来どおり `verdict_mismatch` として報告される）。

**較正（無効化して再実行し、元に戻して `cmp` で一致を確認）**
- `semantics()` と `evaluate()` の比較だけを無効化: `semantics()` だけの故障のテストが失敗（wt2 は translator 側の判定の食い違いでなお検出）。
- 修正前の状態（`semantics()`・TV の関門検査なし、サイズ用プログラムなし、網羅要求なし）: wt2 のテストと `semantics()` だけの故障のテストがともに失敗（関門が通る）。
- 関門での TV を無効化: 補助宣言を足した translator のテストが失敗。
- 仕様ごとの required 処理を無効化: required の 2 テストが失敗。

**実際の CLI**: レビューの wt2（reference と translator を差し替えたドメイン）で `check --domain … big13.aflow --reference-timeout 2` は終了 2、`failed live acceptance gate: generated spec seed=2026 index=16: MISMATCH oracle=VERIFIED, pipeline=VIOLATION`（1 回）。

**関門の時間（32 コアのマシン、各 1 回）**: ライブ関門 0.94 秒 → 2.5 秒（同梱例 1 本の `check --domain` 全体: 1.1 秒 → 2.8 秒）。`domain check approval_flow`（150 + 100 本、全故障）: 11.4 秒 → 18〜20 秒。増分の大半は、故障注入フェーズで上限サイズのプログラムに対して回すパイプラインの BMC。

**検証（最終編集後、CaDiCaL を PATH に置いて実行。skip 0 件）**: `cargo build` 0、`cargo test` 0（26 + 4 + 35）、`unittest discover -s tests` 0（211 件）、`tests/differential` 0（16 件）、`run_diff.py --count 10000 --seed 2026` 0、`calibrate.py` 0、`domain check approval_flow` 0（260 本で `semantics()` 一致・TV PASS、網羅 69/69、意味変異 59/59、故障 18/18）、同梱例 20 本の `check --domain` はすべて期待どおり（各 2.7〜2.8 秒）。

**残ること（Round 8 のレビューを受けて書き直した）**: BFS が予算超過の仕様では、判定は translator と `semantics()` の 2 実装の一致だけに乗る。誤った判定になるのは、この 2 つが**同じ誤り**をしたとき、つまり別々に書かれた 2 つの AI プログラム（同じ `spec.md` を読み、同じモデルから来うる）の相関した誤りのときで、TV はそれを見ない（両者が一致するので PASS）。関門の `semantics()` と `evaluate()` の照合は**標本**（同梱例と生成コーパス）の上でしか行わないので、標本が踏まない形の共有の誤りは排除できない。位置変異が示すのは「初期値・フレーム・値や遷移の存在」の位置ごとの誤りを標本が見分けることだけで、ガード・効果・性質の中の位置（3 つ目のガード原子、フラグとカウンタを混ぜたガードの極性、カウンタ上限での比較など）は標本がたまたま踏む範囲でしか確かめていない。上の「位置依存の誤りはコーパスで確かめられる」「すべての位置が判定に効く」という書き方は言い過ぎだった（Round 8 で docs と spec.md を直した）。実際、Round 8 のレビュー（bf54dbd）は同じ誤りを translator と `semantics()` に入れた 12 種のうち 5 種が全関門を通り、予算超過の手作りの仕様で誤った判定を出すことを示した（受け取った報告。再実行の結果は Round 8 の節）。`semantics()` と `evaluate()` は構文解析器を共有するので、構文解析の誤りは両者で共有され、この照合では見えない（translator との TV では見える）。

---

## 000. Round 6: 仕様ごとの 1 ステップ翻訳検証（TV）

`check --domain` / `domain verify` が検査する仕様ごとに、従来の関門と明示状態 BFS の照合に加えて、translator が出した `.xry` と、`reference.py` が同じ `.aflow` テキストを自前の構文解析器で読んで組み立てた記号的な意味とが 1 ステップ単位で同値であることを、SAT と DRAT 証明（検査は変更していない `xiryu-kernel`）で示すようにした。設計と証明の筋道は [docs/domain-dsl.en.md](docs/domain-dsl.en.md) §3.1 にある。

### 000.1 何を作ったか

| 部品 | 場所 | 内容 |
| :--- | :--- | :--- |
| Side B（独立した意味） | `domains/approval_flow/reference.py` の `semantics(text)` | `evaluate` と同じ字句解析・再帰下降構文解析（`_parse_program` に切り出した。translator のコードは使わない）から、状態変数と有限の値域、Init、Assume、遷移ごとの関係 T_t(s,s')（ガード・効果・フレームを明示。deny された遷移は `false`）、Bad、horizon を素の JSON データで返す |
| 汎用エンジン | `xiryu-forge/domain_tv.py`（新規） | Side B データの検証、Side B 専用の Tseitin エンコーダ（`bmc_compiler` の `_CNFEmitter` は呼ばない）、対応関係の検査、証明責務の組み立て、SAT 反例の両側での再評価、反例トレースの Side B への再生 |
| 組み込み | `xiryu-forge/domain_engine.py` | `semantics()` を予算付き子プロセスで実行して JSON で受け取る（`run_translation_validation`）。Side A は translator の `.xry` を `bmc_compiler.parse_spec` で読み、同じ `_CNFEmitter` で符号化する。各責務の UNSAT は既存の `runner._solve_and_certify` でカーネル検証する |
| 方針 | `_verify_one_spec` / `_tv_only_result` | TV FAIL なら `DOMAIN MISMATCH`（終了 2、反例 `(s, s')` をドメインの用語で表示）。TV PASS のときも BFS を予算内で走らせ、答えが出たら一致を要求する。BFS が予算超過なら TV に基づいて判定を出す（Detail: `1-step translation validated (DRAT-certified); explicit reference skipped (over budget)`。VIOLATION なら `.xry` トレースを Side B に 1 歩ずつ再生して表示）。TV が使えない・失敗した場合は、BFS が予算内で一致したときだけ判定を出し、予算超過なら判定なし（終了 2） |
| 対応関係 | `check_correspondence` | `mode bmc`、`steps == horizon`、状態変数の名前・種類・値集合の完全一致（`.xry` 側だけの変数は `TV not applicable: auxiliary state`）、DSL の遷移と `.xry` の action の名前による全単射（deny 分も含む）。トップレベルの `trans` は遷移ごとの責務に含める。写像は `spec.md` の「Translation correspondence」節で固定した命名規約（`wf_state`/`st_<s>`、`flg_<f>`、`cnt_<c>`、`act_<t>`）による |
| 責務 | `validate_translation` | 前提として enum/int は s と s' で値がちょうど 1 つ。Init_A↔Init_B、Rule_A↔Assume_B、遷移ごとに Trans_A∧Act_A,σ(t)↔T_B,t、⋁forbid_A↔Bad_B。責務ごとに別の CNF にし、最初の SAT で止める |
| プロンプト | `prompts/domain_forge_system.md` / `domain_reference_system.md` | translator 側の呼び出しには `spec.md` に「Translation correspondence」表を書かせる。`semantics()` は reference 側の呼び出しで書かせる |

### 000.2 故障検出（いずれも単一の仕様で検出。生成コーパスは使わず、関門は既存のテスト用フックで迂回）

lowering（`.xry` 生成）側の故障:

| 故障 | 出典 | TV の結果（最初に破れた責務） | パイプラインの判定（正→故障） |
| :--- | :--- | :--- | :--- |
| deny がロールを無視 | faults.py F10 | FAIL: `Trans(pay by clerk)` | VIOLATION→VERIFIED |
| 複数 clear の末尾落ち | F17 (D1) | FAIL: `Trans(clr by r)` | VIOLATION→VERIFIED |
| require_before flag が初期状態を飛ばす | F18 (D2) | FAIL: `Bad` | VIOLATION→VERIFIED |
| `c >= 0` を false に | N3 | FAIL: `Trans(go by r)` | VIOLATION→VERIFIED |
| reset 落ち | F15 | FAIL: `Trans(rst by r)` | VIOLATION→VERIFIED |
| horizon 上限（steps≠horizon） | N5 / X1 | FAIL（構造）: `steps 7` vs horizon 8 | VIOLATION→VERIFIED |
| assume 落ち | Y1 型 | FAIL: `Assume` | VERIFIED→VIOLATION |
| forbid_flag ガードが初期状態を飛ばす | N7 | FAIL: `Bad` | VIOLATION→VERIFIED |
| max>=5 のカウンタが 1 から始まりうる | N6 | FAIL: `Init` | VERIFIED→VIOLATION |
| `c >= 0` を false に（判定に効かない仕様） | N3 | FAIL: `Trans(up by r)` | VERIFIED→VERIFIED（BFS は一致する。TV だけが検出） |

translator 自身の構文解析器に入れた故障（agy 実験 1 の Side B は `translator.parse_flow_spec` を使っていたため、構造上これらは検出できなかった）:

| 故障 | TV（reference の構文解析による Side B） | Side B を translator の構文解析から作った場合 | パイプラインの判定 |
| :--- | :--- | :--- | :--- |
| P1 節のリストの末尾落ち（`_split_transition_clauses`） | FAIL: `Trans(seta by r)` | PASS（見逃す） | VIOLATION→VERIFIED |
| P2 `!` を先頭のガード原子でしか効かせない | FAIL: `Trans(go by r)` | PASS（見逃す） | VERIFIED→VERIFIED（TV だけが検出） |
| P3 遷移のロールが役割リストで 1 つずれる | FAIL: `Trans(pay by clerk)` | PASS（見逃す） | VIOLATION→VERIFIED |
| P4 遷移見出しの src/dst 取り違え | FAIL: `Trans(u by r1)` | PASS（見逃す） | VIOLATION→VERIFIED |

TV は 1 仕様あたり 0.04〜0.08 秒（各 1 回計測）。テストは `tests/test_domain_tv.py` の `TVLoweringFaultTest` と `TVParserFaultTest`。

### 000.3 大きな仕様（各 1 回計測、Python 3.13）

| 仕様 | パイプライン BMC | TV | 明示 BFS | `check --domain` 全体 |
| :--- | ---: | ---: | :--- | :--- |
| フラグ 16、カウンタ 2 × `0..10`、horizon 12、遷移 152（`_large_spec()`） | 17.5 秒 | 152 責務、最大 CNF 215 変数 / 670 節、1.1 秒 | 予算超過 | `--reference-timeout 3` で 22 秒、`VERIFIED`（終了 0） |
| 同、カウンタ 4 × `0..10`、遷移 168 | 30.3 秒 | 168 責務、1.9 秒 | 未計測 | 未計測 |
| 同（違反版）、深さ 12 の違反 | 120 秒超（正確には未計測） | 152 責務 PASS | 予算超過 | `VIOLATION`（終了 1）、反例を Side B に再生して表示 |

TV の時間は状態数ではなく遷移数とガードの大きさで決まる。全体の時間の大半はパイプライン自身の BMC が占める。

### 000.4 テストの変更と較正

- 新規 `tests/test_domain_tv.py`（18 件）: 全同梱例で TV PASS、lowering 故障 10 件と構文解析の故障 4 件を単一仕様で検出、TV だけが検出できる例、反例のドメイン表示と CLI 終了 2、方針（TV PASS + BFS 予算超過なら判定、TV なし + 予算超過なら終了 2、`semantics()` の `SystemExit` / `KeyboardInterrupt` / 非 JSON / 不正データ / `os._exit(0)` は TV ERROR として BFS に頼る）、対応関係（補助状態なら not applicable、mode・steps・変数欠落・値域・種類・action の全単射の不備なら FAIL、名前を入れ替えた全単射も FAIL）、Side B エンコーダと `bmc_compiler` のエミッタの差分（ランダム式 60 本、等価と非等価）、大きな仕様の CLI。
- 既存 `tests/test_domain_dsl.py` の 3 件を新方針に合わせて変えた（要求 4 による意図的な変更）。予算超過で `INCONCLUSIVE`（終了 3）を期待していたテストは、`semantics()` を消した reference では「判定なし（終了 2）」を、同梱 reference では TV に基づく `VERIFIED` を期待する。`--emit-xry` は TV に基づく判定のときも書く。
- 較正: `run_translation_validation` を一時的に「常に not applicable」にすると、`tests/test_domain_tv.py` 18 件中 16 件が失敗した（通った 2 件は `domain_tv` を直接呼ぶエンコーダ差分テストと、translator の構文解析を共有した Side B が故障を見逃すことを示すテスト）。Side B エンコーダの `or` の節を 1 本落とすと、差分テストと例の TV PASS テストが失敗し、SAT 反例の再評価で `TV ERROR`（判定には使わない）になった。どちらも元に戻し、`cmp` で一致を確かめた。

### 000.5 保証・信頼・残るリスク

- 新たに保証されること: その入力について、`.xry` の 1 ステップの意味（初期状態、前提、遷移ごと、違反状態、ホライズン）が、`reference.py` が独立に構文解析して組み立てた意味と同値であることの、カーネル検証済みの証明。判定が有界であることは従来どおり。
- 信頼しているもの: `xiryu-kernel`（変更なし）、`bmc_compiler` の構文解析・Tseitin エミッタ・多ステップ展開（従来どおり、`tests/differential/` で較正）、`domain_tv.py` の Side B エンコーダ・対応関係の検査・前提・トレース再生、`runner._solve_and_certify`。
- 残るリスク: (1) translator と `reference.py` が `spec.md` を同じように読み違えた場合は TV も通る（`TVHonestyTest` では、BFS が予算超過のときに誤った `VERIFIED` が出ることまで示した）。`semantics()` と `evaluate()` は構文解析器を共有するので互いに独立ではない。(2) 補助状態変数が必要なドメインは TV の対象外で、BFS に頼る。(3) BFS が予算超過のとき、多ステップ展開を別経路で確かめるものはない。(4) ドメインの Python はサンドボックスなしでローカル実行され、TV のコードも translator が走ったのと同じプロセスで動く（悪意は対象外）。

---

## 00. Round 5: レビュー指摘（962f645）への対応

**守る不変条件**: ドメインモード（`check --domain` / `domain verify`）で CLI が 0 または 1 で終わるのは、照合済みの判定を表示したときだけ。それ以外の経路は、translator / reference / generator / faults のコード（モジュールのトップレベルも含む）、関門、エンジンのどこで起きた例外や `BaseException` であっても、1 行のメッセージを出して判定なしの終了コード（2、予算超過なら 3）で終える。トレースバックで終わったり、信頼できないコードの終了コードをそのまま返したりしない。`docs/domain-dsl.en.md` §3 の "Root invariant" に明記し、テストした。

| 指摘 | 対応 | テスト |
| :--- | :--- | :--- |
| 1 BLOCKER: `SystemExit` / `KeyboardInterrupt` がそのまま終了コードになる | 信頼できないコードの呼び出し箇所をすべて `BaseException` で受ける。対象は `_load_module`（モジュールコード）、`_run_oracle`、`_run_pipeline_with_translator`、プールのワーカー 3 種と初期化（ワーカーは死なずにエラー結果を返す）、`check_domain_case`、照合段階の `translate()`、子プロセス内の `evaluate()`。さらに関門全体（`_run_domain_gate_with_snapshot` が失敗扱いにする）と CLI のドメイン分岐（`_domain_guard`）にも外側の受け皿を置いた | `DomainUntrustedExitTest`: 照合段階での translator / reference の `SystemExit(0)`・`SystemExit(1)`・`KeyboardInterrupt`（単一 / 複数仕様 / `domain verify`）、実関門での translator・reference・generator（プールのワーカー）・faults（モジュールコード）、関門を通過した後に印の付いた仕様でだけ発生する `SystemExit(0)`、`domain check` が 0 にならないこと |
| 2 MAJOR: `XiryuError` 以外の例外がトレースバックで exit 1 になる | `run_reference_budgeted` は起動・受信の失敗（OSError / UnpicklingError など）を `XiryuError` に変換する。`_verify_specs_with_snapshot` は `XiryuError` / `XrySpecError` 以外を必ず `XiryuError` に変換する。CLI は種類を問わず exit 2 | fork の `EAGAIN`、`recv` の `UnpicklingError`、任意の例外（`ZeroDivisionError`）、単一 / 複数仕様 |
| 3 MAJOR: VIOLATION のトレースが照合されていない | `reference.py` の BFS が最短の違反ステップと自分の経路（`witness`）を返すようにした。bmc / induction では、パイプラインの最短違反ステップ（トレース長）と reference の `violation_depth` が一致しなければ DOMAIN MISMATCH。表示する反例は reference の経路（ドメインの用語）で、`.xry` トレースは `Translator-level .xry trace (NOT independently confirmed):` として出す。`DomainVerifyResult.trace` は常に None にした（`print_check_result` で誤ったラベルが付かないように） | `DomainTraceCrossCheckTest`（X4 相当の故障で深さ 1 対 2 → MISMATCH、正しい翻訳器では u, v の経路を表示、depth を返さない reference では「not compared」と明示）。例に `repro_X4_deny_detour_trace.aflow`（VIOLATION）と `repro_X4_deny_third_role.aflow`（VERIFIED）を追加して 20 例 |
| 4 MINOR: メモリ超過が ERROR になることがある | 子プロセスに 16 MiB の予備を確保し、`MemoryError` のときに解放してから報告する。結果なしで落ちた場合は、メモリ制限が有効で終了コードが 0 以外なら INCONCLUSIVE（メモリ枯渇とみなす）、それ以外は ERROR。どちらも判定ではない | `os._exit(3)` → INCONCLUSIVE、`os._exit(0)` → ERROR |
| 5 MINOR: `--emit-xry` が照合前に書かれる | 一致した後でだけ書く（MISMATCH / 予算超過 / クラッシュ / REJECTED では書かない）。ドキュメントに「翻訳器の言い分だけを運ぶ」と明記 | MISMATCH と予算超過では作られず、一致したときは作られる |
| 6 MINOR: 複数仕様の終了コード | 通常の `check` と同じ数値の最大値のまま。3 / 4 が 2 を隠しうることと、0 / 1 の意味（全仕様が照合済みの判定）をドキュメントに明記 | — |
| 7 MINOR [R]: translator が reference のモジュールを書き換えうる | reference は子プロセスの中で、スナップショットのバイト列から新しいモジュールとして作る（関門のモジュールオブジェクトは使わない）。意図的な悪意（`os._exit`、エンジンのメモリ上での改変）は対象外として残存リスクに書いた | `ref_mod` を嘘をつくオブジェクトに差し替えても、`ref_src` に従った判定になる |
| 8 ドキュメントとコードの不一致 | 故障の検出は生成コーパスと同梱例の合計で数える（`gen + ex > 0`）ことをドキュメントと spec.md に反映。reference の禁止 import の一覧（`faults`、`domain_engine`、`domain_forge`、`domains.*`、`__import__`、`importlib.*` の呼び出し、文字列 `translator.py`）を補った | — |

ほかに: `run_domain_gate` / `check_domain_case` の既定 `domains_dir` を呼び出し時に解決するようにした（テストのサブプロセスから実関門で検査するため）。プロンプト `domain_reference_system.md` で `violation_depth`（最短）と `witness` を必須にした。既存テストのうち 3 件の期待値を契約の変更に合わせて改めた: 例の件数を 20 に、VIOLATION の表示を「`Counterexample Trace:` がないこと、reference の反例と未確認ラベルがあること」に、reference のクラッシュ注入を `ref_src` 経由に（照合は `ref_src` から読み込むため）。

### 00.1 較正（962f645 のエンジンに新テストを当てる）
`git archive 962f645` に新しいテスト、例、`reference.py` だけを重ねて `DomainUntrustedExitTest` と `DomainTraceCrossCheckTest` を実行し、9 件中 9 件が FAIL または ERROR になった。主な内容: translator の `SystemExit(0)` → exit 0、reference の `SystemExit(0)` → exit 1、実関門での translator の `SystemExit(0)` → exit 0、fork の `EAGAIN` → `BlockingIOError` のトレースバック、X4 の深さ違い → `VIOLATION` を表示、MISMATCH でも `--emit-xry` が書かれる。修正後は全件合格した。

### 00.2 レビュー用ツールでの再確認（rx-tools の wrapper / refwrap を末尾に足したツリー、各 1 回）
| ケース | 結果 |
| :--- | :--- |
| `RX_FAULT=X4`、`trace.aflow` | 前（962f645）: exit 1。拒否された 1 ステップのトレースに "cross-checked" が付いていた → 後: exit 2 `DOMAIN MISMATCH: translator pipeline=VIOLATION at step 1, reference=VIOLATION at step 2` |
| `RX_FAULT=X4`、`X4.aflow` | exit 2 `DOMAIN MISMATCH: translator pipeline=VIOLATION, reference=VERIFIED` |
| `iso.py`（X4） | trace: correct=VIOLATION、ref=VIOLATION、faulty=VIOLATION（判定は同じで深さが違う）。X4: correct=VERIFIED、ref=VERIFIED、faulty=VIOLATION |
| Z1 / Z2 / Z3（印の付いた仕様で translator が `SystemExit(0)` / `sys.exit(1)` / `KeyboardInterrupt`） | 前（962f645、Z1）: exit 0（結果行なし） → 後: 単一 exit 2、VIOLATION の仕様と組み合わせた複数でも exit 2 |
| Z4（translator が常に `SystemExit(0)`） | 関門で拒否、exit 2 |
| R8（reference が常に `SystemExit(0)`） | 関門で拒否、exit 2 |
| R9（照合段階で reference が例外） | exit 2 `independent reference failed` |
| `forkfail.py` | exit 2 `cannot run the independent reference cross-check: BlockingIOError` |

X4 の 2 行は、`repro_X4_*` を例に加える前のツリーで測った。加えた後の最終ツリーでは、`trace.aflow` も `X4.aflow` も関門の段階で拒否される（exit 2、`example repro_X4_deny_third_role.aflow: oracle=VERIFIED, pipeline=VIOLATION`）。深さによる照合そのものは、関門を迂回する `test_violation_depth_mismatch_is_refused` で検査している。最終ツリーでの再実行結果: Z1（複数仕様）exit 2、R8 exit 2、forkfail exit 2。

### 00.3 検証（最終編集後、CaDiCaL を PATH に置いて実行。skip 0 件）
| コマンド | 終了コード | 結果 |
| :--- | :---: | :--- |
| `cd xiryu-kernel && cargo build && cargo test` | 0 / 0 | 4 + 0 + 35 + 26 件合格、0 ignored |
| `python3 -m unittest discover -s tests` | 0 | 181 件 OK（82.4 秒）、skipped 0 |
| `python3 -m unittest discover -s tests/differential` | 0 | 16 件 OK |
| `python3 tests/differential/run_diff.py --count 10000 --seed 2026` | 0 | `match=8520` と既知の `OK-*` 分類 |
| `python3 tests/differential/calibrate.py` | 0 | — |
| `python3 xiryu.py domain check approval_flow` | 0 | 20/20 例、250 生成で不一致 0、59/59 十分性（`min_hits=10`）、18/18 故障 |
| 全 20 例 × 3 回 `check --domain` | 期待どおり | 60 回すべて期待どおりの判定と終了コード、照合一致の注記あり。VIOLATION ではすべて reference の反例と「shallowest violating step agrees」が出た。1 回 1.05〜1.22 秒 |


## 0. Round 4: 仕様ごとの二重検証（実入力に対する N-version）

ベース `45e2ddc`。関門は標本検査なので、標本に当たらない翻訳器バグ（N3 / N6 / N7 など）は関門を通り、誤った判定（N3・N7 は偽の VERIFIED、N6 は偽の VIOLATION）を出していた。そこで `check --domain` / `domain verify` では、検査対象の仕様ごとに次の 2 つを求め、一致したときだけ結果を出すようにした。

- 判定 A: `translator.py` → `.xry` → `bmc_compiler` → CaDiCaL → `xiryu-kernel`（従来どおり）
- 判定 B: 同じテキストに対する `reference.py` の `evaluate()`（子プロセスで実行し、予算を課す）

### 0.1 変更点
- `xiryu-forge/domain_engine.py`
  - 関門は `translator.py` / `reference.py` / `generator.py` / `faults.py` を一度だけ読み、そのバイト列で独立性検査を行い、読み取り専用スナップショットだけを実行する（プールのワーカーも同じ）。関門は `DomainSnapshot`（ソースと、関門が使ったモジュールオブジェクト）を返し、照合ではそのオブジェクトをそのまま使う（参照実装は fork した子が継承）。関門と照合の間にファイルを読み直さない。
  - `_cross_check` は関門と同じ一致規則 `_judge_one` を使う。一致したら Detail に `; cross-checked by independent reference: <STATUS> (N states explored)` を付ける。不一致なら `DomainMismatchError`（`[xiryu] ERROR: DOMAIN MISMATCH: translator pipeline=A, reference=B ...`、終了コード 2、結果行なし）。両者 SPEC ERROR なら SPEC ERROR（2）。参照実装が VERIFIED で `allow_inconclusive` を返したときだけ、パイプラインの INCONCLUSIVE を一致とみなす。REJECTED（4）は基盤の失敗なので照合しない。参照実装の異常終了や不正な戻り値は ERROR（2）で、翻訳器の判定は出さない。
  - 予算はエンジン側で強制する（`reference.py` の協力は不要）。壁時計 `--reference-timeout`（既定 60 秒、子プロセスを kill）と、アドレス空間 `--reference-memory`（既定 2048 MiB、`RLIMIT_AS`）。超過したら INCONCLUSIVE（3）とし、Detail に `independent reference could not confirm within its budget` と書く。翻訳器だけの判定は出さない。
  - `_verify_specs_with_snapshot` は関門通過後の段階。テストだけが直接呼ぶ（テスト専用の関門迂回で、docstring に明記）。CLI からは `verify_domain_specs`（必ずライブ関門を実行）経由でしか到達しない。
- `xiryu.py`: `check` と `domain verify` に `--reference-timeout` / `--reference-memory` を追加した（`--domain` なしでは exit 2）。
- `xiryu-forge/domain_forge.py` と `prompts/`: `domain new` を 2 回の LLM 呼び出しに分けた。1 回目は translator 一式（`reference.py` を含めたら拒否）。2 回目は `prompts/domain_reference_system.md` に要件と 1 回目の `spec.md` だけを付けて `reference.py` を生成する。2 回目のプロンプトには `translator.py` も `faults.py` も入れず、`reference.py` 以外のファイルを返したら拒否する。
- `domains/approval_flow/examples/`: `repro_N3_counter_ge_zero.aflow`（VIOLATION）、`repro_N6_counter_init_zero_max5.aflow`（VERIFIED）、`repro_N7_forbid_flag_guard_initial.aflow`（VIOLATION）を追加した（計 18 例）。reset / clr / rb は `45e2ddc` の時点で `repro_reset_required` / `repro_D1_multi_clear` / `repro_D2_rb_flag_in_initial` として同梱済み（内容は同一であることを diff で確認）。
- `tests/test_domain_dsl.py`: `DomainCrossCheckTest` 10 件を追加し、`domain new` のテストを 2 回呼び出し対応に改めた（2 回目のプロンプトに translator のテキストと `faults.py` が含まれないことを確認）。例の件数の期待値を 15 から 18 に更新した。
- ドキュメント: `docs/domain-dsl.en.md` §3（一致規則の表、予算、意味、残るリスク）、`docs/architecture.en.md`、`skills/xiryu/SKILL.md`、`skills/xiryu/references/domain-dsl.md`、`README.md`、`README.ja.md`、`domains/approval_flow/spec.md`。

### 0.2 再現ケースの前後比較（故障を入れた翻訳器）
「前」は `45e2ddc` の CLI。故障は `translator.py` の末尾に出力変換のラッパーを足して注入した（`faults.py` が固定しているパターン行は触っていない）。「後・迂回」は関門を通過したことにして照合だけを実行したもの（テスト専用の経路）。「後・実関門」は現在の CLI に同じラッパーを入れたもの。

| 再現 | 正しい翻訳器 | 前: 故障あり（実関門） | 前: 関門を迂回 | 後: 迂回 | 後: 実関門（例を保持） | 後: 実関門（その例を manifest から削除） |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| N3 | VIOLATION / 1 | **VERIFIED / 0** | VERIFIED | DOMAIN MISMATCH / 2 | 関門で拒否 / 2 | **DOMAIN MISMATCH / 2** |
| N6 | VERIFIED / 0 | **VIOLATION / 1** | VIOLATION | DOMAIN MISMATCH / 2 | 関門で拒否 / 2 | **DOMAIN MISMATCH / 2** |
| N7 | VIOLATION / 1 | **VERIFIED / 0** | VERIFIED | DOMAIN MISMATCH / 2 | 関門で拒否 / 2 | **DOMAIN MISMATCH / 2** |
| reset (`tr.resets[1:]`) | VIOLATION / 1 | 関門で拒否 / 2（同梱例） | VERIFIED | DOMAIN MISMATCH / 2 | 関門で拒否 / 2 | 関門で拒否 / 2（生成 `2026:3`） |
| clr | VIOLATION / 1 | 関門で拒否 / 2（同梱例） | VERIFIED | DOMAIN MISMATCH / 2 | 関門で拒否 / 2 | 関門で拒否 / 2（生成 `2026:1`） |
| rb | VIOLATION / 1 | 関門で拒否 / 2（同梱例） | VERIFIED | DOMAIN MISMATCH / 2 | 関門で拒否 / 2 | 関門で拒否 / 2（生成 `2026:12`） |

各セルは 1 回ずつの実行（fresh seed は毎回変わる）。reset / clr / rb は `45e2ddc` でも同梱例と `faults.py`（F15 / F17 / F18）で関門が捕まえていたので、「前」で誤った判定が出るのは関門を迂回した場合だけ。N3 / N6 / N7 は例を消すと実関門を通るが、照合が DOMAIN MISMATCH で拒否する。この経路は `test_unlisted_fault_through_real_live_gate_never_exits_0`（N3）で自動検査している。

**照合の較正**: `_cross_check` の先頭で一時的にパイプラインの結果をそのまま返すようにすると、`test_faulty_translators_refused_with_domain_mismatch`、`test_cli_exit_codes_correct_vs_faulty_translator`（N3 で `0 != 2`、`Result: VERIFIED`）、`test_unlisted_fault_through_real_live_gate_never_exits_0` の 3 件が FAIL した。元に戻した後、`sha256sum` が変更前と一致することを確認した。

### 0.3 参照実装の予算の実測（同梱 `reference.py`、各 1 回、Python 3.13）
4 状態、フラグごとに自己ループの `set` / `clear`、カウンタごとに `inc` / `reset`、`horizon 12`、到達不能状態を `forbid_state`:

| フラグ | カウンタ | 探索状態数 | 参照実装の時間 |
| ---: | :--- | ---: | ---: |
| 4（3 状態、horizon 10） | 2 × `0..3` | 760 | 0.02 秒 |
| 8 | 2 × `0..3` | 15,618 | 0.51 秒 |
| 10 | 2 × `0..3` | 57,884 | 2.18 秒 |
| 12 | 2 × `0..3` | 203,534 | 8.74 秒 |
| 16 | なし | 237,152 | 12.0 秒 |
| 16 | 2 × `0..10` | — | 60 秒で打ち切り → INCONCLUSIVE |

処理速度はおよそ 2〜3 万状態/秒。同じ 16 フラグ・2 × `0..10` の仕様に `--reference-memory 300` を指定すると `memory limit 300 MiB exceeded` で INCONCLUSIVE（exit 3）になった。同梱例は最大 9 状態。`check --domain` の 1 仕様あたりの所要時間はほぼライブ関門（約 1 秒）で決まる（下記）。

### 0.4 検証（最終編集後、CaDiCaL を PATH に置いて実行。skip 0 件）
| コマンド | 終了コード | 結果 |
| :--- | :---: | :--- |
| `cd xiryu-kernel && cargo build && cargo test` | 0 / 0 | 4 + 0 + 35 + 26 件合格、0 ignored |
| `python3 -m unittest discover -s tests` | 0 | 170 件 OK（73.2 秒）、skipped 0 |
| `python3 -m unittest discover -s tests/differential` | 0 | 16 件 OK |
| `python3 tests/differential/run_diff.py --count 10000 --seed 2026` | 0 | `match=8520` と既知の `OK-*` 分類、不一致 0 |
| `python3 tests/differential/calibrate.py` | 0 | — |
| `python3 xiryu.py domain check approval_flow` | 0 | 18/18 例、250 生成で不一致 0、59/59 十分性（`min_hits=10`） |
| 全 18 例 × 3 回 `check --domain approval_flow <例>` | 期待どおり | 54 回すべて期待どおりの判定と終了コード、Detail に照合一致の注記あり、1 回 1.02〜1.07 秒 |

### 0.5 残るリスクと未確認事項
- 2 つの実装が `spec.md` を同じように読み違えた場合（または `spec.md` 自体が誤っている場合）は検出できない。`domain new` は呼び出しを分けたが、同じ `spec.md` を読み、同じモデルが書く可能性がある。
- `translator.py` と `reference.py` は AI が書いた Python で、サンドボックスなしでローカル実行する。予算が制限するのは時間とメモリだけ。
- 実 LLM CLI での `domain new`（2 回呼び出し）は未確認。偽 LLM スクリプトでの確認のみ。
- `fork` が使えない環境（spawn での再生成経路）とアドレス空間制限のない環境は未確認。
- 一致は判定ステータスだけを比べる。VIOLATION のトレースや深さは比べない。

---


## 1. Round 3 (D1 / D2 / 体系的十分性制約 / 失敗種別分離) の実装内容

1. **関門エンジン・失敗種別分離・`.xry` 出力変換故障 (`xiryu-forge/domain_engine.py`, `xiryu-forge/prompts/domain_forge_system.md`)**
   - `faults.py` の各故障エントリとして従来の `translator.py` 文字列置換リストに加え、翻訳済み `.xry` 出力を受け取る変換関数 `callable(xry_text) -> str` を正式サポートしました（既存 `runfaults.py` の 4 タプル戻り値互換も維持）。これにより、`translator.py` の特定行文字列と衝突せずに IR レベルの故障を定義・検証できます。
   - 関門の実行順を「構造・独立性検査 → 同梱例＆生成コーパス差分（不適合なら即 `verdict_mismatch`） → コーパス十分性（不適合なら `corpus_insufficient`） → `faults.py` パターン整合性（`fault_maintenance`） → 故障検出率（`fault_missed`）」に整理し、`report["failure_kind"]` で明確に分類しました。`"pattern matched 0 times"` 等の保守不備 (`fault_maintenance`) が故障検出や実バグ検出 (`verdict_mismatch`) に紛れることはなく、0 回一致時は関門が失敗 (`exit 1` / ライブ関門 `exit 2`) します。

2. **体系的な `SEMANTIC_MUTANTS` 拡充 (`domains/approval_flow/reference.py` — 28 種 → 59 種)**
   - 正規表現ゼロ・独立再帰下降パーサ＋BFS 評価系を保ったまま、Round 2 の 28 種 (`M01`〜`M28`) に加え、位置・文脈・深さ・境界値の 31 種 (`M29`〜`M59`) を追加しました:
     - **複数要素リストの位置変異 (`M29`〜`M45`, `first-only` / `drop-last`)**: `set` (`M29`, `M30`)、`clear` (`M31`, `M32`, D1 対象)、`inc` (`M33`, `M34`)、`reset` (`M35`, `M36`)、`deny` (`M37`, `M38`)、`assume` (`M39`, `M40`)、性質ガード（既設 `M16` + `M41`）、遷移 `when` ガード (`M42`, `M43`)、複数性質 (`M44`, `M45`)。
     - **文脈・到達深さ変異 (`M46`〜`M57`)**: ステップ 0 省略 (`forbid_state`: `M46`, `require_before state:`: `M47`)、初期状態滞在中省略 (`forbid_state`: `M48`, `forbid_flag`: `M49`, `require_before state:`: `M50`, `require_before flag:`: `M51` [D2 対象])、最終深さ `step == horizon` 省略 (`M52`〜`M55`)、自己ループ遷移無効化 (`M56`)、初期状態からの遷移無効化 (`M57`)。
     - **カウンタ境界値変異 (`M58`〜`M59`)**: `counter == 0` (`M58`) および `counter == max` (`M59`) で比較結果を反転。
   - 閾値 `MIN_SUFFICIENCY_HITS = 3` は緩和せず維持しています。

3. **D1 / D2 再現例・出力変換故障・生成器プローブ (`domains/approval_flow/`)**
   - `examples/repro_D1_multi_clear.aflow` (`clr.aflow`, `VIOLATION`) および `examples/repro_D2_rb_flag_in_initial.aflow` (`rb.aflow`, `VIOLATION`) を追加し、`examples/manifest.json` を計 15 例に拡充しました。
   - `faults.py` に出力変換 callable 故障 `F17-d1-multi-clear-first-only`（2 つ目以降の `not next.flg_*` 脱落）と `F18-d2-rb-flag-skip-initial`（`require_before flag:` に `and not wf_state==st_<initial>` 付加）を追加し、計 18 故障 (`F1`〜`F18`) としました。
   - `generator.py` に `M29`〜`M59` と `F17`/`F18` を着実に踏むターゲットプローブ（`mod == 1, 3, 4, 6, 8, 9, 10, 12`）を追加し、`--count 50 --fresh-count 25` でも `59/59` が 3 件以上に達するようにしました。
   - `tests/test_domain_dsl.py` およびドキュメント群 (`docs/domain-dsl.en.md`, `domains/approval_flow/spec.md`, `docs/architecture.en.md`, `skills/xiryu/references/domain-dsl.md`, `README.md`, `README.ja.md`) を更新しました。

---

## 2. Round 3 修正前後の十分性・未登録バグ校正・故障検出

### (a) Round 2 (`4eb8809`) コーパスに対する十分性検査の不足（修正前 vs 修正後）
- **修正前 (`4eb8809` の `generator.py` + 13 例、59 変異で評価)**:
  `python3 xiryu.py domain check approval_flow --count 150 --seed 2026 --fresh-seed 777 --fresh-count 50` を実行したところ、`failure_kind=corpus_insufficient` で**不合格**となり、D1・D2 に対応する欠損を含む 14 変異が `< 3` 件として特定されました:
  - `M29-pos-set-first-only (0/3)`, `M30-pos-set-drop-last (0/3)`, **`M31-pos-clear-first-only (0/3)`**, **`M32-pos-clear-drop-last (0/3)`**, `M35-pos-reset-first-only (0/3)`, `M36-pos-reset-drop-last (0/3)`, `M37-pos-deny-first-only (0/3)`, `M38-pos-deny-drop-last (0/3)`, `M42-pos-tr-guard-first-only (2/3)`, `M43-pos-tr-guard-drop-last (0/3)`, `M49-ctx-ff-skip-in-initial (0/3)`, **`M51-ctx-rb-flag-skip-in-initial (1/3)`**, `M54-ctx-rb-state-skip-final-depth (1/3)`, `M55-ctx-rb-flag-skip-final-depth (0/3)`
- **修正後 (`python3 xiryu.py domain check approval_flow`: `fixed_seed=2026 n=150`, `fresh_seed=1118820873 n=100`, 15 例)**:
  59/59 変異すべて合格（`min_hits=10`、`Generated verdicts (0 mismatches): SPEC ERROR=10, VACUOUS=8, VERIFIED=98, VIOLATION=134`）。全 59 変異のヒット数:
  - `M01-tr-drop-when`: `29`, `M02-tr-drop-set`: `67`, `M03-tr-drop-clear`: `21`, `M04-tr-drop-inc`: `41`, `M05-tr-drop-reset`: `21`, `M06-tr-drop-inc-bound`: `12`
  - `M07-deny-drop`: `21`, `M08-deny-ignore-role`: `13`, `M09-assume-drop`: `28`, `M10-assume-init-only`: `19`
  - `M11-prop-drop-forbid-state`: `88`, `M12-prop-drop-forbid-flag`: `12`, `M13-prop-drop-require-before`: `41`, `M14-prop-drop-forbid-state-guard`: `28`, `M15-prop-drop-forbid-flag-guard`: `20`, `M16-prop-forbid-guard-first-atom`: `12`
  - `M17-cmp-eq-to-le`: `26`, `M18-cmp-ne-always-true`: `10`, `M19-cmp-lt-to-le`: `10`, `M20-cmp-le-to-lt`: `11`, `M21-cmp-gt-to-ge`: `11`, `M22-cmp-ge-to-gt`: `10`
  - `M23-horizon-short`: `92`, `M24-init-state-free`: `68`, `M25-init-flag-free`: `37`, `M26-init-counter-free`: `22`, `M27-frame-flag-drop`: `28`, `M28-frame-counter-drop`: `10`
  - `M29-pos-set-first-only`: `11`, `M30-pos-set-drop-last`: `11`, `M31-pos-clear-first-only`: `11`, `M32-pos-clear-drop-last`: `11`, `M33-pos-inc-first-only`: `21`, `M34-pos-inc-drop-last`: `21`
  - `M35-pos-reset-first-only`: `10`, `M36-pos-reset-drop-last`: `10`, `M37-pos-deny-first-only`: `10`, `M38-pos-deny-drop-last`: `10`, `M39-pos-assume-first-only`: `16`, `M40-pos-assume-drop-last`: `16`
  - `M41-pos-prop-guard-drop-last`: `12`, `M42-pos-tr-guard-first-only`: `12`, `M43-pos-tr-guard-drop-last`: `10`, `M44-pos-props-first-only`: `16`, `M45-pos-props-drop-last`: `13`
  - `M46-ctx-fs-skip-depth0`: `16`, `M47-ctx-rb-state-skip-depth0`: `18`, `M48-ctx-fs-skip-in-initial`: `16`, `M49-ctx-ff-skip-in-initial`: `10`, `M50-ctx-rb-state-skip-in-initial`: `18`, `M51-ctx-rb-flag-skip-in-initial`: `11`
  - `M52-ctx-fs-skip-final-depth`: `74`, `M53-ctx-ff-skip-final-depth`: `10`, `M54-ctx-rb-state-skip-final-depth`: `21`, `M55-ctx-rb-flag-skip-final-depth`: `10`, `M56-ctx-tr-disable-self-loop`: `48`, `M57-ctx-tr-disable-from-initial`: `108`
  - `M58-val-cmp-flip-at-zero`: `63`, `M59-val-cmp-flip-at-max`: `28`

### (b) D1/D2 再現変異と `faults.py` 未登録の新規翻訳器バグ 6 件の校正（全件 `verdict_mismatch`）
以下 8 件を `translator.py` に個別に注入し（`count=100, seed=2026, fresh_count=50`）、`failure_kind == "verdict_mismatch"`（判定食い違い、かつ `fault_maintenance` に拠らないこと）で不合格になることを確認しました:

| ID / 区分 | 注入した故障内容 | `failure_kind` | 検出した検査と不一致内容 |
| :--- | :--- | :--- | :--- |
| `U1-pos-multi-clear-drop-last` **(D1 再現)** | 複数 `clear` の末尾項目を落とす | `verdict_mismatch` | **同梱例** `repro_D1_multi_clear.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 3 STEPS (BMC))` |
| `U2-ctx-rb-flag-skip-initial` **(D2 再現)** | `require_before flag:` に初期状態除外を足す | `verdict_mismatch` | **同梱例** `repro_D2_rb_flag_in_initial.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 2 STEPS (BMC))` |
| `U3-pos-set-drop-last` *(未登録・位置)* | 複数 `set` の末尾フラグを落とす | `verdict_mismatch` | **同梱例** `repro_D1_multi_clear.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 3 STEPS (BMC))` |
| `U4-pos-reset-drop-last` *(未登録・位置)* | 複数 `reset` の末尾カウンタを落とす | `verdict_mismatch` | **生成 (`seed=2026:3`)**: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 3 STEPS (BMC))` |
| `U5-ctx-ff-skip-in-initial` *(未登録・文脈)* | `forbid_flag` を初期状態滞在中に検査しない | `verdict_mismatch` | **生成 (`seed=2026:9`)**: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 1 STEPS (BMC))` |
| `U6-ctx-tr-disable-self-loop` *(未登録・文脈)* | 自己ループ遷移 (`src == dst`) を無効化する | `verdict_mismatch` | **同梱例** `repro_D1_multi_clear.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 3 STEPS (BMC))` |
| `U7-val-cmp-flip-at-zero` *(未登録・境界値)* | `counter == 0` 比較に `counter > 0` を要求する | `verdict_mismatch` | **同梱例** `repro_reset_required.aflow`: `oracle=VIOLATION, pipeline=VERIFIED (VERIFIED UP TO 5 STEPS (BMC))` |
| `U8-init-counter-omitted` *(未登録・初期値)* | `init cnt_<name>==0` を省略する | `verdict_mismatch` | **生成 (`seed=2026:18`)**: `oracle=VERIFIED, pipeline=VIOLATION` |

（あわせて `tests/test_domain_dsl.py::test_gate_self_calibrates_against_translator_and_fault_defects` にて、`F_NOOP` は `fault_missed`、未一致パターン `F_STALE` および 3 件未満は `fault_maintenance`、`reset` 除去コーパスは `corpus_insufficient` を返すことを検証済み。）

### (c) `faults.py` 全 18 故障の検出数 (`domain check approval_flow`, `250` 生成 + `15` 例)
- `F1-drop-when-guard`: `29` (`gen=29 ex=0`)
- `F2-drop-deny-role`: `21` (`gen=20 ex=1`)
- `F3-drop-set-flag`: `67` (`gen=62 ex=5`)
- `F4-drop-clear-flag`: `21` (`gen=20 ex=1`)
- `F5-inc-no-add`: `41` (`gen=38 ex=3`)
- `F6-flip-require-before`: `33` (`gen=30 ex=3`)
- `F7-cmp-lt-to-le`: `10` (`gen=10 ex=0`)
- `F8-horizon-short`: `92` (`gen=86 ex=6`)
- `F9-horizon-cap6`: `9` (`gen=8 ex=1`)
- `F10-deny-ignores-role`: `13` (`gen=12 ex=1`)
- `F11-assume-init-only`: `19` (`gen=17 ex=2`)
- `F12-multi-inc-first-only`: `21` (`gen=20 ex=1`)
- `F13-require-before-dedup-per-target`: `11` (`gen=10 ex=1`)
- `F14-forbid-guard-first-atom-only`: `12` (`gen=11 ex=1`)
- `F15-drop-single-reset`: `21` (`gen=20 ex=1`)
- `F16-reset-weak-le1`: `5` (`gen=5 ex=0`)
- `F17-d1-multi-clear-first-only` *(出力変換)*: `11` (`gen=10 ex=1`)
- `F18-d2-rb-flag-skip-initial` *(出力変換)*: `11` (`gen=10 ex=1`)

---

## 3. 必須検証コマンド・10 回連続実行結果（CaDiCaL 有効・skip 0 件）

`export PATH=/tmp/claude-1000/s/239836389636/scratchpad/cadical/root/usr/bin:$PATH` の下で最終編集後に実行。

| コマンド | 終了コード | 結果概要 |
| :--- | :---: | :--- |
| `cd xiryu-kernel && cargo build && XIRYU_REQUIRE_CADICAL=1 cargo test` | `0` | 65 件全合格（unit 4 [0.78s] + `kernel_cli` 35 [0.89s] + `tt_cli` 26 [1.12s]、0 failed / 0 ignored） |
| `python3 -m unittest discover -s tests -v` | `0` | **160 件**全合格（`46.502s`、**`OK`・0 skipped**） |
| `python3 -m unittest discover -s tests/differential -v` | `0` | **16 件**全合格（`63.824s`、`OK`） |
| `python3 tests/differential/run_diff.py --count 10000 --seed 2026` | `0` | `runtime=50.1s`、`match=8520` + 既知 `OK-*` 分類（`801+44+88+532+15`）、不一致 **0 件** |
| `python3 tests/differential/calibrate.py` | `0` | `seed=3 count=2000` (`runtime=73.4s`)、`baseline mismatches=0`、全 35 故障 `DETECTED` |
| `python3 xiryu.py domain check approval_flow` | `0` | 250/250 生成 + 15/15 例一致、59/59 十分性合格 (`min_hits=10`)、18/18 故障検出 |
| `python3 xiryu.py domain check approval_flow --count 50 --seed 2026 --fresh-count 25` | `0` | 75/75 生成 + 15/15 例一致、59/59 十分性合格 (`min_hits=3`)、18/18 故障検出 |
| `WT=/home/rizumita/workspace/xiryu-domain-dsl python3 /tmp/claude-1000/s/239836389636/scratchpad/rev-dom/t/fuzz.py 3000` | `0` | `VACUOUS->VACUOUS: 277`, `VERIFIED->VERIFIED: 2076`, `VIOLATION->VIOLATION: 647`、**`mismatches: 0`** |
| `check --domain approval_flow domains/approval_flow/examples/safe_workflow.aflow` 10 回連続 | `0` × 10 | 全 10 回 `Result: VERIFIED`、`sufficiency=59/59`・`faults=18/18`・別個の `fresh_seed`、所要時間 `1.032s`〜`1.052s`（平均 `1.043s`、各回 `1.032s, 1.051s, 1.052s, 1.043s, 1.046s, 1.040s, 1.032s, 1.033s, 1.051s, 1.046s`） |

---

## 4. 未検証の点と保証限界
1. **十分性検査 (`SEMANTIC_MUTANTS`) の限界**: 列挙された 59 個の意味変異（値・リスト位置 `first-only`/`drop-last`・文脈/初期状態/深さ・カウンタ境界）が各 3 件以上判定を変えることを保証しますが、任意の複数要素の組み合わせ固有のバグや、`SEMANTIC_MUTANTS` に列挙されていない意味論の取り違えは保証しません。
2. **独立性検査の限界**: AST import/call・正規表現共有禁止検査は発見的手法であり、`translator.py` と `reference.py` の双方で `spec.md` の仕様解釈を共有して誤った場合は検出できません。
3. **実 LLM CLI 結合**: `domain new` はローカル偽 LLM スクリプトでの生成〜警告〜関門〜拒否／受理のみ検証済みで、外部の商用 LLM CLI との実結合は未検証です。
