# 宣言的 DSFL 入門（日本語ガイド）

xiryu で設計を検査するときは、まず **宣言的 DSFL（`.toml` + `.dsl`）** を使います。Python のコードを書かずに、状態・変数・操作・守りたいルールを短いテキストファイルで表せます。

この文書は、組み込みテンプレート（`workflow`、`cluster`、`state_machine` など）とよく使う 4 つのコマンドを日本語でまとめた入門ガイドです。全仕様と Python 製 DSFL の詳細は、次の英語リファレンスを参照してください。

- 宣言的 DSFL の全仕様（`.toml` スキーマ、マクロ、`pool` / `queue` / `bag` / `map`）: [declarative-dsfl.en.md](declarative-dsfl.en.md)
- DSFL リファレンス（CLI・Python 製 DSFL を含む）: [domain-dsl.en.md](domain-dsl.en.md) / [skills/xiryu/references/domain-dsl.md](../skills/xiryu/references/domain-dsl.md)
- 導入判断・使い分け・評価結果: [dsfl-adoption.ja.md](dsfl-adoption.ja.md)
- 実行できる例の一覧: [examples/README.md](../examples/README.md)

## 1. まずテンプレートを選ぶ

`--domain` で組み込みテンプレートを選ぶと、`.toml` を書かなくてもすぐ `.dsl` を検査できます。

| テンプレート | 向いている対象 | 既定モード | 主な組み込みルール |
| :--- | :--- | :--- | :--- |
| `workflow` | 承認・決済・注文など状態が順に変わる処理 | `bmc`（`steps` の代わりに `horizon` と書く） | `forbid_state`、`forbid_flag`、`require_before`、`separate`、`eventually_state` |
| `state_machine` | 役割やユーザーを伴わない単純な状態機械 | `induction` | `never`、`invariant`、`inevitable`、`leads_to` |
| `protocol` | 複数プロセス・並行処理・再試行 | `ltl_complete` | `never`、`invariant`、`inevitable`、`leads_to` |
| `security_protocol` | 信頼境界・攻撃者モデル・Fail-Open・TTL リプレイ・侵害後失効・明示的情報流ラベル（`maps = true`） | `bmc`（`steps 4`） | `boundary_bypassed`、`stale_cache_accept`、`forbid_fail_open`、`forbid_boundary_bypass`、`forbid_secret_leak`、`forbid_replay_accept`、`revocation_converges` |
| `cluster` | 複数サーバーのロールアウトや冗長構成 | `induction` | `single_leader`、`no_total_outage`、`quorum_ready`、`no_data_loss`、`always_recovers`、`queue_drains` |
| `config_policy` | `domain extract` で抽出した Compose / K8s / Terraform 設定 | `bmc`（`steps 0`） | `forbid_flag`、`forbid_public_db`、`forbid_broad_public_db`、`forbid_external_db`、`require_auth` |
| `db_migration` | 旧版・新版が並存する無停止 DB マイグレーション | `induction`（`steps 1`） | `no_broken_client_io`、`no_unmigrated_cutover`、`no_constraint_crash`、`migration_completes` |

> **セキュリティ検証と脅威列挙の限界（`security_protocol`）:** 実行可能な違反／修正例（Fail-Open・TTL 逆転リプレイ・侵害後失効・明示的情報流ラベル）と脅威列挙チェックリストは [examples/security/README.md](../examples/security/README.md) と [skills/xiryu/references/security-modeling.md](../skills/xiryu/references/security-modeling.md) を参照してください。モデルに書いていない攻撃面は見えず、`assume`/`rule` の誤記は違反を隠します。また、タイミング差・エラーオラクル・ユーザー列挙などの **暗黙的情報流（2-trace ハイパープロパティ）** は通常の 1-trace `check` では捉えられません（有界な観測差は `ambiguity` 等で補助確認可能）。暗号実装・メモリ安全性・SQLi/XSS・プロンプトインジェクションは対象外です。

## 2. モデル（`.dsl`）の基本構成

モデルは「モード」「状態と変数」「操作」「守りたいルール」の 4 つで書きます。

### 検査モードとステップ数

```dsl
mode induction
steps 2
```

- `mode bmc`: `steps`（`workflow` では `horizon`）で指定した回数**まで**を調べます。それより先のステップで起きる違反は見逃します。
- `mode induction`: 操作の回数に上限を設けずに安全性を調べます。`steps` は証明を組み立てるときにまとめて考える回数で、検査回数の上限ではありません。
- `mode ltl` / `mode ltl_complete`: 「いつか必ず起きる」といった活性を調べます。`--auto-steps` で上限を自動で増やせます。

