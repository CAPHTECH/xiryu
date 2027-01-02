# DSFLで実装を検査する実験

日常の使い方は[状態を持つPBT](../docs/stateful-pbt.ja.md)と[要求の診断](../docs/requirement-diagnosis.ja.md)を参照してください。実行入口は `xiryu conformance` と `xiryu test` です。このディレクトリには比較用の実装、実験手順、測定結果を置きます。CLIの実行に研究用のアーカイブや外部の変異生成ツールは不要です。

[別の未見標本での list 検査の再測定](unseen-lists-2/README.md)では、確認した11件のうち、現在の版が提案する検査が3件、M39 の時点の検査が1件を識別しました。例外の派生クラスを失敗とする誤検出と、候補が出なくなる継承の形も見つかりました。

[未見の OSS 修正での list 検査の評価](unseen-lists/README.md)では、確認した5件のうち、提案された検査が1件、提案の有無を問わなければ2件を識別しました。どちらも浅いコピーの修正です。

[CPython UserList の5変更](userlist/README.md)では、確認した2件のうち、追加検査が開始版で差のあったスライスの型を識別し、浅いコピーによる変更の波及を見逃しました。M38 で追加した検査は、この既知の1件を回帰例として識別します。

[FrozenList と BoxList の list 比較](list-comparison/README.md)では、47組で生成した4操作の検査が、直接再現した BoxList の修正4件をすべて見逃しました。

[別の OSS 2件での検査候補の横断評価](cross-project-checks/README.md)では、事前に指定した5操作の保留分を含めても4件の修正を識別できませんでした。

[境界値と操作列の検査](sequence-holdout/README.md)で開発用の3件を再現し、未見の2件を見逃した理由を確認しました。

[固定の Python テスト候補を未見の修正で評価](candidate-holdout/README.md)し、直接再現できた3件を見逃した理由を調べました。

[修正を伏せた SortedDict の評価](blind-dict/README.md)では、値ビューの列挙だけでは count の不具合を見逃しました。

[既知の修正2件で差分再生と直接検査を比較](paired-replay/README.md)し、両方の版を照合する追加費用を測りました。

[合成的検証と全探索の比較](compositional/README.md)では、独立成分、相互依存、変更時の再利用、抽象反例、影響分析、過去の修正の6例から、どの検査を省けるかを調べました。

[担当交代後の契約の再利用と費用](continuous-verification/protocol.md)は、通常テスト・平文の判断記録・機械検査を伴う契約を比較する事前計画です。採否は未判定です。

[変更依頼の独立レビュー](independent-interpretation/protocol.md)では、平文と操作列の比較条件を定めました。人による回答時間と採否は未確認です。

関連する再現例では、[決済の見逃し](payment-adequacy/README.md)、[記事公開の要件変更](composition-change/README.md)、[合成と部分観測の限界](composition-limits/README.md)、[既存テストと実装照合の費用](contract-adoption/README.md)を個別に調べています。いずれも担当交代の比較には含めません。

[決済実装を再実行する比較](contract-gate-live/README.md)と[証跡の取込後の差](evidence-retention/README.md)では、固定ログの限界と変更後に再検査する理由を調べています。

これまでの結果を CI とエージェントでの使い方にまとめた[導入判断](../docs/dsfl-adoption.ja.md)があります。

