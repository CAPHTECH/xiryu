# 事前条件: 平文チェックリストと小さな DSFL による要求の抜け・矛盾の検出

問い: 状態・操作順・権限・再試行・中断が関わる散文仕様書から、実装前に未決仕様（曖昧さ・抜け）と矛盾（要件衝突・到達不能）を洗い出すとき、小さな DSFL と `xiryu`（`check` / `ambiguity` / `capability`）を使う群 D は、平文のままチェックリスト／質問リストを作る群 P より多くの真の欠陥を見つけるか。誤質問と所要時間はどう違うか。

この文書は、対象仕様書・既知欠陥・各群の提案のどれも存在しない時点で書いた。

## 対象と既知欠陥

- 対象は2つの英語散文仕様書（各 120〜180 行程度、番号付き章・ルール ID 構成）。
  - A: 分散ジョブキューのリース、ハートビート失効、キャンセル、デッドレター、手動再投入
  - B: 段階的ロールアウト、カナリア昇格、凍結ウィンドウ、緊急ロールバック、承認失効
- 対象ごとに別の作成担当1名が `SPEC.md` と `answer_key.json` を作る。作成担当には比較する2群の手法を知らせない。
- 各仕様書にはちょうど14件の既知欠陥を入れる。
  - `contradiction_or_unreachable`: 章をまたぐ矛盾・到達不能 4件
  - `multi_step_ambiguity`: 複数手の操作順で結果が分かれる曖昧さ 6件
  - `direct_missing_case`: 直接的な抜け・境界条件 4件
- 各仕様書には、すでに仕様書で確定済みまたは意図的自由と明記した条項（ダミー、`decoys`）を4件入れる（誤質問検出用）。
- 正解一覧 `targets/{A,B}/answer_key.json` は `seal.py` で暗号化して `sealed.bin` に封印し、`freeze-targets.sha256` を記録したうえで平文ファイルを削除してから各群を開始する。

## 提案

- 各群3担当（P1〜P3, D1〜D3）。全員同じモデル、完全に独立した新規会話。1担当が A と B の両方を分析する。
- 両群とも読める仕様は `targets/A/SPEC.md` と `targets/B/SPEC.md` のみ。`research/`、`docs/dsfl-adoption.ja.md`、他の担当のフォルダは閲覧禁止。
- 予算上限: 1仕様書あたり最大18件の指摘を共通スキーマの `findings.json` で提出する（`validate.py` で検証、超過は不可）。
- 群 P: 平文精読と構造化チェックリストのみ。`xiryu` CLI の実行および `.dsl` / `.xry` ファイルの作成は禁止。
- 群 D: 仕様書の約束だけを小さな宣言的 DSFL（1仕様書 20〜60 行目安）に落とし、ビルド済み `xiryu` の `check` / `ambiguity` / `capability` を実行し、仕様書の精読と合わせて同じ `findings.json` を提出する（モデルファイルは `models/` に保存）。`findings.json` の本文には仕様書の用語とルール番号のみを使い、`.dsl` 変数名や `xiryu` コマンド名を書かない。

## 盲検採点

- 全6担当の提出を `freeze-proposals.sha256` で固定した後、`sealed.bin` を復号する。
- `blind_prepare.py` で許可キーのみを抽出し、万一のツール特有の語（`xiryu`, `DSFL`, `.dsl`, `VERIFIED`, `DIVERGENT`, `NO_DIVERGENCE`, `SATISFIED`, `UNSATISFIED`）を伏せたうえで、固定シード `20261224` で A・B 独立にシャッフルし、`S1..S6` として匿名パケットを作る。
- 独立した採点担当（`Judge-A`, `Judge-B`）が `SPEC.md`・`answer_key.json`・匿名パケットを読み、各指摘を次の4分類に判定する。
  - `HIT`: `answer_key.json` の特定欠陥 `id` の本質を捉えている（同一 `matched_gt` の1件目）。
  - `DUPLICATE`: すでに `HIT` とした同じ `matched_gt` を指す2件目以降。
  - `BONUS_VALID`: `answer_key.json` にはないが、`SPEC.md` の条文に照らして実際に未決または矛盾している具体的な欠陥。
  - `FALSE_ALARM`: 仕様書で既に確定済み（`decoys` を含む）、意図的自由と明記済み、条文の誤読、または具体性のない一般論。

## 指標と読み方

- 主指標: A と B を合わせた既知欠陥の検出数（`planted_hits`、最大28件）の担当別値。
- 副指標: 欠陥カテゴリ別の検出数（`contradiction_or_unreachable`, `multi_step_ambiguity`, `direct_missing_case`）、`BONUS_VALID` 数、有効指摘合計（`planted_hits + bonus_valid`）、`FALSE_ALARM` 数、適合率（`(planted_hits + bonus_valid) / total_submitted`）、群ごとの和集合、所要秒数、D 群の DSFL 行数。
- 読み方: D の全3担当が P の全3担当を上回れば「増加を観測（`increase observed`）」、全3担当が下回れば「減少を観測（`decrease observed`）」、それ以外は「差は判断できない（`no difference established`）」。副指標にも同じ規則を使うが、結論は主指標で書く。有意差・同等性は主張しない。

## 既知の制約

- 仕様書、既知欠陥、各群の提案、採点はすべて AI による作成・判定。実プロジェクトの要求文書や人の議論とは分布が異なる。
- 2題材・各群3担当のため、統計的有意差や他領域への一般化は主張しない。
- サブエージェント実行環境の背景情報やモデルの事前学習知識は完全には排除できない。