### 状態と変数

`workflow` や `state_machine` では、単一の状態とフラグ・カウンターを組み合わせます。

```dsl
states unpaid, waiting, paid
initial unpaid
flags recorded
counter charges 2
```

- `states` / `initial`: 状態の候補と初期状態。
- `flags`: 初期値が `false` の真偽値（`set` / `clear` で更新）。
- `var`: 初期値が未指定の真偽値。
- `counter`: `0..max` の整数（初期値 `0`、`inc` / `dec` / `reset` で更新）。
- `int x lo..hi` / `enum e = v1 | v2`: 範囲付き整数や列挙型。
- `pool nodes 3 { healthy: bool = true; version: enum(v1, v2) = v1 }`: 同形の複数台を表す配列（`cluster` 系）。

### 操作（`transition` / `action`）

`workflow` 系の節記法では `when` で条件、`set` / `clear` / `inc` / `dec` で更新を書きます。

```dsl
transition pay: unpaid -> waiting when not recorded inc charges set recorded
transition pay_again: unpaid -> waiting when recorded
transition reply_arrives: waiting -> paid
transition reply_lost: waiting -> unpaid
```

`cluster` や `protocol` では、`=>` の左に事前条件、右に `next(...)` で事後状態を書く `action` も使えます。書かなかった変数や、選ばれなかったサーバーは前の値を保ちます（`unchanged(x)` で明示もできます）。

```dsl
action begin_upgrade(n in nodes): n.healthy and n.version == v1 => not next(n.healthy) and next(n.version) == v2
action finish_upgrade(n in nodes): not n.healthy => next(n.healthy) and unchanged(n.version)
```

### 名前付き `sequence` ブロック（`features.sequences = true`）

手順が決まっている処理は、整数インデックスではなく **ステップ名の列挙型 PC**（`<name>.pc = at_<label1> | ... | done`）を持つ `sequence` で書けます。途中に新しいステップを挿入しても、他のステップの PC 値（`at_<label>`）や操作名（`<name>.<label>`）は変わりません。

```dsl
sequence tx {
  step prepare: set prepared
  step commit: when prepared set committed
}
```

- 通常の `action` や他の `sequence` とは非決定的にインタリーブします（通常の `action` は `tx.pc` を変えません）。
- 事前状態の読み取り専用参照（`tx.pc == at_prepare`、`tx.pc != done` など）と `fair` / `weak_fair` / `strong_fair tx.prepare` が使えます。
- `next.tx.pc` への書き込み、ネストした `sequence`、動的ループ（`while` / `for` / `loop` / `repeat` / `goto`）、空の `sequence`、重複名、上限超過（`max_sequences` / `max_sequence_steps`）は fail-closed で拒否します。
- `SequenceDef` は `xiryu-decl-ir` に明示的に残し、Path A（`.xry`）と Path B（`BSemantics`）が独立に展開して 1-step DRAT TV（`Assurance: declarative+tv+explore`）で同値性を確認します（Lean の最小 Bool 証明断片の対象外）。
- 実行例は [`examples/declarative/sequence_flow.toml`](../examples/declarative/sequence_flow.toml)、`sequence_safe.dsl`、`sequence_before.dsl`、`sequence_after.dsl`、`sequence_liveness.dsl`（いずれも `VERIFIED`、終了コード `0`）を参照してください。

### ルール（`forbid` / `assume` / `rule`）

```dsl
forbid charges > 1
```

- `forbid <条件>`: 起きてはいけない状態を書きます。違反が見つかると反例（`Step 0`, `Step 1`, ...）を返します。
- `assume <条件>` / `rule <条件>`: **全ステップで成り立つと仮定する制約**です。検査されずに前提として使われるため、誤った仮定を置くと本物の違反を隠します。必要最小限に留めてください。

## 3. よく使う 4 つのコマンド

以下はいずれも xiryu `v0.11.0` で実行して確認したコマンドと終了コードです。`site/` や `examples/` を参照するコマンドは、このリポジトリをチェックアウトしたルートディレクトリで実行してください。

### `check`: 安全性・活性を検査して反例を見る

```sh
xiryu check --domain cluster site/deploy.dsl
```

出力（終了コード `1`、`VIOLATION`）:

