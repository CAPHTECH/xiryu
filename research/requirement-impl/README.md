# 仕様から実装・仕様変更まで行う場合の平文手順と DSFL の比較

**この題材では差は確認できなかった。** 散文仕様書（v1）から実装し、続けて仕様変更（v1 → v2）を適用したうえで、
封印した受け入れテスト48件を実行したところ、平文＋`unittest` 群 P は **47・47・47件**、小さな DSFL＋`xiryu` 群 D は
**47・47・47件**合格した。事前に決めた読み方では、主指標・全副指標とも「差は判断できない」。

**さらに全6担当が落ちた唯一の1件（`test_v2_regression_08`）は、ベンチマーク側の矛盾だった。**
v1 のステークホルダー決定 `V1_D4` は「`CANCELLED` を含むどのマイルストーンでも `PENDING` 以外があれば `cancel_escrow` は
`InvalidStateError` を送出する」と明記しているのに、`reference_v2.py:574` は `cancel_milestone` 後の
`cancel_escrow` を許すよう条件を緩め、`CHANGE_v2.md` にも `decisions_v2.json` にも書かなかった。
全6担当が `V1_D4` を忠実に守って不合格になった。凍結した採点結果（47/48）は改変せず、そのまま報告する。

[事前条件](protocol.md)、[各ブリーフ](brief/)、検証・採点・集計スクリプトは題材作成前に固定した（[1](freeze-design.sha256)）。
正解一式（[sealed.bin](sealed.bin)）と v2 公開資料（[sealed_v2_public.bin](sealed_v2_public.bin)）を封印し（[2](freeze-targets.sha256)）、
[v1 成果物](freeze-v1.sha256)と[v2 成果物](freeze-v2.sha256)を順に凍結してから開封・採点した。

## 方法

- 題材: **Escrow & Milestone Settlement Engine**（Python 3.13 標準ライブラリのみ、比較手法を知らない作成担当1名が作成）。
  - [SPEC_v1.md](targets/escrow/SPEC_v1.md)（124行、30ルール）＋[api_v1.py](targets/escrow/api_v1.py): マイルストーン作成・提出・承認・自動解放・紛争凍結・仲裁裁定・キャンセル。隠し決定6件（`V1_D1`〜`V1_D6`）。
  - [CHANGE_v2.md](targets/escrow/CHANGE_v2.md)（61行、14ルール）＋[api_v2.py](targets/escrow/api_v2.py): 留保金（holdback）、部分キャンセル、仲裁人交代＋クーリングオフ。隠し決定4件（`V2_D1`〜`V2_D4`）。
- 各担当（P1〜P3, D1〜D3）は同一会話で **v1 質問（上限12問）→ 匿名回答 → v1 実装 → 凍結 → v2 質問（上限8問）→ 匿名回答 → v2 更新 → 凍結** を実施。
- 質問は匿名化・シャッフル（v1: seed `202612241`、v2: seed `202612242`、ツール名等のマスク件数は全担当・両段階とも0件）し、独立したステークホルダー担当が**聞かれた論点だけ**を回答した（[qa_audit.json](qa_audit.json)）。
- 採点は主観を排し、封印した [acceptance_v1.py](targets/escrow/acceptance_v1.py)（24件）と [acceptance_v2.py](targets/escrow/acceptance_v2.py)（24件）を別プロセスで自動実行（参照実装は 24/24・24/24 合格、[grid.json](grid.json)）。

## 結果

|指標|P1|P2|P3|D1|D2|D3|事前規則での読み|
|---|---:|---:|---:|---:|---:|---:|---|
|受け入れテスト合格（最大48）|47|47|47|47|47|47|差は判断できない|
|├ `v1_explicit`（12）|12|12|12|12|12|12|差は判断できない|
|├ `v1_decision`（12）|12|12|12|12|12|12|差は判断できない|
|├ `v2_regression`（8）|7|7|7|7|7|7|差は判断できない|
|├ `v2_explicit`（8）|8|8|8|8|8|8|差は判断できない|
|└ `v2_decision`（8）|8|8|8|8|8|8|差は判断できない|
|解放した隠し決定（最大10）|10|10|10|10|9|10|差は判断できない|
|未質問決定テストの失敗|0|0|0|0|0|0|差は判断できない|
|明示・質問済み・回帰の失敗|1|1|1|1|1|1|差は判断できない|
|質問数（v1 / v2）|12 / 8|12 / 8|12 / 8|12 / 8|12 / 8|12 / 8||
|経過秒数（v1 / v2 / 合計）|584 / 569 / 1153|604 / 570 / 1174|574 / 592 / 1166|592 / 620 / 1212|659 / 586 / 1245|609 / 640 / 1249||
|`service.py` v2 行数（空行除く）|917|820|877|828|782|824||
|`test_service.py` v2 行数（空行除く）|810|819|727|610|619|501||
|DSFL 行数（空行除く / ファイル数）|0|0|0|300 / 6|339 / 9|411 / 10||

集計の正本は [results.json](results.json)。

### 観察されたこと

- **D2 が `V1_D6` を聞き漏らしたが実装は一致**: D2 は v1 の紛争中の全体凍結（`V1_D6`）を質問せず9/10件の解放だったが、保守的に全体凍結を実装したため `v1_decision` テストは12/12合格した。
- **時間とコード量**: D は 300〜411 行の DSFL（6〜10ファイル）を書き、合計所要時間は平均 +6.1%（1,235秒 vs 1,164秒）。一方で `test_service.py` は D の方が短い傾向（501〜619行 vs 727〜819行）。
- **`test_v2_regression_08` の矛盾**: 全6担当が `V1_D4` に従って `cancel_milestone("m2")` 後の `cancel_escrow` を `InvalidStateError` で拒否した。`reference_v2.py:574` が `ms["status"] not in ("PENDING", "CANCELLED")` と無断で緩めていたことによるもので、**仕様と全決定を基準にすると全6担当が実質 48/48 相当**だった。
- **Python 3.13 `@dataclass` と動的インポート**: P2 の `v1/service.py` は `from __future__ import annotations` と `@dataclass` を併用しているため、`sys.modules[name] = mod` なしの `importlib.util.spec_from_file_location` では読み込みに失敗する。`acceptance_v1.py` / `acceptance_v2.py` は `sys.modules` へ登録していたため採点は問題なく動いた。

## 読み方と限界

- **今回も天井に張り付いた**: 両群とも「実装前に質問を出してよい」と明示され、十分な質問枠（v1: 12問、v2: 8問）を与えられたため、P も D も実装前にほぼ全件（9〜10/10）の隠し決定を解放できた。質問を省略しがちな実開発の挙動や、複数リポジトリに仕様が散らばる規模での差は測れていない。
- 1サービス（v1 + v2）、各群3担当、すべて AI が作成・実行・回答した。統計的有意差も同等性も主張しない。トークン消費は本ハーネスでは未計測（経過秒数と行数のみ記録）。
- 経過秒数は各段階の並列起動から完了通知までの壁時計時間で、回答待ちの共通時間を含む。
- 比較手法を伏せていても、サブエージェント実行環境の背景情報や事前学習知識の影響は完全には排除できない。

## 再現

オフラインのハッシュ検証・受け入れテスト再実行・集計再現:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py -p test_requirement_impl.py
```

採点と集計の直接実行:

```sh
python3 -B research/requirement-impl/evaluate.py research/requirement-impl/targets research/requirement-impl/proposals
python3 -B research/requirement-impl/summarize.py \
  research/requirement-impl/grid.json \
  research/requirement-impl/qa_audit.json \
  research/requirement-impl/timing.json
```
