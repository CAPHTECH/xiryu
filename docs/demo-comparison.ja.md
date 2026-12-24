# 比較デモ: 素の AI レビュー vs. xiryu スキル入り AI エージェント

[English](demo-comparison.md) | [README.ja.md](../README.ja.md) | [AI エージェント用スキル](../skills/xiryu/SKILL.md)

人間が CLI コマンドを覚えたり、形式仕様を手書きしたりする必要はありません。普段どおり日本語や英語で AI エージェントに質問するだけで、`xiryu` スキルが裏側で極小 Rust 検証カーネルを実行し、反例・修正案・検証済みスコープを返します。

## シナリオ 1 — 2 台同時に切り離されるローリングデプロイ（`cluster` DSFL）

**プロンプト:** *「この 3 台構成のローリングデプロイで、クォーラムが壊れることはない？」*

| 素の AI エージェントのレビュー | `xiryu` スキル入り AI エージェント |
| :--- | :--- |
| `begin_upgrade` と `finish_upgrade` を 1 つずつ読む。各アクションが触るのは 1 台だけなので「問題ありません」と回答。 | 裏で `xiryu check --domain cluster examples/infra/rolling_deploy_unsafe.dsl` を実行（終了コード `1`、`VIOLATION`）。 |
| 1 台目が正常に戻る前に 2 台目の更新が始まるインターリーブを見逃す。 | 2 ステップの反例 `begin_upgrade__2` -> `begin_upgrade__1`（正常ノードが `nodes__0__healthy` の 1 台のみ）を特定。 |
| 修正も証明もなし。 | ガード `count(m in nodes: m.healthy) > 2` を追加し、`rolling_deploy_quorum.dsl` でクォーラムを再検査（終了コード `0`、`INFINITE-STEP VERIFIED (k-Induction)`）。続けて `rolling_deploy_safe.dsl` で更新が最後まで終わることを検査（終了コード `0`、`INFINITE-STEP VERIFIED (complete LTL, steps=8)`）。 |

**証明したこと／していないこと:**
- クォーラムについて証明済み（`rolling_deploy_quorum.dsl` の `quorum_ready nodes`）: `unbounded: every reachable state (k-induction, k=3, kernel-certified)`（`1-step TV passed (10 obligations kernel-checked)`、明示状態探索 20 状態と一致）。
- 更新の完了について証明済み（`rolling_deploy_safe.dsl`。プールとアクションは同じで、クォーラムは検査しない）: `unbounded: every fair run (complete LTL, completeness bound 8, kernel-certified)`（`1-step TV passed (18 obligations kernel-checked)`、明示状態探索 20 状態と一致）。
- モデル外（`unmodeled`）: 有限（デッドロック）実行（完了の検査のみ）、仕様・DSFL が表現していない事項、仮定された `rule`/`assume`/`fairness`、共通フロントエンド（`xiryu-decl-ir`）のバグ。

## シナリオ 2 — 2 つの SG の和集合で DB が全 IPv4 に開く Terraform プラン（`guard terraform`）

**プロンプト:** *「この Terraform プランで `orders` DB がインターネット公開されていない？」*

| 素の AI エージェントのレビュー | `xiryu` スキル入り AI エージェント |
| :--- | :--- |
| `publicly_accessible = false`・暗号化済み・どちらの SG にも `0.0.0.0/0` なしを見て「安全です」と回答。 | 裏で `xiryu guard terraform examples/infra/fixtures/tf_plan_split_sg.json` を実行（終了コード `1`、`FAIL`）。 |
| `sg-office-vpn`（`0.0.0.0/1`）と `sg-partner-api`（`128.0.0.0/1`）の和集合がポート 5432 で IPv4 全体になることを見逃す。 | `tf.no-public-db` と `tf.no-broad-public-db` を `FAIL` とし、CIDR 制限の修正ヒントを提示。 |

**検査したこと／していないこと:**
- 検査済み: `config_policy` Terraform 抽出器が読み取った事実に対する `steps 0 (bmc)` 境界での検査（`1 of 1 selected unit(s) with a verdict on every applicable check`）。
- モデル外（`unmodeled`）: パック外のプロパティ、抽出器が読まないフィールド（[docs/guard.en.md](guard.en.md)）、ユニット間の相互作用、デプロイ後の実システムそのもの。

## チームメイトが PR 上で見る検証サマリ

終了コード `0`（`VERIFIED` / `PASS`）のとき、スキルは次の誠実な検証サマリ（`Scope` と `Unmodeled` の原文付き）を PR 説明やレビューコメント向けに生成します:

```markdown
**Verified with [xiryu](https://github.com/CAPHTECH/xiryu)**
- **Result:** `[xiryu] Result: VERIFIED` (exit 0)
- **Command / Mode:** `xiryu check --domain cluster examples/infra/rolling_deploy_quorum.dsl` (`induction`, steps=2)
- **Evidence:** `declarative+tv+explore` (1-step DRAT TV kernel-checked + explicit search agreed)
- **Scope:** `unbounded: every reachable state (k-induction, k=3, kernel-certified)`
- **Unmodeled:** `anything not declared in the spec or not modeled by the DSFL, rule/assume are assumed, not checked, a mistake in the shared declarative frontend (both sides come from one parse)`
- **Caught & fixed before merge:** 2-step quorum loss (`begin_upgrade__2 -> begin_upgrade__1`), fixed with `count(m in nodes: m.healthy) > 2`
```

CI では [`action.yml`](../action.yml) が `$GITHUB_STEP_SUMMARY` にも `[guard] Result:` と `[xiryu] Scope:` 付きのサマリブロックを自動出力します。

## ライブデモの実行・録画

```bash
# 待ち時間なしの即時検証（全期待判定と一致したときのみ終了コード 0）
./scripts/demo_side_by_side.sh --no-pause

# 約 15 秒のターミナル録画（asciinema / VHS / 画面キャプチャ向け）
asciinema rec xiryu-demo.cast -c ./scripts/demo_side_by_side.sh
```

## 投稿用ショートテンプレート（検証結果の範囲に厳密に準拠）

> TerraformのSGルールを1つずつ読むと、`0.0.0.0/1` と `128.0.0.0/1` の合算でDBが全IPv4に開いている事故は見逃します。
> xiryuのスキルを入れておけば、人間がコマンドを打たなくてもAIエージェントが裏で機械検査し、反例発見・修正・DRATカーネル検証済み証明（と「証明していない範囲」）まで付けて返してくれます。
> 導入: `curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh -s -- --install-skill`
