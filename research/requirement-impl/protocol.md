# 事前条件: 仕様から実装・変更まで行う場合の平文手順と DSFL の比較

問い: 未決仕様・章間矛盾を含む散文仕様書（v1）からコードを実装し、続けて仕様変更（v1 → v2）を適用するとき、「小さな DSFL と `xiryu`（`check` / `ambiguity` / `capability` / `diff` / `conformance`）を挟む群 D」は、「平文仕様と `unittest` で通常どおり実装する群 P」より、封印された受け入れテスト（48件、決定論的自動採点）に多く合格するか。失敗の原因（未質問の勝手な解釈 vs 実装・読み違いの誤り）と費用はどう違うか。

この文書は、題材・仕様・テスト・各群の提案のどれも存在しない時点で書いた。

## 題材と封印

- 題材は **Escrow & Milestone Settlement Engine**（1サービス、v1 と v2 変更の2段階、Python 3.13 標準ライブラリのみ）。
  - v1: 買い手・売り手・仲裁人・注入時計によるエスクロー、マイルストーン提出、レビュー期限での自動解放、紛争凍結、仲裁裁定、買い手キャンセル。隠し決定6件（`V1_D1`〜`V1_D6`）。
  - v2: 留保金（holdback）、部分キャンセル、仲裁人交代＋クーリングオフ期間を追加。隠し決定4件（`V2_D1`〜`V2_D4`）。
- 独立した作成担当1名（比較する2群の手法は非開示）が、公開資料（`api_v1.py`, `SPEC_v1.md`, `api_v2.py`, `CHANGE_v2.md`）と正解一式（`decisions_v1.json`, `decisions_v2.json`, `reference_v1.py`, `reference_v2.py`, `acceptance_v1.py`, `acceptance_v2.py`）を作る。
- 作成後、正解一式を `sealed.bin` に、v2 公開資料を `sealed_v2_public.bin` に暗号化して封印し、平文を削除して `freeze-targets.sha256` に固定する。

## 公平な質問ラウンド（Stakeholder Oracle）

- 各担当は実装前に、ステークホルダーへ任意の質問（`questions.json`）を出せる。上限は v1 が12問、v2 が8問（0問でも可）。
- 全6担当の質問を匿名化・シャッフル（v1: seed `202612241`、v2: seed `202612242`）し、独立した Stakeholder 担当が封印済みの `decisions_v{1,2}.json` と照合して、**実際に聞かれた論点だけ**を回答する。
- 聞かれていない隠し決定は一切漏らさない。仕様書で確定済みの点や実装自由の点もそのまま返す。

## 提案（各群3担当、同じモデル）

- 群 P（P1〜P3）: 平文精読 + 任意質問 + `service.py` + `test_service.py`（`unittest`）。`xiryu` CLI および `.dsl` / `.xry` は使用禁止。
- 群 D（D1〜D3）: 小さな宣言的 DSFL + `xiryu`（`check` / `ambiguity` / `capability` / `diff` / `conformance`）+ 任意質問 + `service.py` + `test_service.py`（`unittest`）。
- 全担当が同じ会話で v1（質問→回答→実装・検証→凍結）から v2（公開→質問→回答→更新・検証→凍結）まで継続して担当する。

## 採点（決定論的自動テスト 48件）

`acceptance_v1.py`（24件）と `acceptance_v2.py`（24件）を、各担当の `v1/service.py`・`v2/service.py` に対し別プロセスで実行する。

- `v1_explicit`（12件）: `SPEC_v1.md` に明示されたルール・境界・複合遷移
- `v1_decision`（12件）: `V1_D1`〜`V1_D6` の各決定につき2件
- `v2_regression`（8件）: v2 で壊れやすい v1 不変条件の回帰
- `v2_explicit`（8件）: `CHANGE_v2.md` に明示された新機能と相互作用
- `v2_decision`（8件）: `V2_D1`〜`V2_D4` の各決定につき2件

## 指標と読み方

- 主指標: 48件中の総合格数（担当別）。
- 副指標: 5バケット別の合格数、質問で解放できた隠し決定数（最大10件）、失敗の内訳（`unasked_decision_failures`: 未質問の隠し決定テストの失敗 / `asked_or_explicit_failures`: 明示要件・回帰・質問済み決定テストの失敗）、質問数、所要秒数、実装・テスト・DSFL 行数。
- 読み方: D の全3担当が P の全3担当を上回れば「増加を観測（`increase observed`）」、下回れば「減少を観測（`decrease observed`）」、それ以外は「差は判断できない（`no difference established`）」。有意差・同等性は主張しない。

## 既知の制約

- 題材・仕様・隠し決定・参照実装・受け入れテスト・回答・提案はすべて AI が作成する。1サービス（v1+v2）、各群3担当。
- 比較手法を伏せていても、サブエージェント実行環境の背景情報やモデルの事前学習知識は完全には排除できない。