```text
[xiryu] Result: VIOLATION
[xiryu] Assurance: declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)
Counterexample (confirmed in domain terms): [diff: Step 0 is the full state, later steps list only changed fields; --full-trace for full states]
  Step 0: nodes__0__version=v1 nodes__1__version=v1 nodes__2__version=v1 true={nodes__0__healthy, nodes__1__healthy, nodes__2__healthy}
  Step 1: --begin_upgrade__2--> nodes__2__version=v2 true={nodes__0__healthy, nodes__1__healthy}
  Step 2: --begin_upgrade__1--> nodes__1__version=v2 true={nodes__0__healthy}
[xiryu] Detail: cross-checked by explicit search (5 states); 1-step TV passed (9 obligations kernel-checked in 0.00s)
[xiryu] Scope: one 2-step run from init in the model ...
```

`Step 0` が全状態、`Step 1` 以降は変化した項目だけの差分です（全項目を出すなら `--full-trace`）。`VERIFIED` が出たときは、必ず `[xiryu] Scope:` 行が `unbounded` か `bounded` か、そして `unmodeled:` に何が残っているかを確認してください。

### `capability`: 必要な操作列がまだ通るか固定する

ガード条件と `forbid` の上限を両方とも厳しくしてしまっても、`check` は通ってしまいます。必要な業務フローを独立したファイルに書いて固定するのが `capability` です（詳しくは [capability.md](../skills/xiryu/references/capability.md)）。

```sh
xiryu capability --domain workflow \
  --req examples/api/payment_v2_capabilities.txt \
  examples/api/payment_v2_design.dsl
```

出力の要点（終了コード `0`）:

```text
[xiryu] Result: SATISFIED
[xiryu] Detail: 2/2 satisfied
[capability] second_retry_path (...): SATISFIED — concrete 4-step execution witness replayed on Path A and Path B
[must_enable] retry_available_before_limit (...): SATISFIED — every reachable matching state (8 of 23 reachable state(s)) has a legal successor for retry_gateway_timeout
```

### `ambiguity`: 同じ入力で結果が分かれる要求の抜けを探す

安全性の `check` が `VERIFIED` でも、文書が結果を 1 つに決めていないことがあります。`ambiguity` は、同じ外部入力列から観測結果が食い違う 2 通りの実行例を探します（詳しくは [ambiguity.md](../skills/xiryu/references/ambiguity.md)）。

```sh
xiryu ambiguity --domain workflow \
  --input-actions recv_payment_ok \
  --internal-actions ship_order,dedup_ignore \
  --observe shipments \
  examples/api/payment_webhook_ambiguity.dsl
```

出力の要点（終了コード `1`、`DIVERGENT`）:

```text
[xiryu] Result: DIVERGENT
[xiryu] Detail: observational divergence after 2 external action(s) (both executions satisfy all safety requirements)
[xiryu] Advisory: observational divergence is decision material, not automatically a defect; confirm with humans before constraining intentional nondeterminism
[xiryu] Common external inputs: [input:recv_payment_ok, input:recv_payment_ok]
[xiryu] Observation A: {"shipments":1}
[xiryu] Observation B: {"shipments":2}
```

`DIVERGENT` は必ずしも不具合ではなく、意図した自由かどうかの判断材料です。人に確認してから制約を追加します。

### `trace check --map`: 既存の実行ログをモデルと照合する

サービスやテストが出力している JSON / JSONL ログを、対応表（`xiryu-trace-map/v1`）経由でそのまま検査できます（詳しくは [trace-check.md](../skills/xiryu/references/trace-check.md)）。

```sh
xiryu trace check --domain state_machine \
  --map examples/trace_check/approval_map.toml \
  --jsonl examples/trace_refine/approval.dsl \
  examples/trace_check/approval_raw_events.jsonl
```

出力（終了コード `0`）:

```text
[trace] Result: CONFORMS
[trace] Detail: trace conformance (5 states, 4 transitions; not a proof), check_init=true, action_inference_used=false, liveness=not_applicable
[trace] Projection: 5 input record(s), 5 projected, 0 skipped, 4/4 transition action(s) matched
[trace] Coverage: actions 4/5 observed (unobserved: reject), states 4/4 observed
[trace] Domain: state_machine (1-step translation validation passed, 8 obligations kernel-checked)
```

必須の操作がログに一度も現れていないことを検出したい場合は `--require-action` を付けます。たとえば上のログに `--require-action reject` を付けると、未観測の操作欠落として終了コード `5`（`INVALID_TRACE (MISSING_REQUIRED_ACTION)`）になります。

