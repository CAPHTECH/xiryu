# xiryu（犀龍）

**Claude Code / Codex / Cursor / Antigravity に「数学的安全カーネル」を組み込む AI エージェント用スキル & 検証基盤。** 普段どおり頼むだけで信頼できない AI（龍）がモデル化・反例発見・修正・証明生成を自律実行し、外部依存ゼロの極小カーネル（犀：`xiryu-kernel` / `xiryu-tt`）がすべての証明を機械監査します。

[公式サイト](https://caphtech.github.io/xiryu/ja/)（[セキュリティ検証](https://caphtech.github.io/xiryu/ja/security/)） | [English README](README.md) | [比較デモ](docs/demo-comparison.ja.md) | [AI エージェント用スキル](skills/xiryu/SKILL.md) | [Architecture (EN)](docs/architecture.en.md) | [DSL Reference (EN)](docs/dsl-reference.en.md) | [Declarative DSFLs (EN)](docs/declarative-dsfl.en.md) | [Python DSFLs (EN)](docs/domain-dsl.en.md) | [Refinement (EN)](docs/refinement.en.md)

---

## AI エージェントで 60 秒体験（コマンドを覚える必要なし）

1. **初回だけ 1 行で導入（スキル＋ビルド済みネイティブバイナリ＋同梱 CaDiCaL。Linux / Apple Silicon Mac）:**

   ```bash
   curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh -s -- --install-skill
   ```

   *（ビルド済みアーカイブの導入と通常のネイティブ検査には `git` / Python 不要。`contract check --base-ref` 等の Git 比較には `git` が必要。`mise use -g github:CAPHTECH/xiryu` + `gh skill install CAPHTECH/xiryu xiryu`、ネイティブ Windows は `install.ps1 -Prebuilt` + `gh skill install CAPHTECH/xiryu xiryu` も利用可能）*

2. **AI エージェントに普段どおり質問する:**
   - *「この 3 台構成のローリングデプロイで、クォーラムが壊れることはない？」*
   - *「この Terraform プランで `orders` DB がインターネット公開されていない？」*
   - *「この PostgreSQL マイグレーション、本番でロック事故起きない？」*

3. **裏側で自動的に起きること:**

   ```text
   あなた: 「この 3 台構成のローリングデプロイで、クォーラムが壊れることはない？」
   AI:     （裏で xiryu を自動実行）
           -> VIOLATION (exit 1): begin_upgrade__2 -> begin_upgrade__1 で正常ノードが 1 台に減少
           -> ガードを追加: count(m in nodes: m.healthy) > 2
           -> クォーラムを再検証: INFINITE-STEP VERIFIED (k-Induction, DRAT カーネル検証済み)
           -> 更新が最後まで終わることを検証: INFINITE-STEP VERIFIED (complete LTL, steps=8, DRAT カーネル検証済み)
           -> Scope と unmodeled（未モデル化範囲）をそのまま添えた PR サマリを返却
   ```

素の AI レビューとの違いは [比較デモ](docs/demo-comparison.ja.md) をご覧ください（`./scripts/demo_side_by_side.sh --no-pause` で実機再現できます）。

## 3 つの標準入口（[導入判断](docs/dsfl-adoption.ja.md)）

1. **AI エージェントとの要件固め（DSFL）:** 状態・操作順・権限・再試行・中断が関わる変更では、AI が 20 行程度の宣言的 DSFL を生成・更新して `check`・`ambiguity`・`capability`・`judgment`・`diff` を回し、人間は未決の業務判断（`ambiguity` / `judgment` の境界）だけを決めます（[手順](skills/xiryu/references/requirements-first.md)）。
2. **CI のゼロモデルガード:** モデルを書かずに `xiryu guard compose|k8s|k8s_rbac|aws_iam|openapi|terraform|postgres|mysql` を CI で実行し、設定ファイルやゼロダウンタイム SQL マイグレーションを検査します（[guard](docs/guard.en.md)）。
3. **PR 境界の一括契約ゲート:** `xiryu contract check --base-ref origin/main` で仕様健全性（`check --evidence` と任意の `capability` / `structure`）・変更ドリフト（`--base-ref` 指定時の `diff` と、マニフェスト設定済みの `judgment --baseline`）・マニフェスト設定済みの実行ログ照合（`trace check`、マップ設定時は `--map`）をまとめて検査します（[契約ゲート](skills/xiryu/references/contract-gate.md)、[証跡ブリッジ契約](docs/evidence-bridge.en.md)）。

- **実装の確認:** 実行ログを `trace check --domain` で照合し、再現確認した不具合は固定の `conformance --plan` 回帰テスト（[テストランナー用 SDK](sdk/README.md) で pytest / Vitest / Jest / cargo test / Swift Testing / JUnit 5 / Go から実行可）として残します。別実装や標準ライブラリがある場合は差分照合を使います。
- **モデルを書かないケース:** 単純な計算・変換、状態を持たない処理、正解にできる既存実装がすでにある処理では DSFL を生成せず（モデルを書かず）、境界値の通常テストや差分照合を優先します。
- **任意・探索/研究用の `xiryu test` ツール群:** `test plan`・`test source`・`test diagnose`・`test rank`・`test triage`・`test mutate` は、テスト不足や変異を調べる探索的ワークフローです（[`skills/xiryu/references/test-plans.md`](skills/xiryu/references/test-plans.md)・[`skills/xiryu/references/adequacy-review.md`](skills/xiryu/references/adequacy-review.md)）。CI の標準ゲートにはせず、提案は必ず再生と人間確認を経た仮説として扱ってください。
- [Python 公開 API の照合](skills/xiryu/references/test-plans.md#python-api-coverage)は `xiryu test source --api-coverage` でモデルに対応しない候補を列挙します。明示的にプローブを実行すると呼び出しの不足も確認できます。要確認は終了値3。呼び出しだけで動作の正しさは判断できません。[`--suggest-tests`](skills/xiryu/references/test-plans.md#suggest-tests-for-api-gaps) を付けると、再生用の固定プランや前提付きの Python テスト例を提案します。`--suggest-sequences` ではコレクションの境界値や更新後の状態も検査候補に加えます。[`--select-checks`](skills/xiryu/references/test-plans.md#select-checks-from-the-api) は公開 API を基に候補を絞り、スライス代入が拒否された後の状態を調べる検査も提案します。
- [継承した操作の調査と list との比較](skills/xiryu/references/test-plans.md#compare-inherited-operations-with-list)では、`--include-inherited` で Python API の調査範囲を広げます。`collections.abc` の列、`typing.List`、`collections.UserList` の継承もたどります。`--compare-list` は継承した操作も含め、Python の list と比較する検査候補を生成します。`extend` の候補には自己追加用の `check_self_extend(make)` も含まれます。追加が止まらない実装があるため、メモリと時間に上限を設けて別途実行してください。信頼できるクラスで、引数なしの `__init__()` が外部への副作用なく同じオブジェクトを空にする仕様なら、`test_candidates.list_reinitializations` にある `check_reinitialize(make)` で検査できます。
- [加算とスライスの戻り値の型](skills/xiryu/references/test-plans.md#check-result-types-for-addition-and-slicing)を調べる候補は、`--compare-list` の `test_candidates.list_result_types` に出ます。仕様で定めたクラスと、完全一致が必要かを指定して検査します。
- [浅いコピーの独立性](skills/xiryu/references/test-plans.md#check-that-a-shallow-copy-is-independent)を調べる候補は、`--compare-list` の `test_candidates.list_shallow_copies` に出ます。`copy.copy(x)` の結果に要素を追加しても元の列が変わらないと API が約束する場合だけ、`check_shallow_copy(make)` を使ってください。入れ子の値は共有されていても構いません。
- [添字とスライスの代入・削除](skills/xiryu/references/test-plans.md#check-item-assignment-and-deletion)を list と比べる候補は、`--compare-list` の `test_candidates.list_item_edits` に出ます。`check(make)` は範囲外を含む整数の添字を調べます。`check_slices(make)` は、スライスも list と同じ動作だと API が約束する場合だけ使ってください。

---

## 裏側でエージェントが実行していること（60 秒 CLI デモ）

次の 2 つのバグは、アクション・ファイル・ファイアウォールルールを 1 つずつ読んでも見えません。1 つ目はデプロイの 2 つの手順が交互に進んだときだけ、2 つ目は 2 つのセキュリティグループを組み合わせたときだけ現れます。xiryu はどちらも反例付きで報告し、修正後のローリングデプロイは長さに上限のない全実行について証明します。

```bash
mise use -g github:CAPHTECH/xiryu      # ネイティブ xiryu・同梱 CaDiCaL・カーネル（他の導入方法は「インストール」）
git clone --depth 1 https://github.com/CAPHTECH/xiryu.git && cd xiryu   # 例ファイルを取得するためだけ
```

### 1. ローリングデプロイ: 2 台が同時に切り離される（`cluster` DSFL）

[`examples/infra/rolling_deploy_unsafe.dsl`](examples/infra/rolling_deploy_unsafe.dsl) は 3 台のプールを更新します。`begin_upgrade` は正常な `v1` のノードを 1 台切り離し、`finish_upgrade` はそれを戻します。各アクションが触るのは 1 台だけですが、1 台目が戻る前に 2 台目が始まるのを止めるものがないため、2 手順が交互に進むと `quorum_ready nodes`（正常なノードが 2 台以上）が破れます:

<!-- readme-demo:begin -->
```console
$ xiryu check --domain cluster examples/infra/rolling_deploy_unsafe.dsl
[xiryu] Result: VIOLATION
[xiryu] Assurance: declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)
Counterexample (confirmed in domain terms): [diff: Step 0 is the full state, later steps list only changed fields; --full-trace for full states]
  Step 0: nodes__0__version=v1 nodes__1__version=v1 nodes__2__version=v1 true={nodes__0__healthy, nodes__1__healthy, nodes__2__healthy}
  Step 1: --begin_upgrade__2--> nodes__2__version=v2 true={nodes__0__healthy, nodes__1__healthy}
  Step 2: --begin_upgrade__1--> nodes__1__version=v2 true={nodes__0__healthy}
[xiryu] Detail: cross-checked by explicit search (5 states); 1-step TV passed (9 obligations kernel-checked in 0.10s)
[xiryu] Scope: one 2-step run from init in the model (solver model checked against the CNF, not kernel-checked); evidence: the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) and explicit-state explore() agrees; unmodeled: whether the implementation can take this run, anything not declared in the spec or not modeled by the DSFL, a mistake in the shared declarative frontend (both sides come from one parse)
$ echo $?
1
```

[`examples/infra/rolling_deploy_quorum.dsl`](examples/infra/rolling_deploy_quorum.dsl) はガード `count(m in nodes: m.healthy) > 2` を 1 つ足し、同じ `quorum_ready nodes` を `mode induction` で検査します。長さに上限のないすべての実行でクォーラムが保たれます:

```console
$ xiryu check --domain cluster examples/infra/rolling_deploy_quorum.dsl
[xiryu] Result: VERIFIED
[xiryu] Assurance: declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)
[xiryu] Detail: INFINITE-STEP VERIFIED (k-Induction); cross-checked by explicit search (20 states); 1-step TV passed (10 obligations kernel-checked in 0.00s)
[xiryu] Scope: unbounded: every reachable state (k-induction, k=3, kernel-certified); evidence: the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) and explicit-state explore() agrees; unmodeled: anything not declared in the spec or not modeled by the DSFL, rule/assume are assumed, not checked, a mistake in the shared declarative frontend (both sides come from one parse)
$ echo $?
0
```

[`examples/infra/rolling_deploy_safe.dsl`](examples/infra/rolling_deploy_safe.dsl) は同じプールとアクションを `mode ltl_complete` で検査します。弱公平性のもとで、全ノードがいずれ更新済みかつ正常になります。`ltl_complete` には安全性のプロパティを書けず、このファイルはクォーラムを検査しないため、2 つのファイルに分けて検査します:

```console
$ xiryu check --domain cluster examples/infra/rolling_deploy_safe.dsl
[xiryu] Result: VERIFIED
[xiryu] Assurance: declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)
[xiryu] Detail: INFINITE-STEP VERIFIED (complete LTL, steps=8); cross-checked by explicit search (20 states); 1-step TV passed (18 obligations kernel-checked in 0.21s)
[xiryu] Scope: unbounded: every fair run (complete LTL, completeness bound 8, kernel-certified); evidence: the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) and explicit-state explore() agrees; unmodeled: finite (deadlocking) runs, anything not declared in the spec or not modeled by the DSFL, rule/assume/fairness are assumed, not checked, a mistake in the shared declarative frontend (both sides come from one parse)
$ echo $?
0
```

### 2. 2 つのセキュリティグループを合わせると DB が全 IPv4 アドレスに開いている（`config_policy` DSFL）

[`examples/infra/fixtures/tf_plan_split_sg.json`](examples/infra/fixtures/tf_plan_split_sg.json)（`terraform show -json` のプラン）の `orders` データベースは `publicly_accessible = false`・ストレージ暗号化済みで、セキュリティグループが 2 つ付いています。どちらも `0.0.0.0/0` は開けていません。`sg-office-vpn` は `0.0.0.0/1`、`sg-partner-api` は `128.0.0.0/1` からのポート 5432 を許可しており、両者の和集合が IPv4 全体になります。`domain extract` は DB に付いた全グループの CIDR の和集合をとってプランを事実に変換し、[`examples/infra/tf_split_sg_policy.dsl`](examples/infra/tf_split_sg_policy.dsl) が公開 DB を禁止します:

```console
$ xiryu domain extract terraform examples/infra/fixtures/tf_plan_split_sg.json -o examples/infra/tf_split_sg_extracted.dsl
[domain-extract] Wrote examples/infra/tf_split_sg_extracted.dsl
$ echo $?
0
$ xiryu check --domain config_policy examples/infra/tf_split_sg_policy.dsl
[xiryu] Result: VIOLATION
[xiryu] Assurance: declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)
Counterexample (confirmed in domain terms):
  Step 0: cfg_orders_count=1 true={has_public_ingress, has_broad_public_ingress, public_db_exposed, broad_public_db_exposed, external_db_exposed}
[xiryu] Detail: cross-checked by explicit search (1 states); 1-step TV passed (3 obligations kernel-checked in 0.03s)
[xiryu] Scope: one 0-step run from init in the model (solver model checked against the CNF, not kernel-checked); evidence: the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) and explicit-state explore() agrees; unmodeled: whether the implementation can take this run, anything not declared in the spec or not modeled by the DSFL, a mistake in the shared declarative frontend (both sides come from one parse)
$ echo $?
1
```
<!-- readme-demo:end -->

上の `-o` はコミット済みの `tf_split_sg_extracted.dsl` を同じ内容で書き直します。グループを片方だけ付けた場合、抽出結果は「広い公開」（`broad_public_db_exposed`）にはなりますが `public_db_exposed` にはなりません。

出力の読み方: `VIOLATION` の反例は独立した明示状態探索でも見つかったものです（`Assurance: declarative+tv+explore`）。`1-step TV passed (N obligations kernel-checked)` は、この入力をソルバ用の論理式へ翻訳した結果が、独立に構築した意味論と 1 ステップ同値であることを証明し、その DRAT 証明をすべて `xiryu-kernel` が受理したという意味です。`VERIFIED` は判定の根拠となる UNSAT 証明書をすべてカーネルが受理したという意味です。証明していないこと: `.dsl` のモデルが実システムと一致すること、（`domain extract` では）抽出器がプランを正しく読んだこと。`Detail:` 行の時間は実行ごとに変わります。これらのコマンドは Python なしのネイティブバイナリで動きます。`tests/test_cli_coverage.py` がこのブロックを（ネイティブと `xiryu-forge/delegate.py` の両方で）実行し、出力と終了コードを照合します。

---

## 他手法・既存ツールとの棲み分け（使わない場面を含む）

棲み分けと導入判断の正本は本文書と [docs/dsfl-adoption.ja.md](docs/dsfl-adoption.ja.md) です（公式サイト `site/` は入門・デモ紹介に留めます）。xiryu は既存の検証系・仕様言語・リンターを置き換えるものではありません。

| 比較軸 | 主な得意領域 | xiryu が補う領域 | 使い分けの目安 |
| :--- | :--- | :--- | :--- |
| **言語統合型の検証**（Blood / Rattle / Verus など） | 対象言語のメモリ安全性、境界検査、所有権、単一関数の純粋ロジック | 実行系（V8 / Swift / JVM / Python / Go / DB / インフラ）から検証を切り離し、言語の外側と複数ランタイムの契約境界を扱う | 関数内部やメモリ安全性は言語側と通常テストに任せ、インフラ・DB・運用手順やサービス間契約に xiryu を使う |
| **独立仕様言語・ポリシー言語**（Quint / FizzBee / P 3.0 / Cedar など） | 分散プロトコルや状態機械の探索エコシステム、実行時の認可ポリシー評価 | 外部依存ゼロの極小カーネル（`xiryu-kernel` DRAT / `xiryu-tt`）＋宣言的 DSFL の 2 経路 1 ステップ翻訳検証＋必須の `Scope` / `unmodeled` 明示＋仕様健全性・変更監査スイート（`ambiguity`・`capability`・`judgment`・`diff`・`structure`・`meta`）＋任意の `codegraphen` 疎結合連携（[diff.md](skills/xiryu/references/diff.md)） | 専用の探索基盤や実行時認可評価が目的なら各言語を使う。最小 TCB の証明書監査・変更差分の機械照合・未モデル化範囲の明示を重視するときに xiryu を選ぶ |
| **既存リンター・構成スキャナー**（Checkov / Trivy / OPA / Squawk など） | 単一リソースの IaC 規約、CVE スキャン、汎用ポリシー、単一 SQL 文の構文 lint ルール数 | `xiryu guard` で複数リソースの合成結果（例: 分割された SG の CIDR 和集合）やロールアウト相互作用の不具合（例: 無停止 SQL マイグレーション）を扱い、未モデル化範囲をフェイルクローズで明示する | 単一リソースの網羅的 lint や脆弱性検出は既存リンターを使い、`guard` は合成条件とデプロイ手順の相互作用チェックとして併用する（[実リポジトリ結果](docs/guard-corpus.md)） |

**使わない場面:**
- 単純な計算や変換、状態を持たない処理、正解にできる既存実装・標準ライブラリがある処理（境界値の通常テストや差分照合で足りる）。
- メモリ安全性・境界検査・所有権・単一関数の純粋ロジック（言語機能・言語統合型検証・ユニットテストに任せる）。
- 単一リソースの IaC 規約チェック、CVE スキャン、単一 SQL 文の構文 lint、実行時の認可ポリシー評価（Checkov / Trivy / OPA / Squawk / Cedar 等を使う）。
- 単一の散文仕様書を読むだけで欠陥検出数を増やしたい場合（平文チェックリストとの盲検比較 2 本では天井付近で優位差は確認できていない。根拠は [docs/dsfl-adoption.ja.md](docs/dsfl-adoption.ja.md)）。
- セキュリティ検証を xiryu 単独で完結させたい場合（[research/security-eval/README.md](research/security-eval/README.md) の合成 18 ケース実測では欠陥 `9/9`・フェイルクローズ `2/2`・誤警報 `0/4`・0.82 秒の一方、暗黙タイミング差・SQLi 等のテイント・ログ未記録バイパスの盲点 `3/3` が exit `0` で素通りする。SAST・Checkov/Trivy・Fuzzing・WORM ログ・独立レビューと併用する）。
- 通常テストや独立したコードレビューの代わりを期待する場合（実際の変更 5 件とも、全テスト通過後の独立レビューで不具合が見つかった）。

---

## インストール

| 方法 | 導入されるもの | Python |
| :--- | :--- | :--- |
| `mise use -g github:CAPHTECH/xiryu` | 単一リリースアーカイブ: ネイティブ `xiryu`・`xiryu-forge`・`xiryu-kernel`・`xiryu-tt`・同梱 `cadical`。v0.9.0 からは `share/xiryu` に Python ソースとエージェント用スキルも含む | **ネイティブ** のコマンドには不要。**委譲** のコマンドに Python 3.11+（v0.8.1 以前は `XIRYU_HOME` にチェックアウトも必要） |
| `curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh \| sh`（Linux または Apple Silicon 搭載 Mac） | 同じアーカイブを `~/.local/share/xiryu` に配置（クローンなし。v0.8.1 以前はチェックアウトも取得するため `git` が必要）。`~/.local/bin/xiryu` のラッパが `XIRYU_HOME` を Python ソースの場所に設定 | **委譲** のコマンドに Python 3.11+ |
| `install.ps1 -Prebuilt`（ネイティブ Windows） | 同じアーカイブ（`xiryu-windows-x86_64.zip`。v0.3.3 から公開）を `%LOCALAPPDATA%\xiryu\bin` に | mise と同じ |
| `git clone` ＋ `./install.sh` または `cargo build --release` | チェックアウト内の `install.sh` は `cargo` があればソースからビルドし、なければビルド済みバイナリを取得（`--build-from-source` でソースビルドを強制） | `xiryu-forge/delegate.py` に Python 3.11+ |

**ネイティブ** と **委譲** の意味は [ネイティブ `xiryu` と `python3 xiryu-forge/delegate.py`](#ネイティブ-xiryu-と-python3-xiryu-forgedelegatepy) を参照してください。

### 必要な環境
* 対応 OS: Linux（`x86_64` / `aarch64`）・macOS（Apple Silicon、`arm64`）・ネイティブ Windows（`x86_64-pc-windows-msvc` — コアの `.xry`・宣言的 `.toml` DSFL・`tt_bridge`・上限付きのライブ Python DSFL に対応）。Windows で `apt install cadical`・`install.sh`・`fork` 並列の Python DSFL ゲート・HMAC ゲートキャッシュが必要な場合は、引き続き **WSL2（Ubuntu / Debian）** を推奨します
* Windows x86_64 向け v0.3.3〜v0.3.5 アーカイブの Rust 製実行ファイル 4 本には、Microsoft Visual C++ ランタイムの `VCRUNTIME140.dll` が必要です。
* Python 3.11+（標準ライブラリのみ・`pip` 依存なし）: `python3 xiryu-forge/delegate.py`、ネイティブバイナリがそこへ委譲するコマンド、テストスイートにだけ必要です。リリースアーカイブのネイティブバイナリは Python を必要としません。`python3 xiryu-forge/delegate.py` が持つのは委譲されるコマンドだけです（Issue #137。加えて `PY_REF_ONLY = {"guard", "trace attest"}` と、Step 1 直列パリティ参照用に別途保持する `xiryu-forge/trace_refine.py`）。そのうち検証するコマンド（`check`（`--json`・`--domain` を含む）、`domain check` / `verify`、`guard`）は、Rust の `xiryu-forge` バイナリ（`xiryu-forge-rs/` でビルドしたもの、またはリリースアーカイブのもの）も必要とします。純 Python のフォールバックはありません。`trace refine --concurrent` も `.xry` の解析にフォージを使います。`domain list` と `--help` はフォージなしで動きます（`trace check`、直列 `trace refine`、`trace attest` はネイティブ）。
* CaDiCaL SATソルバ — 単一リリースアーカイブ（`mise`・`install.sh --prebuilt`・`install.ps1`）には、固定リビジョンからビルドした `cadical`（MIT、`THIRD_PARTY_LICENSES` 参照）が `xiryu` と同じディレクトリに**同梱**されるため、別途の導入は不要です。それ以外の場合は macOS では `brew install cadical`、Debian/Ubuntu では `sudo apt install cadical`
  * xiryu はソルバを、まず環境変数 `XIRYU_CADICAL` から、次に実行中のネイティブ `xiryu` / `xiryu-forge` と同じディレクトリの `cadical`（`cadical.exe`。Python ランナーは解決済み `xiryu-kernel` と同じディレクトリ）から、最後に `PATH` 上の `cadical` から探します
    （例: `export XIRYU_CADICAL=/opt/cadical/bin/cadical`）。見つからない場合は1行のエラーを出して終了コード2で終了します。
* Rust (`cargo`): **任意** — Linux（`x86_64` / `aarch64`）および macOS（Apple Silicon、`arm64`）では `install.sh` が GitHub Releases のビルド済みカーネルを SHA-256 検証付きで自動取得するため不要です（`--build-from-source` やローカル開発時のみ使用）。

### mise（単一リリースアーカイブ。Python / Rust / CaDiCaL の準備不要）

```bash
mise use -g github:CAPHTECH/xiryu     # Linux (x86_64 / aarch64)・macOS (Apple Silicon のみ)・Windows (x86_64)
xiryu --version
xiryu check path/to/spec.xry
```

[v0.3.3](https://github.com/CAPHTECH/xiryu/releases/tag/v0.3.3) 以降、GitHub Releases はプラットフォームごとに**1 つのアーカイブ** `xiryu-<platform>.tar.gz`（Windows は `xiryu-windows-x86_64.zip`）と、個別に検証するための `SHA256SUMS.txt` を配布します。[v0.3.3 のインストール検証](docs/release-checklist.md)で、mise 2026.10.13 は GitHub API が返したアセットのダイジェストを使ってダウンロードを検証しました。

アーカイブは `xiryu`・`xiryu-forge`・`xiryu-kernel`・`xiryu-tt`・固定リビジョンの `cadical`（Windows は `.exe`）・`THIRD_PARTY_LICENSES`（CaDiCaL とバイナリにリンクされた第三者コードのライセンス）・`LICENSE` を含みます。v0.9.0 からは、委譲のコマンドが使う Python ソースとエージェント用スキルも `share/xiryu` に入ります。Linux 版は musl の完全静的リンクなので Alpine や古い glibc のディストリビューションでも動きます。macOS 版の `xiryu-darwin-aarch64.tar.gz` には、システムライブラリのみにリンクした arm64 版の `cadical` が含まれます。`xiryu` は同じディレクトリの `cadical`・`xiryu-kernel`・`xiryu-tt` を使うので、任意の場所に展開してそのディレクトリに `PATH` を通すだけでも同じです。リリースワークフローは、展開したアーカイブだけ（`PATH` や `XIRYU_*` のソルバなし）で `.xry` の `xiryu check` が通ることを確認しています。ネイティブ CLI が `xiryu-forge/delegate.py` に委譲するコマンド（[ネイティブ `xiryu` と `python3 xiryu-forge/delegate.py`](#ネイティブ-xiryu-と-python3-xiryu-forgedelegatepy) 参照）は Python 3.11+ が必要で、バイナリと同じディレクトリの `share/xiryu` から実行されます。v0.8.1 以前ではリポジトリのチェックアウト（`XIRYU_HOME`）が必要です。`xiryu domain new` で追加した DSFL はこの `share/xiryu/domains` に書き込まれます。`install.sh` と `install.ps1` は更新時にこれを引き継ぎます。mise ではバージョンごとにディレクトリが分かれるため、コピーするか `XIRYU_HOME` にチェックアウトを設定してください。

v0.3.2 以前の分割アーカイブには `install.sh` を使ってください。Linux x86_64 で v0.3.2 に `mise use` を実行すると `xiryu-forge` だけが入り、`mise which xiryu` は失敗しました。短縮名 `mise use xiryu` には後述「配布チャネル」の登録が必要です。

### macOS Gatekeeper（未署名バイナリ）

リリースバイナリは現在 Apple の **コード署名・公証（notarization）を受けていません**（arm64 にはリンカによるアドホック署名のみ）。Gatekeeper が止めるのは `com.apple.quarantine` 属性の付いたファイルだけで、この属性はブラウザや一部の展開ツールが付けます。`mise`・`install.sh`（`curl`）・`aqua` でのダウンロードには通常付かないため、そのまま実行できます。「開発元を検証できないため開けません」と表示された場合は、展開したディレクトリから属性を外すか（例: `xattr -dr com.apple.quarantine ~/Downloads/xiryu-darwin-aarch64`）、「システム設定 → プライバシーとセキュリティ → このまま開く」で一度だけ許可してください。Developer ID 証明書での署名と公証を `release.yml` に組み込むのは今後の対応予定です（Apple Developer の認証情報をリポジトリのシークレットとして用意する必要があります）。それまでは `SHA256SUMS.txt` でダウンロードを検証してください。

### install.sh / install.ps1

macOS 版は Apple Silicon 専用です。ビルド済みのアーカイブを使うには、`uname -m` が `arm64` を返すシェルで `install.sh` を実行してください。

```bash
curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh
```

GitHub Releases から単一アーカイブ `xiryu-<platform>.tar.gz`（`xiryu`・`xiryu-forge`・`xiryu-kernel`・`xiryu-tt`・同梱 `cadical`・Python ソース・エージェント用スキル。v0.3.2 以前のリリースでは CaDiCaL を含まない分割アーカイブ `xiryu-kernels-*` / `xiryu-forge-*`）をダウンロードして SHA-256 検証したうえで `~/.local/share/xiryu` に展開し、`~/.local/bin/xiryu` にラッパを配置します。リポジトリをクローンするのは、ソースからビルドする場合（`--build-from-source`、または配布対象外の環境で `cargo` がある場合）と、アーカイブに Python ソースがない v0.8.1 以前を導入する場合だけです。以前の導入で作られたクローンは、更新時にアーカイブの内容へ置き換わります。`domains/` に追加した DSFL は引き継ぎ、それ以外に編集または追加したファイルがあれば更新を中止します。想定外・不足・リンクのアーカイブ要素や SHA-256 不一致があればインストールを中止します。ネイティブ Windows では `install.ps1 -Prebuilt` が `xiryu-windows-x86_64.zip` を `%LOCALAPPDATA%\xiryu\bin` に同様に展開します。`~/.local/bin` に `PATH` を通せばどこからでも `xiryu --version` 等で実行できます。主なオプション:
* `--install-skill`: AI エージェント用スキルも `~/.agents/skills/xiryu` に配置（`gh skill install CAPHTECH/xiryu xiryu` も利用可能）
* `--build-from-source`: 配布バイナリを使わずローカルの `cargo build --release` でビルド
* `--prefix DIR`: インストール先プレフィックスを変更
* `--uninstall`: ラッパと、`install.sh` が作成したインストール先ディレクトリを削除（そこに追加した DSFL も削除）

### ソースから（クローンして導入／手動ビルド）

```bash
git clone https://github.com/CAPHTECH/xiryu.git
cd xiryu
./install.sh                  # target/release をビルドして ~/.local/bin/xiryu を配置
# または手動ビルドして直接実行:
cd xiryu-kernel && cargo build --release && cd ..
```

`python3 xiryu-forge/delegate.py` は環境変数 `XIRYU_KERNEL` / `XIRYU_TT` を最優先し、未指定時は（`xiryu-forge/delegate.py` があるチェックアウトの）`xiryu-kernel/target/release/` と `xiryu-kernel/target/debug/` のうち新しい実行可能バイナリ（同時刻なら `release` 優先）を自動選択します。どちらも未ビルドの場合は1行の `[xiryu] ERROR` を出して終了コード2で終了します。ネイティブ `xiryu` バイナリは `XIRYU_KERNEL` / `XIRYU_TT`、次に（チェックアウトのビルドでない場合、つまりリリースアーカイブの配置なら）自分と同じディレクトリのカーネル、次にチェックアウト（`XIRYU_HOME`、または `xiryu-forge/delegate.py` を含む、バイナリの最も近い上位ディレクトリ）の `release` / `debug` のうち新しいビルド、次に自分と同じディレクトリのカーネル、最後に `PATH` の順に探します。`xiryu-forge/delegate.py` に委譲するとき、そのチェックアウトにカーネルのビルドがなければ、自分と同じディレクトリのカーネルを `XIRYU_KERNEL` / `XIRYU_TT` として渡します（利用者が設定した値はそのまま）。同じディレクトリの `xiryu-forge` も同様に `XIRYU_FORGE` として渡します。
`python3 xiryu-forge/delegate.py` は Rust フォージを `XIRYU_FORGE`、次に `xiryu-forge-rs/target/release/xiryu-forge` と `xiryu-forge-rs/target/debug/xiryu-forge` のうち新しいほうから探します。フォージを使うコマンド（「必要な環境」を参照）ではフォージは必須なので、見つからない・古い・使えない場合は1行の `[xiryu] ERROR` を出して終了コード2で終了します（純 Python のフォールバックはありません）。
ソースを更新したら、そのたびにビルドし直してください。xiryu は各カーネルに証明書や証明を渡す前に、実行ごとに1回プロトコルを問い合わせます
（`xiryu-kernel --protocol` はちょうど `xiryu-kernel protocol 2`、`xiryu-tt --protocol` はちょうど `xiryu-tt protocol 2` を出力し、終了コード0）。
古いソースからビルドしたバイナリは別の応答をします（パスしか受け付けない旧カーネルは使い方を表示します）。その場合 xiryu は結果を読まずに
`[xiryu] ERROR: kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build` を出して終了コード2で終了します。

---

## ネイティブ `xiryu` と `python3 xiryu-forge/delegate.py`

すべてのコマンドを `xiryu` から実行します。ルートの `xiryu.py` は #137 P11 で廃止しました。`python3 xiryu-forge/delegate.py`（Python 3.11+、標準ライブラリのみ）は **委譲** の行を実行する内部のホストです。`check` では .xry と宣言的 DSFL も扱え、JSON 出力にも対応しています。`meta`、`forge`、`prove`、`refine`、`diff`、`capability`、`ambiguity`、`judgment`、`structure`、`domain init` / `extract` / `sql-extract` / `new` と宣言的 DSFL の受け入れゲート（`domain check <宣言的 DSFL>`）はネイティブバイナリだけで動きます。その検証の中核は Rust の `xiryu-forge` ワーカーで、検証するコマンドはこれを必須とします。
Python 側では、宣言的スキーマの読み込み（`domain list` でのローカルの `domain.toml` の確認を含む）と `.dsl` のコンパイルにもワーカーを使います。
`trace` グループ全体（`trace check`、直列・`--concurrent` の `trace refine`、`trace attest`、`trace --help` とグループの使い方の誤り）は Issue #137 P4b および Issue #457 Step 1–3 からネイティブ Rust で動作します（`trace_refine.py`・`trace_concurrent.py`・`source_attest.py` は `PY_REF_ONLY` のパリティ参照として `xiryu-forge/` に保持）。ネイティブ `xiryu` バイナリ（Rust）は **ネイティブ** の行を自分で実行し、**委譲** の行は `python3 xiryu-forge/delegate.py <同じ引数>` として実行し直して、標準出力・標準エラー・終了コードをそのまま返します（Unix では、子プロセスがシグナル N で終了した場合は `128 + N`）。Python ソースは `XIRYU_HOME`（`install.sh` のラッパが設定）、バイナリと同じディレクトリの `share/xiryu`（リリースアーカイブ）、`xiryu-forge/delegate.py` を含むバイナリの上位ディレクトリの順に、Python は `XIRYU_PYTHON` か `PATH` 上の `python3` / `python`（3.11+）から探します。見つからない場合、委譲のコマンドは 1 行 `[xiryu] ERROR: <command> is not implemented in the native binary and runs through xiryu-forge/delegate.py, which needs ...` を出して終了コード 2 で終わり、`approval_flow` などの Python DSFL 名は `[xiryu] ERROR: unknown domain "approval_flow" (no xiryu checkout found: ...)`（終了コード 2）になります。したがって Python 3.11+ があればリリースアーカイブだけですべての行が動き、なければネイティブの行だけが動きます（v0.8.1 以前はネイティブの行だけ）。ネイティブの行ではネイティブバイナリが基準です。その終了コードと出力は `tests/golden/` のゴールデン（`tests/test_golden.py` が検査。[tests/golden/README.md](tests/golden/README.md) を参照）とネイティブ専用のテストで固定しています。`python3 xiryu-forge/delegate.py` はゴールデンを記録した時点（Phase 1a）でそのコーパスについて同じ終了コードを返しましたが、現在も JSON を含む一部の `check` の出力を両 CLI で比較しています。委譲の行は `xiryu-forge/delegate.py` そのものです。

<!-- cli-coverage:begin -->
| コマンド | ネイティブ `xiryu` | 補足 |
| :--- | :--- | :--- |
| `check` | ネイティブ | `.xry`（`bmc` の任意 `--proof-bundle` 出力とソルバー不要 `--recheck-bundle` を含む）、宣言的 DSFL（`--domain` に組み込みテンプレートまたは `.toml`）、組み込み Tier 2 ネイティブ `VerifiedDomain` の `sql_migration`（`.sqlm`、拡張子自動判別を含む。Issue #425）、および外部 stdio プラグイン（`--frontend-plugin MANIFEST`、`xiryu-frontend/v1`、サンドボックスなし。[docs](docs/frontend-plugin.en.md)） |
| `check --domain <Python DSFL>` | 委譲 | ネイティブ未登録かつ `domain.toml` のない `domains/<name>/`: 同梱の `approval_flow`（`.aflow`）と `domain new` で作った DSFL |
| `check --json` / `check --json-out` | ネイティブ | `.xry` の `xiryu-check/v1` と宣言的 DSFL・ネイティブ `sql_migration`・外部 stdio プラグインの `xiryu-domain-check/v1` を出力（任意の `--evidence` で `xiryu-evidence/v1` を付与、`sql_migration` と Tier 2 プラグインは `surface: "native_verified_domain"`）。Python 製 DSFL は引き続き委譲（[JSON レポート](docs/agent-output.en.md)） |
| `meta` | ネイティブ | `--domain` は宣言的 DSFL と Tier 2 ネイティブ `VerifiedDomain`（`sql_migration`）に対応（`--frontend-plugin` も可）。その他の Python DSFL は終了コード 2 で拒否。既定で `#: x.meta.role: synthetic` を除外（`--include-synthetic` で監査対象に含める）し、`#: x.meta.group` での集約、`#: src:` 表示、`#: x.frontend.origin` の Tier 1 信頼境界開示に対応。[`--obs obs.toml --json-out report.json`](skills/xiryu/references/distinguish.md#classify-meta-survivors) で生存変異を分類する。全探索で差がない場合だけ、指定した観測の範囲で等価と判定する。分類によって監査のスコアと終了コードは変わらない。観測定義とレポートには別々のファイルを指定する。 |
| `forge` | ネイティブ | |
| `prove` | ネイティブ | `--domain` は宣言的 DSFL のみ。Tier 2 ネイティブ `VerifiedDomain` プラグインと `--frontend-plugin` は終了コード 2 で拒否（`xiryu-tt` はドメイン向けに拡張しない） |
| `compose` | ネイティブ | 宣言的 DSFL・Boolean .xry を TOML / JSON で合成。退行の分岐点を確認し、SAFE の場合は `test plan generate --compose MODEL [--depth N] [--max-tuples N] --out DIR` でテストを生成。`--against OLD --observe OWNER` を加えると[新旧で差を再現するプラン](skills/xiryu/references/composition.md#replay-one-difference)を生成。[`--shortest-common`](skills/xiryu/references/composition.md#find-the-shortest-shared-input) で非表示の操作も含めて最短の共通操作列を探索。[`--cover-differences`](skills/xiryu/references/composition.md#cover-multiple-differences) で最初に差が現れる遷移ごとにテストを生成。`test plan summarize DIR OLD_REPORT MODEL_REPORT` で[新旧の照合結果を差分ごとに集約](skills/xiryu/references/composition.md#summarize-paired-replays)。[決済と在庫の例](skills/xiryu/references/composition.md) |
| `diff` | ネイティブ | 宣言的 DSFL の新旧仕様比較（`--domain`）、または同一仕様の新旧 `--old-domain` / `--new-domain` 定義間の到達可能振る舞い比較（`--allow` と DRAT 証明検査に対応） |
| `capability` | ネイティブ | 宣言的 DSFL 単体での操作列到達可能性（`capability`）と条件付き実行可能性（`must_enable`）検査 |
| `ambiguity` | ネイティブ | 単一の有限状態安全モデル（`.xry`・宣言的 DSFL）で同一初期状態・同一外部入力列から観測結果が分かれる実行対を探索（`--max-findings N` で複数の未決分岐を `judgment --from-ambiguity` 向けに一括抽出） |
| `judgment` | ネイティブ | `diff`/`ambiguity` の具体例を人間判断用に提示・保存（`xiryu-judgments/v1`）し、将来の仕様変更での再検査とベースライン改ざん検知（`--baseline`）を実行 |
| `refine` | ネイティブ | `.xry`、宣言的 DSFL、および Tier 2 ネイティブ `sql_migration`（`.sqlm`）。ランキング関数・デッドロック・活性の検査を含む |
| `structure` | ネイティブ | `.xry`、宣言的 DSFL、および Tier 2 ネイティブ `sql_migration`（`.sqlm`）。その他の Python DSFL は終了コード 2: `check --domain NAME --emit-xry` の `.xry` を監査 |
| `trace check` | ネイティブ | トレース照合（Issue #13、`--map` の宣言的 `xiryu-trace-map/v1` ログ射影・射影/カバレッジ統計・未観測/ドリフト検知・`--require-action` を含む）。Issue #137 P4b からネイティブ。`--help` と使い方の誤り（`trace check --bogus`）もネイティブ。`trace --help` と `trace` グループの使い方の誤りも Issue #457 Step 3 からネイティブ |
| `trace refine` | ネイティブ | `obs.toml` 射影・`--domain` 宣言的仕様（直列のみ、1-step DRAT TV）・`--check-properties`（直列のみ）・`--strict-obs`・`--emit-certificate`（`xiryu-kernel` DRAT 検査。カーネル拒否は終了コード `4` `REJECTED` で証明書出力ゼロ）付きの直列トレース詳細化と `--concurrent` 並行線形化可能性検査（`docs/trace-concurrent.en.md`）。Issue #457 Step 1・3 からネイティブ（`trace_refine.py`・`trace_concurrent.py` は `PY_REF_ONLY` パリティ参照として保持） |
| `trace attest` | ネイティブ | `#: src:` × LCOV によるソース実行証跡ゲート（Issue #29 Phase 2。Issue #457 Step 2 からネイティブ、`source_attest.py` は `PY_REF_ONLY` パリティ参照として保持） |
| `conformance` | ネイティブ | 逐次と並行の stdio 適合ドライバと、アクション契約の書き出し（Issue #29 Phase 4、Issue #163。`--domain` は 1-step DRAT 翻訳検証付き） |
| `distinguish` | ネイティブ | `obs.toml` 下で 2 つの決定論的モデルや `#4` `meta` 変異を観測で区別する最短入力列を生成し、`#29` stdio で再生（Issue #163）。訪問状態数が上限に達しても、現在の深さで実行対象の操作をすべて確認してから識別入力列を返す。 |
| `guard` | ネイティブ | 組み込み・カスタムの `config_policy` パック（Compose、Kubernetes、Terraform）および `sql_migration` パック（`postgres`、`mysql`、カスタム `extractor = "sql_migration"`）。Python 不要で JSON、SARIF、免除、1-step DRAT 翻訳検証に対応。[guard](docs/guard.en.md) を参照。 |
| `contract` | ネイティブ | PR 契約ゲート（`contract check [--allow-exec] [PATH]`）: `xiryu-contract.toml`（`xiryu-contract/v1`）を読み、仕様健全性（`check --evidence` と任意の `capability` / `structure`）・変更ドリフト（`--base-ref` 指定時の `diff` + `judgment --baseline`）・`trace check --map`・任意の Grounding 検査（`[contract.meta]`、`--allow-exec` 必須かつ非サンドボックスの `[contract.conformance]`、`[contract.extracted_source]`）を束ねて実行し、`xiryu-contract-report/v1` と `xiryu-contract-evidence/v1` の各契約に `grounding` を付与し、SARIF 2.1.0・Markdown を出力。[契約ゲート](skills/xiryu/references/contract-gate.md) を参照。 |
| `domain list` | ネイティブ | 組み込みテンプレートと宣言的 `domains/*/domain.toml` |
| `domain list` (checkout has Python DSFLs) | 委譲 | Python DSFL のゲート状態を表示するため。Python が見つからなければネイティブで一覧 |
| `domain check` | ネイティブ | 宣言的 DSFL |
| `domain check <Python DSFL>` | 委譲 | 例: `domain check sql_migration` |
| `domain verify` | ネイティブ | 宣言的 DSFL |
| `domain verify <Python DSFL>` | 委譲 | |
| `domain new --declarative` | ネイティブ | |
| `domain new` (Python DSFL) | 委譲 | 2 回の LLM 呼び出しと `domains/<name>/` への書き出しはネイティブ、受け入れゲート（`domain check <name>`）は `xiryu-forge/delegate.py` 経由 |
| `domain init` | ネイティブ | |
| `domain extract` | ネイティブ | Compose / Kubernetes / Terraform |
| `domain sql-extract` | ネイティブ | `.sqlm` を出力。その検査（`check --domain sql_migration` や `check file.sqlm`）も Tier 2 `VerifiedDomain` としてネイティブで実行 |
| `test <plan, triage, diagnose>` | ネイティブ | （任意・探索/研究用）計画の生成・比較・補充・縮小、PBT の反例収集、要求の不足の診断。ドライバーの実行にも Python は不要 |
| `test` | 委譲 | （任意・探索/研究用）`source`・`mutate`（実装解析、実装の変異テスト。Python 3.11 以上が必要）。モデル・計画・再生はネイティブのバイナリを呼ぶ。`rank`（観測の順位付け）はソース解析だけ `test source` に委譲し、それ以外はネイティブ。Python がなければ終了 2 |
<!-- cli-coverage:end -->

ネイティブ CLI の `xiryu --help` は Standard workflow・Single-model & advanced・Exploratory & helpers の 3 グループで表示します（互換性のため先頭の `{...}` usage 行は維持）。また `xiryu check --audit`（スキーマ `xiryu-audit/v1`）で 1 回のパース・検証結果を `check`・`capability`・`ambiguity`・`structure` で共有します（1-step DRAT TV は宣言的・Tier 2・プラグインモデル対象で core `.xry` には適用されません。`meta` はメモリ上の主ソースの変異クローンを再パースし、include やスキーマはディスクから再解決する場合があります。オプトイン: `--audit-req`、`--audit-observe` と必須の `--audit-input-actions`［未指定アクションはアクション index 基準で `internal` と推論し `scope` と `action_partition` に明示］、`--audit-structure`、`--audit-meta`、`--audit-strict`。未指定段は `NOT_REQUESTED`、`check` 失敗後は `SKIPPED` として明示し、`NO_DIVERGENCE` は探索ホライズン内に限定されます）。

ネイティブ CLI から `xiryu-forge/delegate.py` へ到達する委譲範囲は限定されています（`xiryu-forge-rs/src/audit_spec.rs` の `DELEGATION_DEBT_INVENTORY` は #457 完了状態へ更新済み）: `test source`・`mutate` と `test rank` のソース解析、カスタム Python DSFL（`--domain <Python DSFL>`）です。これとは別に `xiryu-forge/delegate.py` はパリティテスト用の参照 `guard`（ネイティブ CLI からは呼び出しません）と、#457 Step 1–3 の `PY_REF_ONLY` パリティ参照（`trace_refine.py`・`trace_concurrent.py`・`source_attest.py`）を保持しています。`trace` グループ全体（`trace check`、`trace refine`［直列・`--concurrent`］、`trace attest`、`trace --help`）と設定ファイル・SQL 両方の `guard` パックはネイティブで動きます（#137, #375, #457）。Python DSFL のゲート実行、キャッシュ検証、決定性プローブも Python で維持します（#54）。独立したコマンドの `refine` と `structure` は .xry と宣言的 DSFL をネイティブで処理します（#53）。

Issue #425 以降、`sql_migration`（`.sqlm`）は `check`・`meta`・`refine`・`diff`・`structure`・`capability`・`ambiguity`・`conformance` の 8 コマンドで組み込み Tier 2 ネイティブ `VerifiedDomain` として登録されており、Python なしで動きます（分離された Path A `sql_migration::translator` と Path B `sql_migration::reference` の直接 1-step DRAT TV、`native_domain+tv(+explore)` 保証、`unmodeled` での相関誤読リスク開示。`prove --domain sql_migration` は終了コード 2 で拒否）。`domain check sql_migration` と `domain verify sql_migration` は引き続き Python DSFL 受け入れゲート（`domains/sql_migration/`）に委譲します。`xiryu guard postgres|mysql`（およびカスタム `sql_migration` パック）も引き続き Rust ネイティブ実装（`xiryu-forge-rs/src/sql_migration/`）で動きます（`xiryu-forge/delegate.py` はパリティテスト用の Python 参照 `guard` を保持しています）。`tests/test_cli_coverage.py` がこの表を両 CLI と照合します: ネイティブ `--help`（と `xiryu trace --help`）のサブコマンド、各行についてネイティブバイナリが本当に自分で実行するか `xiryu-forge/delegate.py` に渡すか（引数と終了コードを記録するスタブ `xiryu-forge/delegate.py` を使用）、`xiryu-forge/delegate.py --help` のサブコマンドが委譲の行から渡されるものとちょうど一致すること、チェックアウトがないときの終了コード 2 のメッセージ。

両 CLI で、`--auto-steps` は次の引数が整数のときだけそれを `MAX` とします（`check --auto-steps spec.dsl` は `--auto-steps 32 spec.dsl` の意味）。ネイティブの行の `--help` は、チェックアウトの有無にかかわらず使い方を表示して終了コード 0 で終わります。ネイティブバイナリのヘルプ判定は、argparse（Python 3.12 以降）の次の規則に従います（ネイティブで解析するすべてのコマンドについて、両 CLI がまだそのコマンドを持っていた時点の argparse から固定した `tests/golden/help_detection.json` で検査）。`-h`・`--help`・`--help` の一意な省略形（`--he`）・短いオプションの連結の中の `-h`（`-hx`・`-vh`）は使い方を表示し、`--help=x` はエラー（終了コード 2）、`--` の後ろの `--help` は位置引数です。同じ行でそれより前に argparse のエラー（オプションの値の誤り・値の欠落・あいまいな省略形）があれば、そちらが優先されます。

ネイティブバイナリはヘルプの判定時に、Python 3.12 と同じく整数・浮動小数点数のオプションで Unicode 15.0 の十進数字を認識します（例 `meta --depth ٢ -h`）。ネイティブで解析するサブコマンドの前に未知のオプションがあっても、ヘルプは表示できます。たとえば `--bogus domain init out.toml -h` は `domain init` のヘルプを表示して終了コード 0 で終わります。`-h` を外すと終了コードは 2 になります。どちらの場合も `out.toml` は作成されません。サブコマンドの前の `--` は親コマンドのオプション解析だけを終了します。`-- check -h` は `check` のヘルプを表示し、`check -- -h` は `-h` をファイル名として扱います。

通常の実行には ASCII 数字を使い、長いオプション名は省略せずに書いてください。ネイティブバイナリは `--dom` などの省略形を受け付けません。`--domain NAME`（パスでない名前）は、カレントディレクトリに `NAME` というファイルやディレクトリがあっても `domains/NAME/` か組み込みテンプレート `NAME` を指します（手元のスキーマを使うには `./NAME` か `.toml` のパスを書きます）。

## 終了コード

状態行（`[xiryu] Result: ...`）も読んでください。状態ごとの詳細は [結果と終了コード](#結果と終了コード)。

<!-- exit-codes:begin -->
| コマンド | 0 | 1 | 2 | 3 | 4 | 5 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `check`, `forge`, `check --domain`, `domain verify` | `VERIFIED` | `VIOLATION` | `SPEC ERROR` / `ERROR`（`DOMAIN MISMATCH` を含む） | `INCONCLUSIVE` / `VACUOUS` | `REJECTED` | |
| `meta` | ベースが `VERIFIED` で、検査を実行し、失敗条件に該当しない | 未許可の `SURVIVED`、検査対象なし、`--strict` での指摘など | `SPEC ERROR` / `ERROR`（`--domain` に Python DSFL を渡した場合を含む） | ベースが `INCONCLUSIVE` / `VACUOUS`（`--domain` / `--frontend-plugin`） | ベースが `REJECTED`（`--domain` / `--frontend-plugin`） | |
| `prove` | `VERIFIED` | `REJECTED` | `ERROR` | | | |
| `structure` | `PASS` | `FAIL` | `SPEC ERROR` / `ERROR` | `VACUOUS` | `REJECTED` | |
| `compose` | `SAFE` / `MATCH` | `VIOLATION` / `BLOCKED` / `CHANGED` | `ERROR` | `INCOMPLETE` | | |
| `diff` | `MATCH` / `ALLOWED` | `REMOVED` / `ADDED` / `CHANGED` / `OLD_ONLY_ACCEPTED` / `NEW_ONLY_ACCEPTED` | `SPEC ERROR` / `ERROR` / `BOTH_REJECTED` / `TV_FAILED` / `INCOMPARABLE` | `INCOMPLETE` | `REJECTED` | |
| `capability` | `SATISFIED` | `UNSATISFIED` | `SPEC ERROR` / `ERROR` | `UNREACHABLE` / `INCOMPLETE` | `REJECTED` | |
| `ambiguity` | `NO_DIVERGENCE` | `DIVERGENT`（人間判断の材料であり自動欠陥ではない） | `SPEC ERROR` / `ERROR`（`DOMAIN MISMATCH` を含む） | `UNEXECUTABLE` / `INCOMPLETE` | | |
| `judgment` | `SATISFIED` / `RECORDED` / `PRESENTED` | `COLLISION` / `CONTRADICTORY` / `TAMPERED` | `SPEC ERROR` / `ERROR`（`DOMAIN MISMATCH` を含む） | `UNDECIDED` / `UNREACHABLE` / `INCOMPLETE` | `REJECTED` | |
| `refine` | `REFINES` | `REFINEMENT VIOLATION` | `SPEC ERROR` / `ERROR` | | `REJECTED` | |
| `trace check` | `CONFORMS` | `PROPERTY_VIOLATED` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | | | `INVALID_TRACE` |
| `trace refine` | `CONFORMS` | `REFINEMENT_VIOLATED` / `PROPERTY_VIOLATED` / `NON_LINEARIZABLE` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | `COVERAGE_INSUFFICIENT` | `REJECTED` | `INVALID_TRACE` |
| `trace attest` | `ATTESTED` | `REFINEMENT_VIOLATED` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | | `UNATTESTED_SOURCE_EXECUTION` | `INVALID_TRACE` |
| `conformance` | `CONFORMS`（`--export-contracts`: 書き出し完了） | `CONFORMANCE_VIOLATED` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | `COVERAGE_INSUFFICIENT` / `INCOMPLETE` | | `INVALID_TRACE` |
| `distinguish` | `DISTINGUISHED` / `MUTANTS_LISTED` | `REPLAY_MISMATCH` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | `NO_DIFFERENCE` / `INCOMPLETE` | | `INVALID_TRACE` |
| `guard` | `PASS`（全検査が `VERIFIED`、または有効な waiver が付いた `VIOLATION`） | `FAIL`（`VIOLATION`、`WAIVER EXPIRED`） | `ERROR` / `SPEC ERROR` / `DOMAIN MISMATCH`（抽出・パック・waiver ファイルのエラーを含む） | `INCONCLUSIVE` / `VACUOUS` | `REJECTED` | |
| `contract` | `PASS`（全契約の全検査が合格） | `FAIL` | `ERROR`（無効なマニフェスト、ファイル・`--base-ref` 欠落、Python DSFL、出力先衝突を含む） | `INCONCLUSIVE` | `REJECTED` | `INVALID_TRACE` |
| `domain check`, `domain new` | ゲート合格 | ゲート不合格 | エラー | | | |
| `domain list`, `domain init`, `domain extract`, `domain sql-extract` | 完了 | | エラー | | | |
| `test` | 生成・検査完了 | 要求不成立・実装違反 | `ERROR` | 要レビュー・未完了 | | `INVALID_TRACE` |
<!-- exit-codes:end -->

`trace check --expect-violation` は 0 と 1 を入れ替えます（`INVALID_TRACE` は 5 のまま）。コマンドライン引数の誤りはどのコマンドでも終了コード 2 です。ネイティブの `xiryu` と `xiryu-forge` はメモリ上限で止まり、異常終了しません。確保したヒープが `XIRYU_MAX_MEMORY_MB` MiB（既定 4096、`0` で上限なし）を超える確保は、`[xiryu] ERROR: memory limit of 4096 MiB exceeded; no verdict` を出して終了コード 2 で終わります（上限より手前でシステムが確保を拒んだ場合は `[xiryu] ERROR: out of memory (system allocator refused N bytes); no verdict`）。カーネルと `xiryu-tt` には上限をかけません。各コマンドは出力全体（トレース、スコープ行、`--json-out` のレポート）を組み立ててから結果を書くので、上限に達した仕様の判定は出ません。1 回の `check` に複数の仕様を渡した場合は、仕様ごとの SPEC ERROR と同じく、上限に達した仕様より前の仕様の結果は標準出力に残り、上限に達した仕様は `=== spec ===` の見出しだけになります（`Summary` は出ません）。直接起動したソルバーのプロセス（CaDiCaL、`xiryu-kernel`、`xiryu-tt`）は終了させます。それらが起動したプロセス（例: `XIRYU_CADICAL` に指定したラッパースクリプトの先のプロセス）と、起動から登録までの一瞬にあるソルバーは対象外です。一時ディレクトリは一時ディレクトリ内に残ります。正当に大きな仕様では値を上げてください。多くの場合はそれより先に、[docs/dsl-reference.en.md](docs/dsl-reference.en.md) の構文解析時の上限で `SPEC ERROR` になります。Unix では、ネイティブバイナリは、委譲した `xiryu-forge/delegate.py` がシグナル N で終了した場合に終了コード `128 + N` を返します。ネイティブプロセスに送られた SIGTERM・SIGINT・SIGHUP はその子プロセスに転送され、ネイティブプロセスも同じシグナルで終了するので、`kill -TERM <ネイティブの PID>` はシェル上で 143 になり、`xiryu-forge/delegate.py` は残りません。

SIGHUP・SIGINT・SIGTERM（Windows では Ctrl-C と Ctrl-Break）を受けると、ネイティブバイナリは自分が起動したもの（CaDiCaL、カーネル、LLM のコマンド、検査対象の実装、Python）を終わらせ、一時ディレクトリを消してから終了します。長い探索も約1秒で止まります。Unix では、LLM のコマンドには先に同じシグナルを送り、それが起動したものを片付けるために 0.5 秒待ちます。LLM のコマンドやソルバーのラッパーがさらに起動したプログラムは、それ以外の方法では終わらせません。強制終了では後始末ができません。`kill -9` の後は起動したプログラムが動き続け、一時ディレクトリはどの OS でも残ります。Windows ではネイティブバイナリが Job Object（閉じると終了させる設定）の中で動くので、`taskkill /F` の後も起動したものは終わります。ただしこれはベストエフォートです。Job Object を設定できない場合（例: それを許さない Job の中で動いている）は残ることがあります。

## CI ガード: `xiryu guard` と GitHub Action

`xiryu guard <pack> [target ...]` は、抽出 → 既定ポリシー → 検査を 1 回で実行します。パックはデータだけの `.toml`
（同梱: `k8s`、`k8s_rbac`、`compose`、`openapi`、`aws_iam`、`terraform`、`postgres`、`mysql`）で、同梱の 2 つの抽出器のどちらかと検査の一覧を選びます。
コマンドは実行できません。ほかの抽出器はパイプ経由だけです（`terraform show -json plan.out | xiryu guard --from-stdin terraform`）。
waiver には対象・検査・理由が必要で（期限切れは失敗、`--strict` ですべての waiver を表示し監査ログに残す）、`--sarif` は
SARIF 2.1.0 を書き出し、[`action.yml`](action.yml) で GitHub Actions から使えます（action はコミット SHA で固定してください）。
詳細・制限・終了コード: [docs/guard.en.md](docs/guard.en.md)、実在リポジトリでの結果: [docs/guard-corpus.md](docs/guard-corpus.md)。

---

## 名前の由来

安曇野の泉小太郎伝説に登場する **犀龍** に由来します。犀龍は小太郎の母の龍で、小太郎とともに山を破って湖の水を落とし、安曇野の平地を開いたと伝えられます。犀川の名はこの犀龍に由来するとよく言われますが、ほかの説もあります。たとえば、山を拆（さ）いて流れた「拆川（さきがわ）」が「さいがわ」に転じたという説です。伝説の犀龍は1匹の龍ですが、xiryu では名前の2文字を、2つの層に見立てています。
* **犀（`xiryu-kernel` & `xiryu-tt`）:** 外部依存のない Rust 製の検証カーネル（TCB）です。行数の上限は `xiryu-kernel/src/main.rs` が493行、`xiryu-kernel/src/bin/xiryu-tt.rs` が971行です。コメント、空行、単体テストを含め、Kani 専用の部分は別に集計します。形式的に検査しているのはどちらのカーネルも一部だけです。`xiryu-tt` については、アルゴリズムの Lean モデルの健全性と、そのモデルの無矛盾性を証明しています。モデルと Rust のコードの対応は形式化されていません（[xiryu 自身の検証](#xiryu-自身の検証chain-of-trust) を参照）。
* **龍（`xiryu-forge`）:** 要件定義やドメイン仕様を**5つの言語サーフェス**で扱い、CNF/DRAT 検証義務や依存型の証明項へ変換する信頼しないフロントエンド層です。
  1. **Core `.xry`:** 状態遷移系の狭い腰（Narrow-Waist IR）であり、直接記述できる仕様言語（`bmc` / `induction` / `ltl` / `ltl_complete`）。
  2. **宣言的 DSFL（`.toml` + `.dsl`）:** **標準推奨**の高水準ドメイン層（`workflow`, `state_machine`, `protocol`, `security_protocol`, `cluster`, `config_policy`, `db_migration`、および単一 `.toml` による独自定義）。`xiryu-decl-ir` の解析結果を `xiryu-decl-xry` と `xiryu-decl-semantics` が独立に変換し、1 ステップ DRAT 翻訳検証と明示探索で照合します（`[features] sequences = true` による名前付き `sequence` ブロックとステップ名 `enum` PC、`examples/declarative/sequence_flow.toml`、および `xiryu domain check db_migration` / `cluster` で検証済みの `[steps.*]` 多段ステップ展開マクロに対応）。
  3. **カスタム Python DSFL（`domain_engine.py`、同梱 `domains/approval_flow/`・`domains/sql_migration/`）:** `.toml` に収まらない自由構文（`.aflow` 権限・職務分掌ワークフローや、`domain sql-extract` で実 SQL `migrations/*.sql` から抽出可能な無停止 DB マイグレーション言語 `.sqlm`）向けの**基準実装／エスケープハッチ**。独立実装の `reference.py`（`evaluate()` + `semantics()`）と 1 ステップ DRAT 翻訳検証で保護します（通常の業務フローには Python 不要の宣言的 `workflow` / `.toml` DSFL を推奨）。
  4. **安全性詳細化（`map.txt` / `refine`）:** 2 つの `.xry` または宣言的 `.dsl`（`--domain` / `--design-domain` / `--req-domain`）間のスタッタリング模倣検査を DRAT + `xiryu-kernel` で証明します。
  5. **依存型 `.xrytt`（`prove`）:** 無界の $\forall n \in \mathbb{N}$ 帰納法による単体証明（`examples/tt_universal/universal_invariants.xrytt`）に加え、ブール式・有界 `Nat` 算術・宣言的マクロ法則の同値／含意証明を自動合成して `xiryu-tt` で機械検証するブリッジ（`prove --equiv` / `--implies [--nat-var NAME=LO..HI ...] [--domain ...]`、`xiryu-forge-rs/src/tt_bridge.rs`、`examples/poc_tt_bridge/macro_laws.xrytt`）を備えます。

生成と検証を分離する（**de Bruijn 基準** を AI に適用する）ことで、信頼できない AI の出力から数学的な確実性を引き出します。

---

## 対応している形式手法（v0.3）

| 機能 | エンジン | できること |
| :--- | :--- | :--- |
| **静的制約検証** | `xiryu-kernel` (DRAT) | RBAC権限ルール、ビジネスルールの矛盾・禁止状態検証 |
| **有界モデル検査（BMC）** | `xiryu-kernel` (DRAT) | 状態遷移・業務フローの $K$ ステップ以内のバグ探索（深さ $0..K$ をすべて検査）・最短の深さの反例トレース出力 |
| **k-帰納法（k-Induction）** | `xiryu-kernel` (DRAT) | 初期状態から**無限ステップ先まで**の安全性証明（`enum`・有界 `int` の算術 `+`/`-` と比較 `<`/`<=`/`>`/`>=`/`==`/`!=` 対応）。帰納ステップが失敗した場合は証明とも違反ともせず `INCONCLUSIVE` と報告 |
| **線形時相論理（LTL）** | `xiryu-kernel` (DRAT) | 公平性（`fair`, `weak_fair`, `strong_fair`）付きの有界・**無界**活性検証（`eventually`, `always_eventually`）。`mode ltl` は遷移 $N$ 回以内の公平 Lasso を探索し、`mode ltl_complete` は直積グラフの単純パス完全性検査を DRAT 証明付きで行い無界の活性を証明する（`--auto-steps` で自動増加可） |
| **アクションと複数ファイル分割** | `xiryu-forge` (Tseitin CNF) | 一般のブール式（`and`, `or`, `not`, `->`, `<->`, `()`, `true`, `false`）、`var ==/!= var`・`enum ==/!= enum`、有界整数算術・比較（範囲外定数との直接比較は両辺対称で `SPEC ERROR`）、`rule`/`assume`、`forbid`/`invariant`、`unchanged(...)` と正のトップレベル連言の `havoc(...)`、自動フレーム条件付きの `action name: guard => effect`、有限の `map`/`set`/`rel`（単一・多引数セル `m[k]` / `r[k1,k2]`、読み取り専用の記号的添字 `m[x]` / `r[x,y]`、map 全体の `m ==/!= n`、単一・複数引数の添字付き action `action a(k1 in m1, ...)` と束縛変数比較 `u ==/!= v`、明示的な添字付き公平性 `a(k)` / `some a` / `each a`、量化子 `forall` / `exists` / `count(k in m: ...) <op> c`。`check` / `trace check` / `meta` / `structure` / `refine` / `conformance` / `trace refine`〔map 全体射影 `object(...)` 対応〕 / `trace attest` で利用可）、行末 `#` コメント（`include` 行では直前の空白が必須）、`include` によるモデル共有と複数 `.xry` の一括 `check` |
| **メタ検証（Mutation Testing）** | `xiryu-forge-rs/src/xry_meta.rs` & `decl_meta.rs` | `.xry`（`rule`/`assume`/`trans`/`action`/公平性の欠損）および宣言的 `.dsl`（`meta --domain`: 到達可能性検査＋ガード・条件節・`apply` 効果・抽出設定のミューテーション、`# meta:allow-redundant` 対応）で検証の甘さや死んだ分岐を検知 |
| **数理的構造監査（Structural Auditor）** | `xiryu-forge-rs/src/cli/structure_audit.rs` + `xiryu-kernel` | 6 つの数理的構造特性を DRAT 証明付きで監査（`structure [--domain D] [--strict]`）: 1 状態ガード分割網羅性 `coverage`＋到達可能デッドロック検出（`--terminal`）、3 状態アクション内決定性 `determinism`＋対ごとの `DISJOINT`/`CONFLUENT OVERLAP`/`CONFLICT`、3 状態半束べき等性 `idempotence`（`stutter: {action}({action}(s)) == {action}(s)` vs `dedup-guarded` vs `mixed`）、5 状態 DRAT ダイヤモンド可換性 `commutativity`（`COMMUTES (diamond + universal enablement, DRAT-certified)`、`COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, DRAT-certified)`、または `COMMUTES (DRAT diamond + reachable enablement)` vs 静的 `assume`/`rule` 充足状態全体〔到達不能状態を含む〕の順序依存有効化や BFS 打ち切り時の `DIAMOND-SAFE` vs `NON-COMMUTATIVE`）、非再帰 Tarjan `scc` と終端／非初期吸収 `TRAP SCC` 検出（`--max-states`）、および 1 ステップ帰納的 DRAT 保存量・単調性・対称性検証（`--conserve`, `--monotone`, `--symmetry`） |
| **安全性詳細化（Refinement）** | `xiryu-forge-rs/src/cli/refine_cmd.rs` + `xiryu-kernel` | `.xry` 同士・宣言的 `.dsl` 同士・混在仕様（`refine [--domain D] [--design-domain D1] [--req-domain D2]`）のスタッタリング安全性詳細化を、1 ステップ DRAT 翻訳検証＋DRAT 証明で検査 |
| **依存型による定理証明 & 証明ブリッジ** | `xiryu-tt` + `xiryu-forge-rs/src/tt_bridge.rs` | `NatRec` / `EqRec` による無界 $\forall n \in \mathbb{N}$ の帰納的証明（`examples/tt_universal/universal_invariants.xrytt`）に加え、`prove --equiv` / `--implies [--nat-var NAME=LO..HI ...] [--domain D] [--name N] [-o OUT.xrytt]` で命題ブール式・明示的 `LO <= x <= HI` 範囲前提付き有界 `Nat` 算術（`0 <= LO <= HI <= 16`、$2^b \cdot \prod (hi_i - lo_i + 1) \le 256$、整数リテラル `0..64`、`+`、`*`、比較 `==`/`!=`/`<`/`<=`/`>`/`>=`、`type = "int"` マクロ引数、`Bool`/`Nat` の厳格な 2 ソート分離、`Nat` 減算 `-` はゼロ切り捨て不整合を防ぐため `exit 2` で拒否、`B_all` で `le_nat x HI`〔`LO > 0` のときは `le_nat LO x` も〕を前提とした `(Pi ... (Eq Nat (App bimp B_all ...) (Succ Zero)))` を `Nat` をクランプせず `NatRec` で証明し、標準出力に `Assumed Nat bounds (theorem premise): ...` を明示）・代数的マクロ法則を合成し `xiryu-tt` で検証（`examples/poc_tt_bridge/macro_laws.xrytt`） |
| **宣言的 DSFL（`.toml`、標準推奨）** | `xiryu-forge-rs/crates/xiryu-decl-*` + `declarative_templates/` | **標準推奨**の単一 TOML ドメイン言語（`workflow`, `state_machine`, `protocol`, `cluster`, `config_policy`, `db_migration`、Python 不要）。α リネーム付き `[exprs.*]`/`[effects.*]`/`[properties.*]` マクロ、有界 `pool`、FIFO `queue`、欠落/重複対応 `bag`、`bmc`/`induction`/`ltl`/`ltl_complete`、1 ステップ DRAT 翻訳検証＋明示探索照合、および段階的 3 層 CIDR 公開判定（IPv4 の内部／非ユニキャスト 9 ブロックと IPv6 の 5 ブロックを除外し、RFC 5737 TEST-NET 等の文書用ブロックは外部 IP として計上。Terraform `for_each` ブラケットキー〔ドット入り `x["a.b"]` を含む〕を括弧認識で解析し、`after_unknown` な `vpc_security_group_ids` / SG / NSG 属性は全参照が追跡対象リソースを指すとき `configuration` 参照から解決、非対象／非リソース参照 `local.*`/`var.*`/`data.*`/`module.<m>.<output>`/`count.*`/`each.*` が混在する場合は `exit 2` でフェイルクローズ。`aws_*` 走査では明示的にアタッチされた SG を収集し〔`after_unknown` でない省略 `vpc_security_group_ids` から DB 側の暗黙 VPC `default` SG 結合は合成しない〕、`aws_memorydb_cluster` を含む対象 DB／データストア〔単体ルールの対象 DB ポート集合 `5432, 3306, 1433, 1521, 27017, 6379, 9042, 9200, 11211, 5984, 26257`、DB アタッチ時は安全側過大近似としてポート非依存で結合〕および計算／LB／ブローカー／ENI リソースにアタッチされた `aws_security_group`/`aws_default_security_group`〔ID・参照式・一意な SG `name` 解決対応〕の CIDR 和集合を全 3 層へ単調伝播: `public_db_exposed` → `has_public_ingress`, `broad_public_db_exposed` → `has_broad_public_ingress`, `external_db_exposed`。GCP `google_compute_firewall` は VPC `network` 名と `self_link` URL を正規化照合し、`source_ranges`/`source_tags`/`source_service_accounts` をすべて欠く `INGRESS` 許可ルールを `exit 2` で拒否。Azure NSG は `(resource_group_name, name)` で識別し、高優先度 `Deny` 遮蔽をモデル化せず個別サブネット／NIC の `Allow` ルールを安全側評価。不透明な AWS `prefix_list_id(s)`、未知・未解決・曖昧なアタッチ SG や単一対象 SG ルール／ENI アタッチ参照、重複・未解決・曖昧な Azure NSG 参照、未モデル化 Azure サービスタグは `exit 2` でフェイルクローズ）対応の Compose / Kubernetes（20 Kind 許可リスト＋`apiVersion` 検証付き `--ignore-kind`）/ Terraform 抽出 CLI（`xiryu domain extract`）に対応 |
| **カスタム Python DSFL & SQL マイグレーション検証** | `domain_engine.py` + `domains/<name>/` + Rust forge の `src/sql_extract/`（`sql_extract.py` は薄いラッパー） | 自由構文向け**基準実装／エスケープハッチ**（同梱 `domains/approval_flow/` `.aflow` および無停止 DB マイグレーション検証言語 `domains/sql_migration/` `.sqlm`＋PostgreSQL/MySQL の `migrations/*.sql` と `releases.toml`/`.json` を `.sqlm` へフェイルクローズ変換する `xiryu domain sql-extract`〔`ALTER TABLE` 内の `SERIAL`/`GENERATED`/非定数 `DEFAULT`/インライン `UNIQUE`/`PRIMARY KEY`、MySQL の `ADD CHECK` と `ADD FOREIGN KEY ... LOCK=NONE`、型変更、PG 同一トランザクション／同一文内の `NOT VALID`+`VALIDATE`/`CREATE INDEX`、空白なし MySQL `--` 等を拒否。`-- xiryu:` デプロイプラグマ、`releases` の `reads`/`writes` プロファイル、`BEGIN...COMMIT` 外の単文オートコミット仮定は信頼境界〕、いずれも `horizon` ステップまでの有界 BMC）。差分テスト（固定＋毎回新規シード）と `faults.py` 故障注入ゲート、独立実装 `reference.py`、仕様ごとの 1 ステップ DRAT 翻訳検証（`domain_tv.py`）、および `structure --domain` 構造・Tarjan SCC 監査（`domain check`＋1 ステップ DRAT TV＋`reference` 構文・意味検証でゲートし、`reference.evaluate()` の明示 BFS 探索は省略）に対応 |

---

## その他の例

チェックアウトから、ネイティブ `xiryu`（導入したもの、または `xiryu-forge-rs/target/release/xiryu`）で実行します。[上の表](#ネイティブ-xiryu-と-python3-xiryu-forgedelegatepy)の委譲の行は `xiryu-forge/delegate.py` 経由で実行されます（mise で導入した場合など、バイナリがチェックアウトの中にないときは `XIRYU_HOME` にチェックアウトを設定してください）。`python3 xiryu-forge/delegate.py` で動くのはその委譲の行だけです。

```bash
# 静的RBAC検証                  -> VERIFIED, Detail: VERIFIED UP TO 0 STEPS (BMC), 終了コード 0
xiryu check examples/poc_rbac/policy.xry

# 業務フローの有界モデル検査 (BMC) -> VERIFIED, Detail: VERIFIED UP TO 3 STEPS (BMC), 終了コード 0
xiryu check examples/poc_approval/approval.xry

# リトライ上限の無限ステップ安全証明 (k-Induction) -> VERIFIED, Detail: INFINITE-STEP VERIFIED (k-Induction), 終了コード 0
xiryu check examples/poc_retry/retry_limit.xry

# 時相論理 (LTL) によるライブロック検出（意図的にバグを含む仕様） -> VIOLATION と Lasso 型トレース, 終了コード 1
xiryu check examples/poc_ltl/liveness_approval.xry

# Peterson の相互排除安全性 & 無飢餓性（peterson_model.xry を include で共有して一括検査）
xiryu check examples/poc_peterson/peterson_safety.xry examples/poc_peterson/peterson_liveness.xry

# INCONCLUSIVE / VACUOUS (fair_run) 時に steps を上限（既定 32）まで自動増加
xiryu check examples/poc_peterson/peterson_liveness.xry --auto-steps

# メタ検証（ルール欠損ミューテーションテスト; --depth N で induction の深い反例も探索）
xiryu meta --depth 6 examples/poc_approval/approval.xry

# 依存型カーネルによる定理証明（無界 ∀n ∈ ℕ 帰納的証明＋ブール式・有界 Nat・マクロ法則の証明ブリッジ） -> VERIFIED (ALL THEOREMS QED), 終了コード 0
# （`prove --domain` は展開後マクロの自由ブール識別子を独立な命題ブール原子として扱い代数的マクロ恒等式を証明。排他的 one-hot な `state_machine` 状態制約は `check --domain` で検証）
xiryu prove examples/poc_theorem/add_zero.xrytt
xiryu prove examples/tt_universal/universal_invariants.xrytt
xiryu prove examples/poc_tt_bridge/macro_laws.xrytt
xiryu prove --equiv "require_before(paid, approved)" "not paid or approved" --domain workflow --name req_before_law
xiryu prove --implies "2 * q1 > n and 2 * q2 > n" "q1 + q2 > n" --nat-var n=1..5 --nat-var q1=0..5 --nat-var q2=0..5 --name quorum_overlap

# 数理的構造監査（DRAT 証明付きの網羅性・決定性・べき等性・可換性・Tarjan SCC・保存量／単調性／対称性。宣言的 .toml DSFL。Python DSFL は `check --emit-xry` が書く .xry で監査）
xiryu structure --domain protocol --conserve "stock + reserved + sold" examples/api/idempotent_saga_safe.dsl
xiryu structure --domain db_migration examples/db/expand_contract_safe.dsl
xiryu check --domain sql_migration --emit-xry safe.xry examples/db/expand_contract_safe.sqlm && xiryu structure --monotone mig_pc safe.xry

# 安全性の詳細化検査（.xry 同士、または --domain / --design-domain / --req-domain による宣言的 .dsl 対応）
xiryu refine examples/refine/design.xry examples/refine/requirements.xry examples/refine/map.txt
xiryu refine --design-domain workflow --req-domain state_machine examples/api/payment_v2_design.dsl examples/api/payment_v1_req.dsl examples/api/payment_v1_v2_map.txt

# 自然言語の要件定義書(.md)から .xry を自動生成して検証（実際の LLM を呼ぶ。終了コードは check と同じ）
xiryu forge examples/poc_approval/requirements.md -o out.xry --llm-cmd "claude -p"

# 宣言的 DSFL（標準推奨: .toml 1 ファイル・Python 不要・bmc/induction/ltl/ltl_complete 全対応）
xiryu domain init ./my_flow.toml --template workflow
xiryu domain check examples/declarative/peterson_dsl.toml
xiryu check --domain examples/declarative/peterson_dsl.toml --auto-steps 20 examples/declarative/peterson_liveness.dsl
xiryu domain check cluster && xiryu domain check config_policy && xiryu domain check db_migration
xiryu check --domain cluster examples/infra/rolling_deploy_safe.dsl examples/infra/outbox_network_safe.dsl
xiryu domain extract auto examples/infra/fixtures/k8s_deploy_safe.yml -o extracted.dsl
xiryu check --domain config_policy examples/infra/k8s_policy_safe.dsl
xiryu meta --domain config_policy examples/infra/k8s_policy_safe.dsl
xiryu domain new my_flow requirements.md --declarative --llm-cmd "claude -p"

# DB・API・モバイル・Web の実践ショーケーススイート
xiryu check --domain db_migration examples/db/expand_contract_safe.dsl
xiryu check --domain protocol examples/db/write_skew_isolation_safe.dsl examples/db/soft_delete_fk_safe.dsl
xiryu check --domain protocol examples/api/idempotent_saga_safe.dsl examples/mobile/offline_sync_safe.dsl examples/mobile/token_refresh_safe.dsl examples/web/checkout_race_safe.dsl
xiryu check --domain workflow examples/api/multitenant_bola_safe.dsl

# カスタム Python DSFL & 無停止 SQL マイグレーション抽出・検証（詳細は docs/domain-dsl.en.md・examples/README.md）
xiryu domain check sql_migration
xiryu check --domain sql_migration examples/db/expand_contract_safe.sqlm examples/db/soft_delete_fk_safe.sqlm
xiryu domain sql-extract examples/db/sql_pr_safe --releases examples/db/sql_pr_safe/releases.toml -o /tmp/pr_safe.sqlm
xiryu check --domain sql_migration /tmp/pr_safe.sqlm
xiryu domain check approval_flow
xiryu check --domain approval_flow examples/approval_flow/safe_workflow.aflow
xiryu domain new my_domain requirements.md --llm-cmd "claude -p"
```

`domain sql-extract` は、SQL の `NULL` や更新対象の列自体を代入するバックフィルを、括弧や対応する型変換が重なっていても終了コード 2 で拒否します。[実行例](skills/xiryu/references/domain-dsl.md#sql-backfills)を参照してください。

## 結果と終了コード

終了コードだけでなく、状態の行（`[xiryu] Result: ...`）を読んでください。

| コマンド | 状態 | 終了コード | 意味 |
| :--- | :--- | :---: | :--- |
| `check`, `forge` | `VERIFIED` | 0 | すべての UNSAT 証明書を `xiryu-kernel` が受理した。範囲は `Detail:` 行に出る: `VERIFIED UP TO N STEPS (BMC)` = 遷移 N 回以内に禁止状態（`forbid` / `invariant` の否定）へ到達しない。`INFINITE-STEP VERIFIED (k-Induction)` = 任意の深さで安全。`NO LASSO WITHIN N STEPS (bounded LTL)` = 遷移 N 回以内の公平 Lasso 型反例がない（有界）。`INFINITE-STEP VERIFIED (complete LTL, steps=N)` = どの長さの公平な反例もない（直積グラフの単純パス完全性による）。`rule`/`assume` と公平性の仮定のもとでの結果で、デッドロックする実行は反例にならない。 |
| | `VIOLATION` | 1 | `init` から始まる反例トレース（ソルバのモデル。使う前に、すべての CNF 変数にちょうど1回値が割り当てられ、すべての節を満たすことを確かめるが、カーネルは検査しない）。BMC と k-帰納法のトレースは、違反する最短の深さで終わる。LTL のトレースはちょうど N 回の遷移を持ち（指定した上限。最短の Lasso とは限らない）、最後のステップは `[LOOP START]` のステップと等しい。トレースは既定で差分表示（Step 0 は全変数、以降は変化した変数だけ）で、`check --full-trace` で全変数を表示する。`check --json` は 1 行のコンパクトな JSON（スキーマ `xiryu-check/v1`、`--json-out PATH` も可。`--domain` 付きはスキーマ `xiryu-domain-check/v1`）を出す。 |
| | `SPEC ERROR` | 2 | `.xry` が不正。stderr に `[xiryu] SPEC ERROR: <file>:<line>: <メッセージ>`（標準入力時は `line N: <メッセージ>`、行に紐づくエラーは 1-based 行番号付き）を1行出し、何も検証しない（`forge` では代わりに `[forge] Generated .xry is invalid: ...`）。特定の行でなく仕様全体についてのエラー（例: `forbid` / `invariant` のない `mode bmc`）は、ファイル名なしの `[xiryu] SPEC ERROR: <メッセージ>` になる。 |
| | `ERROR` | 2 | CaDiCaL やカーネルがない、入力ファイルを読めない、またはツールの失敗: CaDiCaL を起動できない、10/20 以外の終了コード、UTF-8 でない出力、欠けた・矛盾した・節を偽にするモデルでの SAT、証明ファイルのない UNSAT。カーネルを起動できない、シグナルで終了した、想定外の終了コード。stderr に `[xiryu] ERROR: <メッセージ>` を1行出し、`Result:` 行は出さない。`forge` は、要求ファイルを読めない、`-o` のファイルに書けない、`--llm-cmd` が空または分割できない、LLM コマンドが見つからない・失敗した・UTF-8 でない出力を返した（stdout と stderr のどちらでも）場合も同じ行を出す。 |
| | `INCONCLUSIVE` | 3 | `induction`: `init` から `steps` 回以内の違反はない（カーネル検証済み）が、帰納ステップが失敗した（Step 0 が到達不能かもしれない CTI。補助 `invariant` / `forbid` を足すか `steps` を増やす）。`ltl_complete`: `steps` 以内に公平 Lasso はないが、長さ `steps` の単純直積パスがまだ存在する（`steps` を増やす）。 |
| | `VACUOUS` | 3 | `init` と `rule`/`assume` の制約が矛盾している（Step 0 での UNSAT をカーネルが検証済み）。または `ltl` / `ltl_complete` で、遷移 N 回の公平な無限実行が `init` から1つも存在しない（満たせない公平性、すべての実行のデッドロック、N が小さすぎる。カーネル検証済み）。このため VERIFIED は無意味になる。 |
| | `REJECTED` | 4 | ソルバの UNSAT 証明書（検証フェーズまたは矛盾チェック）を `xiryu-kernel` が拒否した: 証明が UNSAT を示さない、または証明や CNF を構文解析できない（カーネルの終了コード 1 または 2）。どちらの結論も出ない。 |
| `check --domain`、`domain verify` | `check` と同じ（`[xiryu] Scope:` 行も出る。ここでは判定の根拠も書く。反例は差分表示で、`--full-trace` で全ステップを表示）。加えて: | | 翻訳検証（`.xry` と `reference.py` の意味の 1 ステップ同値性）に合格したか、独立実装の `reference.py` の探索結果が一致したときだけ結果を出す。どちらに基づくかは `Detail:` に出る（`1-step translation validated (DRAT-certified; ...)` / `cross-checked by independent reference: <STATUS>`）。`REJECTED` 以外の結果には必ず `[xiryu] Assurance: <水準> (...)` の行が付く（カーネルがソルバの証明書を拒否した `REJECTED` はそのまま通され、この行は付かない）: `translator+semantics+evaluate`（通常）、`translator+evaluate`（翻訳検証なし）、`translator+semantics`（探索が予算超過。下の行）、`none`（判定ではない）。Scope 行と `--json` は [docs/agent-output.en.md](docs/agent-output.en.md)。 |
| | `VERIFIED (2-implementation agreement; explicit reference skipped)` / `VIOLATION (...)` | 0 / 1 | 弱い判定。`reference.py` の探索が予算を超えたので、一致しているのは translator と `reference.py` の `semantics()` の 2 実装だけ（翻訳検証には合格）。両者が同じ誤りをしていれば見抜けない。`[xiryu] Assurance: translator+semantics (...)`。関門が確かめた大きさ（`domain.json` の `coverage`）以内の仕様にだけ出し、`--require-reference` を付けると出さない。 |
| | `INCONCLUSIVE`（`[xiryu] Assurance: none`） | 3 | 探索が予算を超え、翻訳検証には合格したが、仕様が関門の確かめた大きさを超えている、または `--require-reference` が付いている。判定ではない。 |
| | `ERROR: DOMAIN MISMATCH: ...` | 2 | `translator pipeline=A, reference=B` は判定の食い違い、`1-step translation validation failed ...` は生成された遷移系そのものの食い違い（ドメインの用語で書いた反例 `s`, `s'` 付き）。どちらも結果は出さない（`translator.py` と `reference.py` の少なくとも一方の誤り）。ライブ関門の不合格や `reference.py` の異常終了も終了コード 2。 |
| | `ERROR: ... no verdict ... could not confirm within its budget` | 2 | `reference.py` の探索が `--reference-timeout`（既定 60 秒）または `--reference-memory`（既定 2048 MiB）を超え、しかも翻訳検証に合格していない（または使えない）。翻訳検証に合格している場合は上の 2 行を参照。 |
| `meta` | `[meta] ...` の各行 | 0 / 1 / 2（`--domain` / `--frontend-plugin` 時は 3 / 4 も） | 通常の `.xry` では規則、前提、遷移制約、公平性を個別に削除し、既に `true` のガードを除いて操作のガードを `true` に置き換える。弱化対象がなくても `--check-properties` や `--check-liveness-support` の検査を実行できる。宣言的 `--domain` の `ASSUME-REQUIRED` 単独では失敗しない。`--strict` では到達性の警告、探索予算超過、`VACUOUS`、`INCONCLUSIVE`、要求強化や活性サポート検査の失敗でも終了コード1になる。 [DSFL meta](docs/declarative-dsfl.en.md) |
| `structure [--domain D] [--checks LIST] [--terminal EXPR] [--conserve INT_EXPR] [--monotone EXPR] [--symmetry V1:W1,...] [--actions LIST] [--max-states N] [--strict] <spec>` | `PASS` | 0 | 初期状態非矛盾ゲート（`Init(s0) ∧ Assume(s0)` SAT）および（`--domain` 指定時）1 ステップ DRAT 翻訳検証に合格し、指定されたすべての `--conserve` / `--monotone` / `--symmetry` の 1 ステップ帰納的 DRAT 義務が成立し、かつ `--strict` 指定時は構造的欠陥（`HOLE`, `REACHABLE DEADLOCK`, `NON-DETERMINISTIC`, `CONFLICT`, `NON-IDEMPOTENT`, `DIAMOND-SAFE`, `NON-COMMUTATIVE`, `SKIPPED`, `TRAP SCC`）がなく、要求された検査を完了した。BFS を打ち切ると `scc` と名前付きアクションの `coverage` は失敗する。`commutativity` は DRAT で普遍的な可換性を証明できれば合格する。既定の助言モード（`--strict` なし）では構造所見を出力しつつ、明示的な代数義務の違反がなければ終了コード `0` を返す。 |
| | `FAIL` | 1 | `--conserve` / `--monotone` / `--symmetry` のいずれかが違反（`VIOLATION (...)` / `ASYMMETRIC`）、または `--strict` 指定時に構造的欠陥・アクション数上限スキップ・BFS の打ち切りによる検査の未完了が発生した。 |
| | `SPEC ERROR` / `ERROR` | 2 | 不正な `.xry`/`.dsl`/ドメイン仕様や CLI 式・引数、未知の `--domain`、Python DSFL 関門の不合格、1 ステップ DRAT 翻訳検証の `DOMAIN MISMATCH`、または CaDiCaL / `xiryu-kernel` の不在・失敗。 |
| | `VACUOUS` | 3 | `[structure] Result: VACUOUS (init + assume/rule is unsatisfiable)`（`xiryu-kernel` による DRAT 検証済み）。 |
| | `REJECTED` | 4 | `[structure] Result: REJECTED`: 構造監査中の UNSAT DRAT 証明書を `xiryu-kernel` が拒否した。 |
| `compose [--strategy MODE] [--incremental] [--depth N] [--max-tuples N] [--json] [--graph] [--observe OWNER] [--refusals] [--suggest-observations] [OLD] MODEL` | `SAFE` / `MATCH` / `VIOLATION` / `BLOCKED` / `CHANGED` / `ERROR` / `INCOMPLETE` | 0 / 1 / 2 / 3 | 既定の `full` で単体の全探索または新旧比較。[`--strategy auto`](skills/xiryu/references/composition.md#check-required-actions) は必須操作の到達性を成分ごとに確認できれば SAFE（`xiryu-compose-reachability/v1`）。[`--incremental`](skills/xiryu/references/composition.md#reuse-required-action-paths) でモデルと同じ場所の `.xiryu-cache/` から経路を再生（縮約成功時は `xiryu-compose-incremental/v1`）。禁止条件付きの単体モデルで全探索が候補上限に達すると、[auto は精緻化を試し、未確定なら依存範囲ごとに探索する](skills/xiryu/references/composition.md#retry-a-tuple-limit-automatically)。どちらもキャッシュは使わず、グラフ出力、外部操作、増分実行を除く。[`--strategy refine`](skills/xiryu/references/composition.md#refine-abstract-counterexamples) で再生できない反例に応じて状態を分割し、再生できた違反を報告（`xiryu-compose-refinement/v1`）。繰り返し検査する場合は [`--strategy refine-cached`](skills/xiryu/references/composition.md#reuse-refined-partitions) で使える状態分割を引き継ぎ、現在のモデルを再検査（完了時は `xiryu-compose-refinement-cached/v1`）。禁止条件があるときは [`--strategy impact`](skills/xiryu/references/composition.md#recheck-affected-requirements) で変更が影響する範囲を再探索し、他の範囲の保存済み状態と遷移を再検査（縮約で SAFE の場合は `xiryu-compose-impact/v1`）。[`--observe OWNER`](skills/xiryu/references/composition.md#compare-visible-histories) で指定成分から見える有限履歴を比較し、通常の判定も `full_result` に残す（`xiryu-compose-observation/v1`）。`--observe` に [`--suggest-observations`](skills/xiryu/references/composition.md#find-missing-observations) を加えると、履歴の差が見える最少数の追加成分と最短の履歴を示す（`xiryu-compose-suggestion/v1`）。探索打ち切り時は INCOMPLETE（3）。`--observe` に [`--refusals`](skills/xiryu/references/composition.md#compare-attempts-including-refusals) を加えると、比較と追加観測の提案で操作の適用と拒否を区別する（`xiryu-compose-refusals/v1`）。通常の全探索は `xiryu-compose/v1`。[新旧比較](skills/xiryu/references/composition.md#compare-changed-requirements)では構造と到達可能な遷移が一致すれば、旧版の探索済みグラフをメモリ上で再利用する。要求は両版で検査する。探索上限にかかわらず、新旧の状態変数名・型・整数範囲・列挙値が異なる場合は終了コード 2。変更時は両版の安全性を個別に確認する。 |
| `diff (--domain D OLD NEW \| --old-domain OLD --new-domain NEW SPEC) [--allow FILE ...] [--depth N] [--max-states N] [--json]` | `MATCH` / `ALLOWED` / difference / acceptance diff / error / `INCOMPLETE` / `REJECTED` | 0 / 1 / 2 / 3 / 4 | 両版の翻訳を 1 ステップ DRAT 翻訳検証し、初期状態から到達可能な操作名と状態を比較する（`--allow` 指定時は宣言された `removed`/`added` 差分を除外し、閉包または有界 BMC を DRAT 証明する）。`--old-domain` / `--new-domain` 指定時は固定 `SPEC` に対する新旧 DSFL 定義の解釈差を調べ、`OLD_ONLY_ACCEPTED` / `NEW_ONLY_ACCEPTED`（1）、`BOTH_REJECTED` / `TV_FAILED` / `INCOMPARABLE`（2）を区別する。打ち切り（`INCOMPLETE`, 3）や比較不能結果は `MATCH` にならず、完全探索で一致しても要求や公平性の同値は保証しない。[決済例と再生手順](skills/xiryu/references/diff.md) |
| `refine [--domain D] [--design-domain D1] [--req-domain D2] <design> <req> <map.txt>` | `REFINES` / `REFINEMENT VIOLATION` / エラー / `REJECTED` | 0 / 1 / 2 / 4 | [安全性の詳細化](docs/refinement.en.md)を `.xry` または宣言的 `.dsl`（事前に 1 ステップ DRAT 翻訳検証を実行）間で検査する。カーネルが受理した DRAT 証明か、ドメイン表記で再評価した反例を根拠に判定する（Python DSFL は終了コード 2）。 |
| `prove` | `VERIFIED` | 0 | 単体 `<proof.xrytt>`: すべての `(def ...)` が `xiryu-tt` で型検査に通った（例: `examples/tt_universal/universal_invariants.xrytt` の無界 $\forall n \in \mathbb{N}$ 帰納的定理群）。証明ブリッジ（`--equiv` / `--implies <lhs> <rhs> [--nat-var NAME=LO..HI ...] [--domain D] [--name N] [-o OUT.xrytt]`）: 合成した入れ子 `NatRec` 証明が `xiryu-tt` で受理された（`QED [<name>]`。`--nat-var` 指定時は `B_all` で明示的な `LO <= x <= HI` 範囲前提（`le_nat x HI` および `LO > 0` 時の `le_nat LO x`）を課した全称 `Nat` 定理 `(Pi ... (Eq Nat (App bimp B_all ...) (Succ Zero)))` を `Nat` のクランプなしで証明し、標準出力に `Assumed Nat bounds (theorem premise): ...` を表示。`--domain` は `--nat-var` 有効時の `type = "int"` マクロ引数を含む `[exprs.*]`・命題的 `[properties.*]` マクロを展開し、自由ブール識別子を独立な命題原子として扱う）。 |
| | `REJECTED` | 1 | 単体: 型検査に通らない def がある、または構文解析できない（先行する `QED [name]` 行は表示）。証明ブリッジ: 同値・含意が成り立たない（反例 `Counterexample: ...` を出力）。 |
| | `ERROR` | 2 | `xiryu-tt` がない、ファイル読み書き失敗、`(def ...)` を1つも含まない証明ファイル（空、空白やコメントだけ、空の標準入力。`xiryu-tt` は何も検査していないので判定なし）、ブリッジ引数・式の不正（`--nat-var` なしで自由ブール変数 7 個以上、`--nat-var` の範囲 `0 <= LO <= HI <= 16` 外や全場合分け積 $2^b \cdot \prod (hi_i - lo_i + 1) > 256$、`Nat` リテラル `> 64` や単項 Peano 上限 `> 1024`、`Nat` 上の減算 `-` や負数リテラル、`Bool`/`Nat` ソート混在、真の入れ子深さ `64` 超〔平坦な結合的 `and`/`or`/`<->` 連鎖は非加算〕、CLI 式内の `#` コメントや改行・制御文字、連鎖比較 `a == b == c`、`--nat-var` なしの無制約識別子比較や `flag:` 接頭辞なしの `state_or_flag` マクロ引数・`state`/`enum` に対する `==`/`!=`、`--domain` への Python DSFL 指定など）、または `xiryu-tt` のシグナル終了・想定外終了コード。 |
| `xiryu trace check [--domain NAME_OR_TOML] SPEC TRACE [--jsonl \| --from-cex] [--json] [--json-out PATH] [--expect-violation] [--no-check-init]` | `CONFORMS` / `PROPERTY_VIOLATED` / `INVALID_TRACE` / エラー | 0 / 1 / 2 / 5 | 実行トレースが `.xry` 仕様に合うかの検査。`--domain` を付けると、1 ステップの DRAT 翻訳検証のあと、宣言的 `.dsl` を[仕様の名前のまま](skills/xiryu/references/trace-check.md) `obs.toml` なしで照合する（Issue #137 P4b からネイティブ。`xiryu-forge/delegate.py trace check` は終了コード 2。カーネル証明ではない）: `0`（`CONFORMS`、`--expect-violation` 時は `PROPERTY_VIOLATED`）、`1`（`PROPERTY_VIOLATED`、`--expect-violation` 時は `CONFORMS`）、`2`（`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` — フラグの誤り、不正な `.xry` や `#:` 注釈、JSON/JSONL/`--from-cex` の構文・型・範囲の誤り、知らない名前や省略した名前、stdin の二重指定、予算超過、翻訳検証が合格しない場合、`--domain` での Python DSFL と `steps 0`。`--from-cex` は、同じ種類の仕様に対して `xiryu check` が出力する反例（diff 圧縮または `--full-trace`）を受け付ける。`--json-out` は書かれない）、`5`（`INVALID_TRACE` — `assume`/`init`/アクションのガード/発火可能性/効果/`trans`/Lasso の閉路/公平性に違反。`--expect-violation` でも `5` のまま。不正なステップより前に性質の違反があれば、それも報告する。JSON では `earlier_violation`）。`--json` は `xiryu-trace-check/v1` レポートを 1 行のコンパクト JSON で出す（`--json-out` はインデント付きのまま）。レポートの末尾は `scope` / `unmodeled`。 |
| `xiryu trace refine SPEC OBS TRACE... [--jsonl] [--json-out PATH] [--no-check-init] [--require-action-coverage] [--domain DOMAIN] [--emit-certificate DIR] [--strict-obs] [--check-properties] [--json]` | `CONFORMS` / `REFINEMENT_VIOLATED` / `PROPERTY_VIOLATED` / `COVERAGE_INSUFFICIENT` / `REJECTED` / `INVALID_TRACE` / エラー | 0 / 1 / 1 / 3 / 4 / 5 / 2 | 生 JSON の実装トレースを fail-closed な `obs.toml` 射影（Ghost 履歴変数、`hidden` の信念状態追跡、stuttering、`rank`、アクションと遷移の網羅、任意でカーネル検査済みの不適合 DRAT 証明）を通して `.xry` 仕様（`--domain` 指定時は宣言的 `.dsl`）と照合する、ネイティブ Rust の[直列トレース詳細化](docs/trace-refinement.en.md)（Issue #457 Step 1 からネイティブ。`trace_refine.py` はパリティ参照として保持。動的な適合検査で証明ではない）: `0` すべてのトレースの各ステップが抽象アクションまたは stutter で説明できる、`1` 説明できないステップがある（`INIT_VIOLATED`、`ASSUME_VIOLATED`、`GUARD_FALSE`、`EFFECT_MISMATCH`、`NO_MATCHING_TRANSITION`、`STUTTER_NOT_DECREASING`、`RANK_NEGATIVE`、`OUTCOME_ERROR`、`REJECTION_GUARD_TRUE`、`REJECTED_STATE_CHANGED`、`REJECTED_RANK_INCREASED`）、または `--check-properties` 指定時に `forbid` に到達する（`PROPERTY_VIOLATED`）、`2`（`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` — `.xry` の不正な `#:` 注釈、不正な `obs.toml`、厳格 JSON の誤り、未定義の JSON パス、射影の型エラー、予算超過、`--strict-obs` の監査による拒否、`keep_inputs` / 証明書衝突。`--json-out` も証明書も書かれない）、`3` `--require-action-coverage` 指定時に、どのステップの唯一の説明にもならないアクションがある、`4`（`REJECTED` — `--emit-certificate` で `xiryu-kernel` が DRAT 証明を拒否。証明書は 1 つも書かれない）、`5`（`INVALID_TRACE` — `MAP_NOT_TOTAL`（case/int/enum の射影の欠け）または `UNMAPPED_FIELD`）。 |
| `xiryu trace refine --concurrent SPEC OBS TRACE... [--jsonl] [--json-out PATH] [--no-check-init] [--require-action-coverage] [--emit-certificate DIR] [--strict-obs] [--json]` | `CONFORMS`（linearized）/ `NON_LINEARIZABLE` / `REFINEMENT_VIOLATED` / `COVERAGE_INSUFFICIENT` / `REJECTED` / `INVALID_TRACE` / エラー | 0 / 1 / 1 / 3 / 4 / 5 / 2 | 並行履歴（単一の論理カウンタによる `[start_seq, end_seq]` 区間、`applied` / `rejected` / `error` の結果、`obs.toml` の `[op.ACTION]` で射影する引数・応答、静止点スナップショットを持つ操作）を `.xry` 仕様と照合する、ネイティブ Rust の[線形化可能性検査](docs/trace-concurrent.en.md)（Issue #457 Step 3 からネイティブ。`trace_concurrent.py` は `PY_REF_ONLY` パリティ参照として保持。動的な適合検査で証明ではない）: `0` 実時間順序を守る操作の順序で、仕様が許すものがある（その証跡は独立に再生して確かめる）、`1` `NON_LINEARIZABLE`（`NO_LINEARIZATION`。`--emit-certificate` 指定時は `xiryu-kernel` が受理した CNF + DRAT 反駁を書く）または `REFINEMENT_VIOLATED`（`INIT_VIOLATED`、`ASSUME_VIOLATED`、`OUTCOME_ERROR`）、`2`（`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR`）`.xry` の不正な `#:` 注釈、不正な履歴（シーケンス番号の重複、`end_seq <= start_seq`、区間の終端の欠け、初期スナップショットなし、静止点でないスナップショット、未宣言のアクション）、同時に 24 を超える保留中の操作、探索予算の超過、`--domain` / `--check-properties` / `partition_by` / ghost / `rank` の指定、`--strict-obs` による拒否、`keep_inputs` / 証明書衝突（ハードリンクおよび通常ファイルへリダイレクトされた stdin の `(dev, ino)` 識別検査は Unix のみで、Windows 等の非 Unix 環境では正規化パス比較）、`3` `--require-action-coverage` 指定時に一度も適用されないアクションがある、`4`（`REJECTED` — `--emit-certificate` で `xiryu-kernel` が DRAT 証明を拒否。証明書は 1 つも書かれない）、`5` `INVALID_TRACE`（`MAP_NOT_TOTAL` / `UNMAPPED_FIELD`）。 |
| `xiryu trace attest SPEC OBS TRACE... --lcov PATH [--lcov PATH ...] [--src-root DIR] [--path-map FROM=TO] [--jsonl] [--no-check-init] [--json] [--json-out PATH]` | `ATTESTED` / `REFINEMENT_VIOLATED` / `UNATTESTED_SOURCE_EXECUTION` / `INVALID_TRACE` / エラー | 0 / 1 / 4 / 5 / 2 | ネイティブ Rust の[ソース実行証跡ゲート](docs/source-attestation.en.md)（Issue #457 Step 2 からネイティブ。`source_attest.py` は `PY_REF_ONLY` パリティ参照として保持。動的な証跡で証明ではない）: `trace refine` を実行したうえで、ステップを説明したアクションごとに、検査対象の `#: src:` 位置（`path:LINE`、`path#@NAME` アンカー、`path#fn:NAME`）がすべて LCOV 上で実行済みであることを要求する: `0` すべて証跡あり、`1` / `5` は `trace refine` と同じ（ソース実行は判定しない）、`4` 発火したアクションのソースが実行されていない（または発火したアクションがない）、`2`（`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` — 不正・途中で切れた LCOV、`--src-root` なしの相対 LCOV パス、ソースファイルの欠落、アンカー／関数の欠落・重複、ファイル末尾を越える行、古い LCOV（`source_attest.py` に対する意図的な健全性修正として、`FNA` のない古い `FNL` 開始行も拒否）。`--json-out` は書かれず、判定にかかわらず入力・`include` ファイル・仕様注釈の解決済み `#: src:` ソースファイルへの上書きも拒否。ハードリンクおよび通常ファイルへリダイレクトされた stdin の `(dev, ino)` 識別検査は Unix のみで、Windows 等の非 Unix 環境では正規化パス比較）。末尾に `[xiryu] Scope:` 行を出し、`--json` は `xiryu-trace-attest/v1` を 1 行で出す。 |
| `xiryu conformance SPEC OBS [--domain DOMAIN] --cmd CMD [--episodes N] [--depth K] [--seed S] [--timeout SEC] [--parallel-rate P] [--require-enabled] [--pbt DIR] [--pbt-strategy STRATEGY] [--mutation-action ACTION] [--reference-cmd CMD] [--shrink-budget N] [--plan FILE] [--continue-on-violation] [--check-properties] [--no-check-init] [--require-action-coverage] [--json] [--json-out PATH]` / `xiryu conformance SPEC --export-contracts PATH` | `CONFORMS` / `CONFORMANCE_VIOLATED` / `COVERAGE_INSUFFICIENT` / `INCOMPLETE` / `INVALID_TRACE` / エラー | 0 / 1 / 3 / 5 / 2 | 探索は `random`（既定）、`coverage`、`mutation` から選べる。変異の検出は `pbt.mutation.status` の `detected` で確認する。`--pbt DIR` は直列で操作を生成し、禁止条件と有効な操作の受理を検査して反例を縮小する。固定順の [実装テスト](skills/xiryu/references/test-plans.md) は `--plan FILE` で実行する。独立したケースをリセット可能な環境で照合する場合、`--continue-on-violation` を併用すると、違反したケースの残りの操作を飛ばし、リセットして次のケースに進む。各ケースの違反は `plan.results` で確認できる。`capability --test-paths --json` から導出でき、経路未達は `INCOMPLETE`（3）、`--check-properties` で観測した禁止状態は違反（1）。`--require-enabled` は逐次実行で、観測と整合する全状態で実行可能な操作を拒否すると `ENABLED_REJECTED`（終了コード 1）になる。[stdio 適合ドライバ](docs/conformance-driver.en.md)（動的な適合検査で証明ではない）: 利用者が渡した `--cmd`（argv リスト、シェルを介さない）を起動し、`xiryu-stdio/v1` JSON-lines プロトコル（`handshake` / `reset` / `step` / `parallel`）で駆動し、各応答を `obs.toml` 射影を通して照合する: `0` 駆動したすべての応答が説明できる、`1` 説明できない応答がある（`GUARD_FALSE`、`EFFECT_MISMATCH`、`REJECTED_STATE_CHANGED`、`IMPLEMENTATION_ERROR`、`NON_LINEARIZABLE`、`NEVER_APPLIED`、`INIT_VIOLATED`、`ASSUME_VIOLATED`、`STUTTER_NOT_DECREASING`、`RANK_NEGATIVE`）、`2`（`SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` — 不正な仕様・`obs.toml`・フラグ、プロトコル違反、タイムアウト、実装のクラッシュや異常終了）、`3` `--require-action-coverage` 指定時に一度も applied にならなかった駆動可能アクションがある、`5`（`INVALID_TRACE` — `MAP_NOT_TOTAL` / `UNMAPPED_FIELD`）。`--export-contracts` は何も実行せずに `xiryu-contracts/v1` を書き出す（終了コード 0）。 |

コマンドライン引数の誤り（argparse）も終了コード 2 です。

標準入力から `.xry` を読むには、`/dev/stdin` が使える環境で `xiryu check /dev/stdin` にパイプで渡します。どちらの CLI でも `check -` は標準入力を読みません。

入力ファイルはちょうど1回だけ読み、結果はその読んだバイト列についてのものです（ただし `trace refine` / `trace attest` で `--json-out` がファイル出力のとき、または `trace refine` で `--emit-certificate` 指定時は、上書き防止ウォーカーがエンジンの読込とは独立して `include` / `extends` 行を走査します）。`check`、`meta`、`prove` はパイプでも動きます（`... | xiryu prove /dev/stdin`）。`meta` は同じスナップショットを検証し、そこからミュータントを作ります。`prove` は読んだバイト列の読み取り専用コピーを `xiryu-tt` に渡します。UNSAT の主張ごとに、ランナーはメモリ上に保持したコンパイル済み CNF のバイト列をカーネルの標準入力に渡します（`xiryu-kernel - proof.drat`）。渡すのは、そのバイナリが `--protocol` の問い合わせに正しく答えた後だけです（パスしか受け付けない旧カーネルは、代わりに `-` という名前のファイルを開いてしまいます）。式としてファイルを開き直すことはないので、ソルバの入力ファイルや他のファイルを書き換えても検証対象は変わりません。DRAT 証明は、ソルバの終了後にカーネルが読むファイルのままです。証明はもともと信頼しない入力で、書き換えられても拒否されるだけで、充足可能な CNF が通ることはありません。残る信頼の前提は次のとおりです。`xiryu-kernel/target/release/`（または `target/debug/`、`XIRYU_KERNEL`/`XIRYU_TT` 指定先）のカーネルと、CNF をコンパイルして渡すプログラムが改ざんされていないこと（Rust のフォージ。つまりネイティブ `xiryu`、または `python3 xiryu-forge/delegate.py` が動かす `xiryu-forge` ワーカー。CaDiCaL は同じユーザーで動き、隔離していません）。また `.xry` から CNF への変換（Rust のエンコーダ、信頼しない層）は検証されず、カーネルが受理した証明が示すのは「この CNF が UNSAT」であることだけです。`forge` は生成した仕様を、検証したテキストそのものの UTF-8 バイト列として `-o` に書きます。
DSFL（`domains/<name>/`）についても、リポジトリ内の `.gate.json` 等は信頼しません。`domain verify` / `check --domain` は 1 つ以上の仕様ファイルを受け取って起動ごとに `PYTHONHASHSEED=0` を固定（CLI 起動時に未固定なら自動再起動）し 1 回だけ関門を扱い、`--no-cache` 指定時は毎回その場でライブに関門を実行します。既定では、ドメインの Python が純粋標準ライブラリ許可リスト（`__future__`, `re`, `difflib`, `dataclasses`, `collections`/`collections.abc`, `itertools`, `functools`, `math`, `string`, `typing`, `enum`, `heapq`, `bisect`, `copy`, `fractions`, `hashlib`, `json` の `loads`/`dumps`, シード明示の `random.Random(seed)` のみ。`open`/`os`/`pathlib`/`io`/`sys`/`time`/`datetime`/`id`/リフレクション等は禁止。モジュールは公開 API のうちモジュール以外の名前だけ使用可。偶発的な不純さを防ぐもので、意図的に難読化したアクセスは対象外）だけを使い（静的 AST と、関門およびキャッシュ利用時仕様検査の実行時 `sys.addaudithook` の両方で強制し、許可外やラッパースクリプト `#!`・シンボリックリンク・危険な権限・`PYTHONHASHSEED!=0`・不完全プローブがあれば stderr に `[domain] Gate cache skipped:` を出してキャッシュを使わず毎回ライブ実行します）、さらにライブ関門で基準となる 8 シード判定決定性検査（**Phase 1**: `PYTHONHASHSEED=0..7`、シードあたり 30 秒タイムアウト——不一致やタイムアウトは**関門を不合格**とする）およびキャッシュ利用可能かつ基準監査通過時のみ動くキャッシュ可否専用の拡張検査（**Phase 2**: `PYTHONHASHSEED=0..7` の 8 並列子プロセス×初期ロード 1 回＋fill-then-fragment ヒープ攪乱再ロード 3 回＝計 32 配置で、コア数によらない子あたり 3.0 秒 CPU 予算（基準ホスト換算。各子が自分のインタプリタの実測の遅さで予算を `1`〜`8` 倍に伸縮し、子の開始以降の CPU 時間はすべて使用量に数える。遅い・負荷の高いホストでのキャッシュ見送りを減らすが、`8` 倍を超える遅さや壁時計上限ではやはり見送る）とスケーリング壁時計上限のもと、全同梱例・全生成標本を対象に `translate()`・`evaluate()`・正規化 `semantics()` の判定を比較し、行並替後の `.xry` ハッシュに差があればコメントや行内順序など**あらゆる文字列差**で親側の SAT / Rust `explore()` 判定フォールバック比較へ進む〔親側比較も合計 2.0 秒の上限付き、欠損データは不一致扱いでフェイルクローズ〕。Phase 2 の不一致・子 3.0 秒 CPU 予算超過〔そのため標本 1 件あたりの処理が重いドメインはキャッシュされないが関門の合否は変わらない〕・壁時計タイムアウト・親 2.0 秒比較予算超過・未完了時はすべて関門を落とさず `[domain] Gate cache skipped:` のみに倒す。`faults.py`・`evaluate(mutant=...)`・位置ミュータント・CLI 専用出力差は対象外。ただし標本と有限配置に基づく検査であり完全ではなく、`poc_addr_set` では `3/45` 回（関門通過 `3/32` 回）、`poc_addr_repr` では `0/45` 回（関門通過 `0/22` 回）、`byp_*` では `1/48` 回のキャッシュ書込の実測あり。なお warm 実行でも毎回 2 実装＋TV の仕様ごと照合は走るため、見逃しの影響は揺れるドメインがキャッシュされることに限られる——ただし照合する両側が同じ向きに揺れる場合を除く）および同一入力 2 回反復の決定性検査に通り、有効期限（24 時間 TTL）内で、`domains/<name>/` 全通常ファイル・`xiryu-forge/` と `xiryu-forge/delegate.py`・ネイティブ ELF/Mach-O の `xiryu-kernel` / `cadical` / Python バイナリおよび `ldd`/`otool` 解決共有ライブラリ・Python バージョン・関門設定・エンジン/ソルバ挙動に影響する選定環境変数（`XIRYU_CADICAL`, `PYTHON*`, `LD_*`, `DYLD_*`, `LC_ALL`, `LC_CTYPE`, `LANG`, `ASAN_OPTIONS`, `UBSAN_OPTIONS`, `TSAN_OPTIONS`, `MALLOC_OPTIONS`, `GLIBC_TUNABLES`。無関係な `TMPDIR`/`SHLVL`/`PWD`/`OLDPWD`/`_` 等は除外）のハッシュが一致していれば、リポジトリ外（`$XIRYU_CACHE_DIR` / `$XDG_CACHE_HOME/xiryu/gate_cache` / `~/.cache/xiryu/gate_cache`、ディレクトリ `0700`、秘密鍵 `hmac.key` `0600`）の HMAC-SHA256 認証済み関門キャッシュを再利用できます（キャッシュ利用時は stderr に `cached`・実行日時・`seed`/`fresh_seed` を表示し、新しいランダムな `fresh_seed` は毎回は回りません。秘密鍵なしの記録書き換えやハッシュ対象の改ざんは HMAC で拒否しますが、同一ユーザー権限の悪意あるドメインコードによる `hmac.key` 読取や Python フックを迂回する C 拡張は防げません）。シンボリックリンクがない限り、`--no-cache` 時も含めドメイン一式は起動時にメモリへ 1 度だけ読み込んだバイト列だけを使い（シンボリックリンクがある場合はキャッシュを使わず関門開始時に各ファイルから 1 度だけ読み込みます）。複数仕様を一括指定した場合（通常の `check` および `check --domain` / `domain verify`）、stderr には起動単位のメッセージ（関門の結果・スキップ理由・オプションエラーおよび `--auto-steps` 使用時の進行行 `[xiryu] steps=N ...`）を出し、stdout の各 `=== <path> ===` 見出しの直下にその仕様の判定または `[xiryu] SPEC ERROR:` / `[xiryu] ERROR:` を出したあと、末尾に `[xiryu] Summary: exit <code> <STATUS>: <path>` の 1 行要約を仕様ごとに出力します（全体の終了コードは各仕様の終了コードの最大値）。そして**仕様ごとの検査は毎回省略せず 2 通りに実行します**。ひとつは translator 経由の経路（`.xry` → CaDiCaL → `xiryu-kernel`）、もうひとつは別に書かれた状態探索の `reference.py` で、両者の判定が一致したときだけ結果を出力します（Detail に `cross-checked by independent reference: VERIFIED` と付きます）。食い違えば `DOMAIN MISMATCH: translator pipeline=..., reference=...` を出して終了コード 2 で拒否します。これに加えて**仕様ごとの 1 ステップ翻訳検証**を行います。translator が出した `.xry` と、`reference.py` が同じテキストを**自前の**構文解析器で読んで組み立てた記号的な意味とを、初期状態・前提（`assume`）・遷移ごと・違反状態・ホライズンの単位で比べ、同値であることを SAT と DRAT 証明（検査するのは変更していない `xiryu-kernel`）で示します。違いがあれば `DOMAIN MISMATCH: 1-step translation validation failed ...` とドメインの用語で書いた反例 `(s, s')` を出して終了コード 2 になります。これで状態数の壁はなくなりましたが、代わりに保証が弱まる場合があります。`reference.py` の探索が予算（`--reference-timeout` 既定 60 秒、`--reference-memory` 既定 2048 MiB）を超えても、翻訳検証に合格し、仕様が関門の確かめた大きさ（`domain.json` の `coverage`）以内なら結果を出します。ただし**弱い「2 実装の一致」による判定**として明示します（`[xiryu] Result: VERIFIED (2-implementation agreement; explicit reference skipped)`、`[xiryu] Assurance: translator+semantics (...)`）。この判定は translator と `semantics()` の一致だけに基づくので、AI が書いた 2 つのプログラムが同じ誤りをしていれば見抜けません。`--require-reference` を付けると、また仕様がその大きさを超えると、こうした判定は出さず `INCONCLUSIVE`（終了コード 3）になります。翻訳検証に合格していなければ結果は出さず（終了コード 2）、translator だけの判定を結果として出すことはありません。`VIOLATION` の場合は最短の違反ステップも一致する必要があり、反例として表示するのは `reference.py` 自身がたどった経路（ドメインの用語）です（未検証の `.xry` トレースは既定では非表示、`-v`/`--verbose` 指定時のみ表示）。`SPEC ERROR` 時は `<ファイル>:<行番号>:` と宣言済み候補の提示（`did you mean '...'?`）を出力します。ドメインモードで終了コード 0 / 1 になるのは、こうして照合済みの判定を表示したときだけです（どの水準かは `Assurance:` 行に出ます）。ドメインのコードが送出した例外や `SystemExit` / `KeyboardInterrupt` は終了コード 2 になり、関門のワーカーがドメインのコードに殺された場合（`os._exit` など）は関門の不合格になります。ただしサンドボックスはないので、CLI のプロセスそのものを終了・改変する悪意あるコード（`translate()` の中の `os._exit(0)` など）は対象外です。`--emit-xry` も判定を出したときだけ書き出します。つまりDSFL の `VERIFIED` は「この入力について、生成された `.xry` が `spec.md` を別に読んだ意味と 1 ステップ単位で同値だと証明された、または独立した探索の結果が一致した。範囲は言語の定めるとおり（`approval_flow` なら `horizon` ステップまで）」という意味です。カーネル以外に信頼しているのは、Rust の多ステップ展開と Side B CNF エンコーダ（`cnf.rs`、`tv.rs`）、および対応関係の検査（`xiryu-forge/domain_tv.py`）です。ライブ関門では、同梱例と生成したすべてのプログラム（言語の上限サイズのプログラムを含む）について、`reference.py` の `semantics()` が `evaluate()` と同じ判定・同じ最短違反ステップになること、translator の出力が翻訳検証に合格することも確かめます。ドメインの `domain.json` で翻訳検証を必須にでき（同梱の `approval_flow` は必須）、必須のドメインでは翻訳検証を逃れる変換は拒否します。残る危険は次のとおりです。translator と `reference.py` が `spec.md` を同じように読み違えている場合は、翻訳検証でも見抜けません。探索が予算を超えたときに判定が誤るのは translator と `semantics()` が同じ誤りをしたとき、つまり別々に書かれた 2 つの AI プログラムの相関した誤りのときで、関門が標本で行う `semantics()` と `evaluate()` の比較ではこれを排除できません（そのため判定に印を付けます）。補助状態変数が必要なドメインには翻訳検証が使えません。そして、どのドメインのコードも AI が書いた Python をローカルで実行します。`domain new` は `reference.py` を、`translator.py` を見せない別の LLM 呼び出しで生成します。関門通過は **translator が全入力で正しいことの形式証明ではなく**、「同梱例および固定＋新規シードの `generator.py` 出力に対する `reference.py` との不一致ゼロ、翻訳器非依存のコーパス十分性検査（`reference.py` の `SEMANTIC_MUTANTS` にある値・位置・文脈・境界の各意味要素で判定変化 3 件以上。ただし任意の組み合わせ誤りや未列挙要素までは保証しない）、および `faults.py`（ソース置換と `.xry` 出力変換）に列挙した故障の検出（失敗種別を `verdict_mismatch` / `corpus_insufficient` / `fault_missed` / `fault_maintenance` で分離）」だけを示します（独立性検査の正規表現重複検査等も発見的です）。`approval_flow` の `VERIFIED` は `horizon` ステップまでの有界検査であり、関門および `domain new`（生成直後に自動で関門を実行）は AI が書いた Python（`translator.py` / `reference.py` / `generator.py` / `faults.py`）をサンドボックスなしでローカル実行します（詳細は [docs/domain-dsl.en.md](docs/domain-dsl.en.md)）。

## テストの実行

Linux で翻訳検証、SAT、DRAT 証明検査、明示探索のコストを比較する手順は[段階別ベンチマーク](benchmarks/README.md)にあります。

テストは Python 標準ライブラリ（`unittest`）だけを使います。先にカーネルをビルドしてから、リポジトリのルートで実行します。

```bash
# 並列標準ライブラリランナー（推奨）
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py --fast                  # 高速スイート（test_domain_dsl / test_domain_tv を除外）
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py -p "test_domain_tv.py"   # 翻訳検証の統合テスト
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py                         # 全テストスイート

# 標準の unittest discover を直接実行する場合
python3 -m unittest discover -s tests -v
```

`tests/run_tests.py` は CPU アフィニティ分割したワーカープロセスで並列実行します（`-j N` で並列数、`-k SUBSTR` でテスト ID 絞り込み）。CaDiCaL が `XIRYU_CADICAL` と `PATH` のどちらからも見つからない場合、CaDiCaL を使うテストはメッセージ付きでスキップされます。`cargo build` 前は、カーネルを使うテストがスキップされます。`forge` のテストはローカルの偽 LLM スクリプトを使い、実際の LLM は呼びません。

Rust のカーネルには、別に単体テストと CLI テストがあります（追加の依存はありません）。

```bash
cd xiryu-kernel
cargo test
```

`cargo test` のうち CaDiCaL との往復テストは、CaDiCaL が見つからなければ `SKIP:` のメッセージを出してスキップされます。`XIRYU_REQUIRE_CADICAL=1` を設定すると、スキップせず失敗にします。

GitHub Actions CI は段階に分かれています（ジョブ・手元で実行するコマンド・`main` が赤のときの手順は [docs/ci.en.md](docs/ci.en.md) が基準です）。定期実行はありません。

* **プルリクエストと `main` への push**（`.github/workflows/ci.yml`）では軽い段階だけを実行します: `pr-light`（`xiryu-kernel` の `XIRYU_REQUIRE_CADICAL=1 cargo test`、`xiryu-forge-rs` の `cargo test --workspace`、Linux での `cargo build --release` 1 回、Python スモークサブセット `python3 tests/run_tests.py --smoke`（`skipped=0`））、`verify-lean`（Lean の証明）、`verify-tcb`（`xiryu-tt` と Lean モデルの差分テスト。PR では `xiryu-kernel/`・`xiryu-proof/`・`.github/workflows/` を変更したとき、またはそのパス判定が失敗したときだけ）。`.github/workflows/guard-action.yml`（`guard` の composite action のスモークテスト）もプルリクエストごとに実行します。
* **QA: Actions → CI → Run workflow** から、`main` または任意のブランチで全体の検証を手動起動します。
  Linux と macOS ではそれぞれ `python3 tests/run_tests.py --fast` を実行します（`skipped=0`。Rust フォージが必須なのでモードは1つです）。
  さらに、`test_domain_dsl.py` と `test_domain_tv.py` の全件、`approval_flow` と `sql_migration` の
  フルゲート、`tests/differential` を実行します。
  * Linux では `verify-suite` が `--fast`、依存関係の検査と Rust テストを担当します。
    `full-suite` は残り2モジュールの全件、フルゲート、差分テストを担当します。
    `verify-gates` は DSFL ゲート全11件（宣言的9件と件数を制限した Python 2件）を検査します。
  * Apple Silicon 搭載 Mac では `full-suite-macos` の3ジョブを並列実行できます。
    それぞれ、DSL テストとフルゲート、`--fast` と差分テスト、翻訳検証と Rust テストを担当します。
  * Lean の証明、`xiryu-tt` の差分テスト、ネイティブ Windows の検査（`verify-windows` と `full-suite-windows`）も実行します。
* **リリース前の検証**では、**Actions → Release → Run workflow** で対象のブランチを選び、タグ欄を空にして実行します。4 環境のアーカイブをビルドして検査し、公開はしません。プルリクエストや `main` への push では起動しません。

---

## 実践ショーケース例（`examples/`、一覧は [`examples/README.md`](examples/README.md)）

| ディレクトリ | ドメイン / カーネル | カバーする実務シナリオ |
| :--- | :--- | :--- |
| `examples/security/` | `security_protocol` | ゼロ Python のセキュリティ・信頼境界サンプル（`fail_open_{safe,unsafe}.dsl`, `ttl_replay_{safe,unsafe}.dsl`, `revocation_{safe,unsafe}.dsl`, `info_flow_{safe,unsafe}.dsl`）と脅威列挙チェックリスト・明示／暗黙情報流の限界（`examples/security/README.md`） |
| `examples/db/` | `sql_migration` (`.sqlm`), `domain sql-extract`, `db_migration`, `protocol` | 無停止 SQL スキーマ移行 `.sqlm`（`expand_contract_safe.sqlm`, `expand_contract_premature_drop_unsafe.sqlm`, `backfill_null_race_unsafe.sqlm`, `postgres_lock_unsafe.sqlm`, `mysql_online_ddl_safe.sqlm`, `mysql_missing_lock_none_unsafe.sqlm`, `rollback_expand_only_safe.sqlm`, `rollback_after_drop_unsafe.sqlm`, `soft_delete_fk_{safe,unsafe}.sqlm`）、実 PR `migrations/*.sql` の CI 抽出・検証（`sql_pr_{safe,unsafe}/` → `domain sql-extract`）、および宣言的 Expand-Contract・Write Skew・論理削除外部キー `.dsl` モデル |
| `examples/api/` | `protocol`, `workflow`, `refine` | Idempotency-Key + Saga 補償の安全性と活性（`idempotent_saga_{safe,unsafe}.dsl`）、マルチテナント BOLA/IDOR 認可漏れ検証（`multitenant_bola_{safe,unsafe}.dsl`）、および異種ドメイン間詳細化 `payment_v2_design.dsl` (`workflow`) → `payment_v1_req.dsl` (`state_machine`)（`payment_v1_v2_map.txt`） |
| `examples/mobile/` | `protocol` | オフライン同期の ETag 競合検知（`offline_sync_{safe,unsafe}.dsl`）および Single-Flight Refresh Token ローテーションと再利用失効（`token_refresh_{safe,unsafe}.dsl`） |
| `examples/web/` | `protocol` | ブラウザ決済リトライと遅延 Webhook の順序逆転レース（`checkout_race_{safe,unsafe}.dsl`） |
| `examples/infra/` | `config_policy`, `cluster` | Compose / Kubernetes / Terraform の `domain extract` + `include` 構成監査（3 層 CIDR 公開判定 `forbid_public_db` / `forbid_broad_public_db` / `forbid_external_db` 含む）、ローリングデプロイ、Transactional Outbox |
| `examples/approval_flow/` | `approval_flow` (`.aflow`) | カスタム Python DSFL による承認・職務分掌ワークフロー代表例（`safe_workflow.aflow`, `unsafe_pay_without_approval.aflow`, `sod_self_approval_unsafe.aflow`。なお `domains/<name>/examples/` は関門用の内部テストデータ） |
| `examples/tt_universal/` & `examples/poc_tt_bridge/` | `xiryu-tt` (`.xrytt`) | 無界 $\forall n \in \mathbb{N}$ の帰納的定理証明（`universal_invariants.xrytt`: 加法結合による `ledger_transfer_conservation` に加え、`sub_nat` による減算打ち消し `sub_add_cancel` と送金元減算・送金先加算の総残高保存則 `ledger_debit_credit_conservation`、フェンシングトークン／Lamport 時計の狭義単調増加、`max_nat` 結び半束マージ則）と、ブール式・範囲前提付き有界 `Nat`（`--nat-var`）・宣言的マクロ恒等式（`macro_laws.xrytt`）の組み合わせ |

---

## xiryu 自身の検証（Chain of Trust）

CI で [tests/test_tcb_budget.py](tests/test_tcb_budget.py) を実行し、カーネルの行数が上限を超えていないか検査します。

1. **アーキテクチャの自己検証:** `xiryu check examples/self_verify/xiryu_arch.xry`（VERIFIED UP TO 2 STEPS。信頼の連鎖を抽象化したモデルで、`meta` はすべての `rule`/`trans` 行の欠損を検出する）
2. **RUP 検査の中核の有界検査（Kani）:** `cd xiryu-kernel && cargo kani`
   （Kani 0.68.0 / CBMC 6.11.0 で実行。導入は `cargo install --locked kani-verifier && cargo kani setup`）。
   監視リテラルを使って有効な節を選び、変数の割当を初期化してから、選んだ節だけで矛盾を導けるか検査します。
   この RUP 検査を4つのハーネスで調べます。節の選択は差分テストで確認します（[検証範囲](xiryu-proof/MODEL_GAP.md)）。
   * `prove_is_rup_safety_and_bounded_soundness`: 変数3個、2リテラルの節2個、2リテラルの目標節。
     `is_rup` が受理したら、節をすべて満たすどの割り当てでも目標節が成り立つ。
   * `prove_is_rup_sound_3v_3c_2l`: 同じ性質を、変数3個、2リテラル以下の節3個、2リテラル以下の目標節で確かめる。
   * `prove_is_rup_no_panic_arbitrary_literals`: 変数3個で、リテラルは任意の `i32`（0 と `i32::MIN` を含む）。
     パニックや範囲外アクセスが起きず、範囲外のリテラルを含む目標節は受理されない。
   * `prove_is_rup_reset`: 3リテラルの節に対して2回続けて検査し、前回の割当が次の判定に影響しないことを確かめる。

   さらに9つのハーネス（`xiryu-kernel/src/bin/xiryu-tt.rs` の `kani_proofs`）が、`xiryu-tt` の小さな、主に局所的な性質を
   検査します。新しい名前を作るカウンタは桁あふれしない（あふれそうになったら終了コード2、つまり判定なしのエラーで止まる）。記号的な `u`
   について、`Type u` の型は `Type (u+1)` かオーバーフローのエラーで、`Type (u+1)` と `Type u` は定義的に等しくない。
   既定のハーネスでは `check` 全体で `Type w : Type w` の拒否を w ∈ {0, 1, MAX−1, MAX} の4通りで確かめます。`as_nat_literal`、
   `size_le`、ヒントの予算計算でパニックやオーバーフローが起きない。名前 {x, y} 上の束縛子1つの項で、`rename_binders` が
   シャドーイングを正しく解決し、自由な名前を捕獲しない。未束縛の変数は拒否される（2通り）。Kani の下では文脈は `HashMap`
   ではなく連想リストで、エラーメッセージを作るコードはスタブに置き換えています。記号的な項全体についてのハーネス
   （例:「`check` は `Eq Nat 0 1` の証明を受理しない」）は25 GB以内で終わらず、**含めていません**。深さ2〜3の具体的な項での
   検査全体のハーネス（例: `Refl Nat 0` を `Eq Nat 0 1` に対して検査）も終わりませんでした（`xiryu-proof/TT_MODEL_GAP.md` の4節）。

   [追加の Kani 検証](xiryu-proof/TT_MODEL_GAP.md#symbolic-universe-levels-37)では、空の文脈で `usize` のすべての組を調べます。
   `check(Type u, Type v)` が受理するのは `u < MAX` かつ `v = u + 1` の場合に限ります。
   [別の2件の Kani 検証](xiryu-proof/TT_MODEL_GAP.md#unbound-successor-terms-37)では、空の文脈で
   `Succⁿ(Var v)`（n = 1〜3、v ∈ {x, y}）を拒否することを調べます。呼び出し側の検証では、
   変数の型検査を別途検証した結果に基づいてスタブに置き換えます。
   [さらに5件の Kani 検証](xiryu-proof/TT_MODEL_GAP.md#reflexivity-shadowing-and-a-nonempty-context-37)で、`Refl Nat 0` の推論結果、
   等式の各要素の比較、`Eq Nat 0 1` の弱頭正規形、`Pi` のシャドーイングを調べます。
   5件目では `x : Nat` だけを 0 と定義した文脈で `infer` と `check` が `y` を拒否することを、
   `x` と `y` を入れ替えた場合も含めて検証します。同じ `kani-bounded-terms` 機能の
   [12件の構成的 Kani 検証](xiryu-proof/TT_MODEL_GAP.md#compositional-kani-proofs-for-nonempty-contexts-refleq-and-32-case-shadowing-37)では、
   非空文脈での `Var v` と `Succⁿ(Var v)`（n = 1〜3、`b, v ∈ {x, y}` の束縛・未束縛の両方）、記号的な `whnf(Eq Nat x y)`（`x, y ∈ {0, 1}`）、
   `infer(Refl Nat n)`（`n ∈ {0, 1, 2}`）、記号的な外側束縛子の下での `Lam`/`Pi` 32通りすべてのシャドーイングを検証します。
   CLI テスト（`tt_cli.rs` と `tt_bounded_soundness.rs`）で深さ3までの最終判定を確認します。

   Kani は、これらのハーネスが通るコードでのパニックと算術オーバーフローも検査します。`verify()`（追加・削除のループ）、
   CNF/DRAT のパーサ、`main`、上記以外の `xiryu-tt` の `infer`/`check`/`def_eq` は**対象外**で、これらはテスト
   （`cargo test`）だけで確かめています。
   メモリ: 何も付けない `cargo kani` はハーネスを1つずつ実行します。そのまま使ってください（`-j` を付けない）。
   並列に実行したときは最大で約82 GBのメモリを使いました。旧版の12個を1つずつ実行すると、仮想メモリ25 GBの制限の下で約14分でした。
3. **健全性の数学的証明（Lean 4 / sorry なし）:** `cd xiryu-proof && lean XiryuSoundness.lean`
   （ツールチェーンは `xiryu-proof/lean-toolchain` で `leanprover/lean4:v4.36.0` に固定。elan を使う場合は、固定が効くようにこのディレクトリで実行する）。
   証明しているのは、抽象的な DRAT/RUP チェッカの健全性（正しい証明があれば CNF は UNSAT）と、従来の全節走査モデルの健全性です。
   有効な節の一部で RUP が成立すれば、節全体でも成立することも証明しています。CNF/DRAT のパーサと `.xry` コンパイラは対象外で、Lean のモデルと Rust のコードの対応は
   形式化されていません（[`xiryu-proof/MODEL_GAP.md`](xiryu-proof/MODEL_GAP.md) を参照）。
4. **依存型チェッカ `xiryu-tt`（Lean 4 / sorry なし）:** `cd xiryu-proof && lean XiryuTTSoundness.lean`
   （ツールチェーンの固定は同じ）。型理論（`Type u`、`Pi`、`Lam`、`App`、`Nat`、`Zero`、`Succ`、`NatRec`、`Eq`、`Refl`、
   `EqRec`、大域定義）を de Bruijn 表現と型なし変換でモデル化し、次を証明しています。Church–Rosser 性（定義が閉じている場合。
   検査を通ったプログラムは常にそう）、`Pi`/`Eq` などの単射性、β・`NatRec`・`EqRec`・定義展開での Subject Reduction、
   そして Rust のアルゴリズム（`whnf`、`def_eq`、`infer`、`check`、定義のループ）のモデルが、再帰の燃料をいくつにしても、
   型の付くプログラムしか受理しないこと。
   **モデルの無矛盾性を証明しています**（第3部。すべての宇宙レベルにわたる論理関係）。整合なプログラムでも、
   アルゴリズムのモデルが受理するプログラムでも、型が `Eq Nat 0 1` や `Pi (A : Type 0), A` の定義はなく、
   `Type u : Type u` も導けず受理もされません（`accepted_program_no_type_in_type`）。この証明は宇宙の規則に依存します。規則とアルゴリズムの `Type u : Type (u+1)` を
   （矛盾する体系である）`Type u : Type u` に置き換えると `lean` が失敗します。型の付く項すべての正規化は**証明していません**
   （閉じた `Nat` の項が数字に簡約されることだけ）。これは Lean のモデルについての結果で、Rust の実行ファイルがモデルと
   一致することは議論しているだけで証明していません。パーサはモデル化しておらず、Lean のモデルと
   Rust のコードの対応も形式化されていません。対応は項目ごとの議論と差分テスト（`xiryu-proof/tt_difftest.py`。ランダム生成と
   変異で作った4000個のプログラムに、同梱の例と `tt_cli.rs` のプログラムを加えたもので、説明のつかない不一致はなし）で
   確かめています。[`xiryu-proof/TT_MODEL_GAP.md`](xiryu-proof/TT_MODEL_GAP.md) を参照。

`xiryu-kernel` は DRAT 証明を RUP ステップだけで検査し、RAT ステップには対応していません。これは完全性の制約（RAT が必要な正しい証明は
`REJECTED` になる）であり、健全性には影響しません。テストスイートでは、xiryu の CNF に対する CaDiCaL の証明はすべて受理されています。

### エンコーダの信頼境界と差分テスト（Differential Testing）

`xiryu-kernel` が保証するのは「渡された CNF が UNSAT である」ことまでであり、信頼しないコンパイラが `.xry` を正しく翻訳したかは保証しません。正となるエンコーダは Rust フォージ（`xiryu-forge-rs/`。ネイティブバイナリが実行し、`xiryu-forge/delegate.py` も `xiryu-forge` ワーカーとして使う）です。`xiryu-forge/delegate.py` も Rust ワーカーで `.xry` を解析します。`tests/differential/calibrate.py` は Rust のパーサ・CNF エンコーダ・検証処理の一時コピーに故障を注入します。実行には Cargo が必要です。エンコーダの正しさを独立した明示状態オラクル（`tests/differential/reference.py`、Tarjan/Emerson-Lei 公平 SCC 検査付き）と突き合わせて検証できます（通常の比較では Rust フォージで構文解析・符号化・求解を行います）。

```bash
# 単一の .xry 仕様を明示状態オラクルと差分検証（CaDiCaL が必要）
python3 tests/differential/run_diff.py --spec examples/poc_peterson/peterson_safety.xry

# ランダム差分ファジング + 故障注入キャリブレーション（CaDiCaL が必要）
python3 -m unittest discover -s tests/differential -v
python3 tests/differential/calibrate.py --count 2000 --seed 3
```

---

## 配布チャネル（mise レジストリ / aqua / pre-commit）

* **リリースアーカイブ**: `.github/workflows/release.yml` が `packaging/package_release.py` でプラットフォームごとのアーカイブを作り、`packaging/build_cadical.sh` で固定リビジョンの CaDiCaL を静的ビルドし、要素の集合が厳密に一致することを検査し、展開したアーカイブを同梱ソルバだけで動かすスモークテスト（同梱ソルバを消した故障注入を含む）と Linux 版の Alpine / Ubuntu 16.04 コンテナでの実行を行ってから、`SHA256SUMS.txt` とともに公開します。`v*` タグを push するか、タグを指定して手動実行すると、ビルドから公開まで行います（[docs/ci.en.md](docs/ci.en.md)）。
* **`mise use github:CAPHTECH/xiryu`** はこのアーカイブでそのまま動きます（mise は OS / アーキテクチャ名でアセットを選びます）。
* **`mise use xiryu` / aqua**: `packaging/aqua/registry.yaml` が [aquaproj/aqua-registry](https://github.com/aquaproj/aqua-registry) に提出するパッケージ定義です（`pkgs/CAPHTECH/xiryu/registry.yaml` として、リリース版を書いた `pkg.yaml` と一緒に提出）。取り込まれたあと [jdx/mise](https://github.com/jdx/mise) の `registry.toml` に `xiryu`（`backends = ["aqua:CAPHTECH/xiryu", "github:CAPHTECH/xiryu"]`）を追加する PR を出すと、短縮名 `mise use xiryu` が使えます。両方の申請状況は[リリースチェックリスト](docs/release-checklist.md)に記載しています。
* **pre-commit**: リポジトリに `.pre-commit-hooks.yaml`（フック `xiryu-check`: ステージされた `.xry` に `xiryu check`。`language: system` のため mise などで `xiryu` を `PATH` に置く必要があります）を同梱しています。

  ```yaml
  # .pre-commit-config.yaml
  repos:
    - repo: https://github.com/CAPHTECH/xiryu
      rev: vX.Y.Z          # リリースタグ
      hooks:
        - id: xiryu-check
          # exclude: ^specs/fragments/   # 他の仕様から include されるだけの .xry
  ```

  `VERIFIED`（終了コード 0）以外の判定はコミットを失敗させます。
* **リリースチェックリスト**: [docs/release-checklist.md](docs/release-checklist.md)

## AIエージェントからの利用

`skills/xiryu/` に Claude Code 等の AI エージェント向けスキル定義（`SKILL.md` とリファレンス）を同梱しています。`.claude/skills/xiryu` へ配置するだけで、AIエージェントが自律的に要件定義の形式検証や定理証明を実行できます。MCP サーバは持たず、スキルは必要時のみ読み込まれます。その「Agent quick contract」（コマンド選択・終了コード `0`〜`5`・コンパクト `--json` スキーマ・反例からの自己修正ループ）は CI（`tests/test_skill_contract.py`）で実装と照合されます。`check` の反例は既定で差分圧縮（全変数は `--full-trace`）、各判定の末尾に `[xiryu] Scope: ...; unmodeled: ...` の 1 行が付きます。

---

## ライセンス

[Apache License, Version 2.0](LICENSE) の下で提供します。
