# xiryu 0.10.0

構造化ログをモデルへ射影して検証する `trace check --map`、曖昧点の一括取り込みと DSFL の簡潔な記述構文、外部連携向けの検証結果・差分メタデータを追加しました。既存のコマンド、終了コード、スキーマは後方互換で、破壊的変更はありません。

## 主な追加機能

### 構造化ログ射影と表駆動検証（`trace check --map`）

`xiryu trace check --map PATH`（スキーマ `xiryu-trace-map/v1`）で、アプリのイベントログを宣言的 DSFL の状態・操作へ射影して検証できます。`partition_by` を指定すると、複数ケースが混ざった 1 本の JSONL ログをケースごとに分割して検証します。

```sh
xiryu trace check --domain state_machine --jsonl \
  --map examples/trace_check/approval_map.toml \
  examples/trace_refine/approval.dsl examples/trace_check/approval_raw_events.jsonl
xiryu trace check --domain state_machine --jsonl \
  --map examples/trace_check/approval_cases_map.toml \
  examples/trace_refine/approval.dsl examples/trace_check/approval_cases.jsonl
```

詳しくは [trace check の説明](../skills/xiryu/references/trace-check.md) を参照してください。

### 曖昧点の一括取り込みと DSFL の記述構文

- `xiryu ambiguity --max-findings N`（`1..=64`、既定値 `1`）で複数の曖昧点をまとめて検出でき、`xiryu judgment --from-ambiguity` で `J1`, `J2`, ... として一括取り込みできます。
- 宣言的 DSFL にグループ化アクション（`action a, b, c: ...`）と優先順位付き決定表（`action first_match [<guard>] { ... }`）を追加しました。新しい予約語は増やしていません。

詳しくは [ambiguity](../skills/xiryu/references/ambiguity.md) と [domain-dsl](../skills/xiryu/references/domain-dsl.md) を参照してください。

### 外部連携向けメタデータの拡張（後方互換）

- `xiryu-evidence/v1` に `spec_sha256`、`scope_kind`、`bound_steps`、`kernel_certified`、`code_refs` を追加しました。
- `xiryu-diff/v1` に `old_spec_sha256`、`new_spec_sha256`、`affected_actions`、`affected_vars`、`affected_properties`、`code_refs` を追加しました。

外部ツール（例: `codegraphen`）が仕様ハッシュ・証明範囲・影響要素を機械的に取り込むための拡張で、`xiryu` 側に外部依存は追加していません。

## ドキュメント・研究・配布の改善

- 導入判断に沿って `skills/xiryu/SKILL.md` と README の導線を「標準／任意・探索」に階層整理しました。
- 要求レビューと実装〜v2 変更に対する平文チェックリスト vs 小さな DSFL の盲検比較 2 本を `research/` に記録し、[導入判断](dsfl-adoption.ja.md) と [requirements-first](../skills/xiryu/references/requirements-first.md) に反映しました。
- 配布アーカイブに同梱するソースの改行を、どのプラットフォームでも LF に統一しました（`v0.9.0` の Windows アーカイブでは `share/xiryu` に CRLF が含まれていました）。
- 公式サイトの日英ページ（`site/`）と手動公開ワークフローを追加しました。

## 更新時の互換性

- 既存の CLI コマンド、終了コード、`xiryu-evidence/v1`・`xiryu-diff/v1` の既存項目は維持されています。
- `install.sh`、`install.ps1`、Guard Action の既定の使い方・契約は変わりませんが、`xiryu --version` の出力は `xiryu 0.10.0` になります。