- [モデルに書いていない値の誤り](ignored-values/README.md) では、DSFL の検査が見逃した34件について、1回の実行の前後で値を比べる検査を試しました。追加の検出は0件で、29件は誤りが現れる入力や操作列を試していませんでした。
- [プロジェクト専用アダプターと LSP の接続設計](project-adapter/README.md) では、API 一覧と実際の呼出し記録を既存のテスト結果に対応付け、判定列を DSFL で検査できます。
- [作る前に小さなモデルで要求を固める](requirement-first/README.md) では、xiryu 自身の3領域で、文書が決めていない入力を探して実物と照合しました。実際の開発で工程ごとの発見と手間を記録した[評価計画](requirement-first/protocol.md)もあります。
- [平文チェックリストと小さな DSFL による要求の抜け・矛盾の検出](requirement-blind/README.md) では、封印した既知欠陥28件を含む散文仕様書2件で、平文チェックリスト群（25・25・23件）と DSFL + xiryu 群（23・24・24件）を盲検比較しました。差は確認できませんでした。
- [仕様から実装・仕様変更まで行う場合の平文手順と DSFL の比較](requirement-impl/README.md) では、Escrow エンジンの v1 実装と v2 変更を匿名質問ラウンド付きで比べ、封印受け入れテスト48件で両群とも 47・47・47件でした（唯一の1件は `reference_v2.py` 側の `V1_D4` 違反）。差は確認できませんでした。
- [複数ファイル・複数ランタイムを跨ぐ v1→v2 契約ゲート評価](contract-gate-v2/README.md) では、TypeScript BFF × Python API の合成 5 シナリオで通常テスト（Arm A）、`xiryu contract check --base-ref`（Arm B）、`codegraphen` 併用（Arm C）を比べ、Arm B が無断緩和・仕様単独変更・ログ項目改名を誤警報なしで検出したこと（コード単独変更は素通り）、Arm C がコード単独変更も検出した一方、無害な内部ヘルパー整理で `unmodeled_code_boundary` 1件を出したことを確認しました。
- [セキュリティ検証ユースケースの実効性・限界・費用評価（#406）](security-eval/README.md) では、M1〜M3（コード BOLA/TOCTOU・mock-trap・複数社 API・OpenAPI・K8s RBAC/AWS IAM・ガバナンス改ざん）の合成 18 ケースを計測し、欠陥検出 `9/9`・フェイルクローズ `2/2`・正常対照誤警報 `0/4` に加え、暗黙情報流・モデル外 SQLi・ログ未記録バイパスの盲点 `3/3`（設計通り exit `0` 素通り）と既存ツールとの棲み分けを記録しました。
- [手続き的並行処理 DSFL と原子性の仮定（#316）](procedural-concurrency/README.md) では、有限・固定プロセス数の手続き記述を `.xry` へ変換する隔離 PoC で Peterson の 3 条件（10 / 20 / 32 状態）と逆順反例・原子性解除診断・独立 AST BFS 照合（変異注入 3/3 検出）を再現し、本番 CLI への組み込みを見送る判断と残課題を記録しました。
- [DSFL を中心にしたテスト構成](dsfl-centered/README.md) では、決済と承認の2サービスに伏せた誤り48件で、DSFL 中心とユニットテスト中心の構成（各3担当）を比べました。どちらもほぼ全件を見つけ、差は判断できませんでした。
- [独立モデルとの毎手照合と普通のテスト](model-oracle/README.md) では、pydash の後の修正202件（機能追加なども含む）を封印し、公開文書だけから書いた pytest と独立モデルを比べました。検出数にも誤警報にも差を確認できませんでした。
- [条件一覧と未知の不具合の検出](condition-detection/README.md) では、TOML Kit の後の修正76件（機能追加なども含む）を封印し、通常群と条件一覧群の各3担当が同じ予算で見つけた件数を比べました。増加は確認できませんでした。
- [到達情報の有無を比較する](reach-blind/README.md) では NetworkX の最短経路を使い、目標に届くことと過去の修正を検出することを分けて測りました。
- [指定した発生条件まで実行できたか](reach/README.md) では操作列、引数、事前状態と結果を照合し、既知3件を追試します。
- [対応表なしで観測関係を提案する](auto-relations/README.md) では xiryu 自身の判定を照合し、anytree と treelib の過去の修正で追加検出を評価しました。
- [観測関係の候補を調べる](relations/README.md) では7種類の関係を検査し、モデルの反例と実行ログの不一致を分けて報告します。独立評価には NetworkX を使いました。
- [同じ状態の観測を照合する](observation-relations/README.md) では、キーの存在と値の復元を区別し、別のOSSで逆引きとビューの追加効果を調べます。
- [OSSの組み合わせ探索の盲検評価](blind-interactions/README.md) は通常検査への追加効果を同数の対照列と比較し、修正前後に残る警告を別に検証します。
- [複数の要求が重なる操作列](interactions/README.md) では、残った義務と後続の停止が重なるケースを探索し、全体と個別の判定のずれを再現します。配送例では組み合わせを優先したときの検出喪失も測りました。
- [仕様復元と要求不足の発見](recovery/README.md) では、実装から復元した記述と要求案を分け、辞書更新・非同期完了と OSS の過去の修正で追加検出と誤警報を調べました。
- [要求の十分性を検査する研究](requirement-sufficiency/README.md) は、要求を満たしながら候補の性質を破る実行と、制約を強めて失う必要な実行を比較します。[識別情報と観測の実験](requirement-sufficiency/conclusions.ja.md)では正当な複数発送と二重発送の違いを調べました。
- [API 間の関係を使った検査](requirement-sufficiency/relations/README.md) では、multidict の型をまたぐ一括追加と逐次追加を比較し、直接検査で同じ操作経路を通す追試も行いました。
- [観測差に応じた追加検査](requirement-sufficiency/adaptive/README.md) では、同じモデル状態に至る2列に続けて実行する操作を生成し、通知とキャッシュで比較します。
- [通知の実行中に操作を挿入する実験](requirement-sufficiency/insertion/README.md) は、同期再入・解除・再登録の時点を変え、呼び出し上限と登録枠への影響を調べます。
- [未検査の組み合わせの提案](requirement-sufficiency/pairs/README.md) は、単独で試した条件を組み合わせた操作列を生成し、pyee の履歴で乱択・単一値優先と比較します。
- [要求の観点漏れの診断](requirement-sufficiency/perspectives/README.md) は Blinker の通知処理について固定チェックリストとモデル・観測・実行の差を使う方法を比較します。
- [状態遷移OSSの盲検比較](requirement-sufficiency/blind/README.md) は AI の案、Hypothesis、xiryu を同じ列数で比較し、開封後の4例を別集計します。
- [操作列を事前に固定した時系列比較](ordered/README.md) は通常・誘導・混合の探索を比較し、旧版の時点で観測した差も別に追跡します。
- [OSS の修正履歴による評価](oss-blind/README.md) では旧版で固定した検査を修正前後の両版に実行します。
- [要求改善の独立評価](mutation-holdout/README.md) は候補選択から外した実装変異で検出の増減を測ります。
- [paymentの追加検出力](payment-mutation/README.md) は通常テスト、固定Plan、併用を同じ変異で比較します。
- [状態を持つ探索](stateful-pbt/README.md)、[探索の誘導](guided-pbt/README.md)、[探索方法の比較](pbt-review/README.md) は、予算や探索方法による差を調べます。過去の測定を再現するときは各実験の固定版を使用してください。
- [観測の見直し](observation/README.md) は、実装の差を要求や観測の見直しにつなげる実験です。採用には業務上の判断が必要です。
- [再提案で消えた操作列の保持](plan-retention/README.md) は、cachetools と SortedSet の過去の修正で保留・統合の効果と限界を調べます。
- [AIへの診断情報と操作選択](ai-blind/README.md) は、cachetools の過去の不具合1件について、実装から再提案までの5条件で追加検出と見逃しを比較します。
- [SDKの実行確認](sdk-runtime/README.md) は6言語で同じ操作列を再生し、実装を変えたときの判定と復元を確認します。
- [xiryu 自身の追加検出力](selftest-feedback/README.md) は、実装コードを変異させて既存の検査と新しい自己テストの差を測ります。

同じ不具合を複数言語に移植した場合は、独立した不具合の種類を増やして集計しません。いずれも対象例と実行した操作列に限った測定です。
