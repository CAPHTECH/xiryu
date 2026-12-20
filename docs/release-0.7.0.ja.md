# xiryu 0.7.0 公開用メモ

0.6.0 以降、実装を検査した結果から、次に確認する要求・入力・観測を選べるようになりました。自動生成した案は候補のまま残り、利用者が採否を決めます。

## 利用の流れ

1. [通常テストの不足](structure-source.ja.md#通常テストと観測の不足)を `test source --unit-gaps` で調べます。Python の同一プロセスで観測した呼び出しと、固定ケース・構造検査・PBT で試した入力を比較します。未計測と未試行を区別してください。
2. 利用者の AI が入力、操作列、正常応答、拒否、入力消費などの観測案を作ります。別案のドライバーとモデルを再検査し、`--read-review DIR --focus decision` で保留理由を確認します。出典や業務上の妥当性は人が確認します。
3. [実装変異](implementation-mutation.ja.md)では Python と Rust の実装に対して通常テスト・固定 Plan・PBT の検出集合を比較できます。`--verify-target` で実行対象を確認し、`--holdout-lines` で選択に利用しない変異を予約できます。Python の生存変異は `test source --explain-survivors` で別途追跡できます。
4. [逐次 Plan の分析](../skills/xiryu/references/test-plans.md#reviewing-adequacy)では実行済みの状態・遷移・操作順と到達可能な範囲を比較できます。`guide --strategy adequacy` は予算内で追加候補を選び、`reduce` は明示した探索ケースだけを試験的に削除します。既存ケースの削除は引き続き `compare` で保留します。
5. [複数の反例を収集](../skills/xiryu/references/test-plans.md#triage-independent-pbt-runs)するには `test triage --runs N` を使います。シードごとに独立して PBT を実行し、再現した違反をまとめます。`findings.json` の各実行結果には未確認の違反も残ります。同じ不具合が複数の違反として現れることがあります。通常テストの計測結果を [`--unit-review DIR`](../skills/xiryu/references/test-plans.md#guide-pbt-from-unit-gaps) で指定すると、未観測の呼び出しに関連する操作や順序を優先できます。
6. [保存した診断と反例](../skills/xiryu/references/test-plans.md#read-findings-with-a-review)を `test source --read-review DIR --triage RUN --focus findings` で確認できます。再現した反例、未確認の実行、要求の保留理由を区別します。

## 配布と互換性

ネイティブの検証は配布アーカイブから実行できます。`test` 系コマンドには同じ版のビルド済み checkout と Python が必要です。インストール済みバイナリから利用する場合は `XIRYU_HOME` に checkout の絶対パスを設定してください。信頼できる対象を使い捨て環境で実行してください。コピーは外部への副作用を隔離しません。既存 SDK の通信仕様と Plan v1 は維持しています。

## 研究で確認できた範囲

[OSS の時系列追試](../research/ordered/README.md)では、ordered-set は比較可能な変更がなく、python-dotenv の7変更では通常・誘導・混合の追加検出が各0件でした。旧版ですでに観測していた空白の扱いの差は、後の1修正で解消しました。

[操作順の人工変異6件](../research/unit-gaps/README.md)では、通常の PBT と誘導ありがともに24シードの合計で全件を検出しました。延べ検出は通常48/144、誘導あり40/144でした。未観測の入力を優先すると、ほかの入力を含む操作順の検査が減る場合があります。

[more-itertools](../research/independent/README.md) の事前固定した検査は比較可能な4件のうち追加検出0件で、開封後に要求を補った回帰検査では4件を検出しました。[boltons](../research/boltons/README.md) の時系列追試でも追加検出は0件でした。標本数と対象 API に制限があり、未知の不具合の検出率が上がるとは言えません。未観測の入力分類は、追加検査を検討するための手掛かりです。

[要求の十分性に関する13実験](../research/requirement-sufficiency/README.md)から、利用者の AI が期待する効果を明示し、別の経路でも同じ要求を再検査する手順をスキルに加えました。multidict の Python 実装では、辞書の型をまたぐ追加で実修正1件に対応する差を確認しました。経路を揃えた直接検査でも同じ差が出ました。`test source` の要約では保留理由が空の場合にも手動確認が必要と表示します。終了コードと JSON の判定は従来どおりです。
