# xiryu 0.15.0

AI がモデルを書く前提での導入導線の整理、契約ゲートの Grounding 検査、ワンショット要求監査 `check --audit`、`trace` コマンド群の完全ネイティブ Rust 化、証跡ブリッジ契約の明文化、および Swift / Swift Testing SDK の macOS arm64 堅牢化を取り込んだマイナーリリースです。既存の CLI コマンド、終了コード、JSON スキーマは後方互換で、破壊的変更はありません。

## 主な追加・改善

### AI ファーストの README 構成（`#454` / PR `#455`）

- `README.md` / `README.ja.md` のファーストビューを 60 秒クイックスタート起点に再構成しつつ、正直な保証範囲・制限事項・マーカー契約・`readme-demo` 出力をそのまま保持しました。

### `contract check` の Grounding ゲート（`#453` / PR `#456`）

- `xiryu-contract.toml`（`xiryu-contract/v1`）に `[contract.meta]`、`[contract.conformance]`（明示的 `--allow-exec` で実行）、`[contract.extracted_source]` を追加し、契約レポートに `grounding` 要約を含めるようにしました。

### `xiryu check --audit` と `--help` 整理・委譲境界の明示（`#452` / PR `#458`）

- 1 回の呼び出しで `check` / `capability` / `ambiguity` / `structure` / `meta` を横断実行するワンショット要求監査 `xiryu check --audit`（`xiryu-audit/v1`）を追加しました。
- `xiryu --help` を機能グループ別に整理し、`xiryu-forge/delegate.py` の委譲境界を明確化しました。

### 証跡ブリッジ契約の文書化とルート自己検証（`#366` / PR `#459`）

- `docs/evidence-bridge.en.md` を追加し、`SemanticProofInputDocument` の無損失契約と `codegraphen 0.17.0` 実機取り込み・保持項目の監査結果を記録しました。
- ルートの `xiryu-contract.toml` で waiver なしの契約に対する `[contract.meta]` ドッグフーディングを有効化しました。

### `trace` コマンド群の完全ネイティブ Rust 化（`#457` / PR `#460`・`#461`・`#462`）

- 逐次 `xiryu trace refine`、`xiryu trace attest`、`xiryu trace refine --concurrent`、および `xiryu trace --help` / グループ利用法エラーをネイティブ Rust で実装し、`trace` グループ全体を Python 非依存化しました。

### Swift / Swift Testing SDK の macOS arm64 堅牢化（`#244`・`#239` / PR `#463`）

- BoDD（`sdk/swift/bodd.toml`・`XiryuSpec.swift`・`XiryuImpl.swift`・独立 `XiryuTestingTests`）で境界を分離し、Swift 6 厳格並行性と `.macOS(.v13)` 互換のイベント駆動サブプロセス管理（`DispatchSourceRead`＋`terminationHandler`、`SIGTERM` → `SIGKILL` 昇格）を実装しました。
- `XIRYU_DRIVER` 上書き、パス限定ワークフロー `.github/workflows/sdk-swift-macos.yml`（macOS arm64 実機検証）、および `sdk/bridge.py` の `SIGTERM` 起動・再入・二重タイムアウト・予期せぬ `communicate()` 例外時の有界クリーンアップを追加しました。

## 更新時の互換性

- 既存の CLI コマンド、終了コード、`xiryu-evidence/v1`・`xiryu-diff/v1`・`xiryu-contract-report/v1`・`xiryu-guard/v1` スキーマは後方互換です。
- `xiryu --version` の出力は `xiryu 0.15.0` になります。
- `action.yml` および `contract/action.yml` は `version: v0.15.0` を指定して利用できます。