実ランタイム（OpenTelemetry OTLP、`pino`、`log/slog`、`structlog`）向けの対応表レシピは [`examples/trace_check/recipes/`](../examples/trace_check/recipes/) にあります。

## 4. プロジェクト独自のルールを作る（カスタム `.toml`）

組み込みテンプレートにないプロパティ名やマクロを使いたいときは、1 ファイルの `.toml` スキーマを作成します。

```sh
xiryu domain init ./my_flow.toml --template workflow
xiryu domain check ./my_flow.toml
xiryu check --domain ./my_flow.toml my_spec.dsl
```

`domain check` は、スキーマ内の `[[examples]]` が期待どおり `VERIFIED` / `VIOLATION` になること、および定義したマクロが実際に結果を変えていることを確認します。実例は [`examples/declarative/order_flow.toml`](../examples/declarative/order_flow.toml) を参照してください。

## 5. 限界と注意点

- **`VERIFIED` は設計モデルの検証結果です。** 実装コードや本番環境がモデルどおりに動くことは別にテストや `trace check --map`、`conformance` で確かめてください。
- **モデルに書いていない操作や障害は見えません。** どの範囲を検査したかは出力末尾の `[xiryu] Scope:` 行に必ず出ます。
- **`bmc` の `VERIFIED` は有限ステップに限られます。** 反例が `steps + 1` 回目にあると見逃します。
- **`assume` と `rule` は未検証の前提です。** 仮定が強すぎると違反を隠すため、変更時は `xiryu diff` や `xiryu meta` で影響を確認してください。
- **終了コードは `0` だけを成功として扱います。** `1` は違反、`2` は構文誤りや実行エラー、`3` は未判定（`INCONCLUSIVE` / `VACUOUS`）、`4` は証明チェッカーによる拒否、`5` は実行ログの不一致や必須観測欠落です。
- **CI やレビューで使う前の判断材料:** 平文チェックリストとの盲検比較や複数ランタイム契約ゲート評価（#381）では、効果だけでなくコストや見逃しも記録しています。詳しくは [dsfl-adoption.ja.md](dsfl-adoption.ja.md) を参照してください。

## 6. 組み込み Tier 2 ネイティブ `VerifiedDomain`: `sql_migration`（`.sqlm`）

Issue #425 以降、`sql_migration`（`.sqlm`）は Python なしで 8 コマンド（`check`、`meta`、`refine`、`diff`、`structure`、`capability`、`ambiguity`、`conformance`）すべてでネイティブ動作します（`check examples/db/expand_contract_safe.sqlm` のような拡張子自動判別にも対応）。

- **独立 2 経路と直接 1-step DRAT TV:** Path A（`sql_migration::translator`）と Path B（`sql_migration::reference::semantics`）は共有コードを持たず、直接 1-step DRAT TV で一致を確認します。不一致は単一経路へフォールバックせず `DOMAIN MISMATCH`（終了コード 2）で停止します。
- **保証レベルと残余リスク:** `check` は `native_domain+tv+explore`（または探索打切り時は `native_domain+tv`）、`--json --evidence` は `surface: "native_verified_domain"` と `native_domain_correlated_misreading_risk` を出力します。Path A と Path B は同じ `.sqlm` 仕様を読むため、DRAT TV は外部ランタイム仕様との一致ではなく 2 経路間の一致を示します。translator 側のトレースは独立参照の `witness` ではなく `translator_trace`（合成 `step` なし）として出力され、`--emit-xry` は `VERIFIED` / `VIOLATION` のときだけ書き出されます。
- **`meta` と `prove`:** `meta --domain sql_migration` はソースレベルの変異（`concurrently`/`not_valid`/`lock_none`/`allow_rollback`/`assume` の削除など）を実行し、合成変異 `enable_allow_rollback` は既定で除外（`--include-synthetic` で対象化）します。`prove --domain sql_migration` は終了コード 2 で拒否されます（`xiryu-tt` はドメイン向けに拡張しません）。
- **確認済みの実行例:**
  - `xiryu check --domain sql_migration examples/db/expand_contract_safe.sqlm` → `VERIFIED`（終了コード 0）
  - `xiryu check --json --evidence examples/db/postgres_lock_unsafe.sqlm` → `VIOLATION`（終了コード 1）
  - `xiryu meta --domain sql_migration examples/db/expand_contract_safe.sqlm` → 終了コード 0
  - `xiryu prove --domain sql_migration --equiv true true` → 終了コード 2
- `domain check sql_migration` と `domain verify sql_migration` は引き続き `domains/sql_migration/` の Python 受け入れゲートへ委譲します。
