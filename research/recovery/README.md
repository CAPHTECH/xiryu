# 実装から復元した仕様で、実装にもない要求を見つけられるか

[マイルストーン29](https://github.com/CAPHTECH/xiryu/milestone/29)。基点 v0.8.0、[事前計画](protocol.md)。
[抽出実験](extract/README.md) → [辞書更新の履歴と変異](editor/experiment.md) → [未使用の実障害](blind/README.md)。
[スキルでの使い方](../../skills/xiryu/references/recovery.md)。

**発見のきっかけにはなるが、実装の再現だけでは要求の正しさは決まらない。**
開発用9変異では入力と観測を固定して要求だけを加えると検出は3→4。入力・イベント列も併用すると8件。独立予測の実障害2原因では通常テストに1件追加できたが、修正版に対しても多数の仮説が外れた。要求の自動採用や新しい CLI は導入しない。

## 辞書更新の一例（#318、#319、#321）

実サービスの仕様を代弁しない。ここでは #321 が指定した対照実験のため、例の設計者として次の契約を採用する。実製品では判断者を開発者に戻す。

- 正常な最新要求は完了を受け付け、結果を書き込んでから表示する。
- 再要求、辞書の更新、取消で失効した完了は拒否する。表示も書き込みもせず、新しい結果を上書きしない。

[修正版](editor/editor.py) から [M1](editor/experiment.py) の置換で版照合だけを除いたものを元実装とする。
[実装記述](editor/implementation.dsl) と [要求案](editor/requirement.dsl) を別々に保持する。初稿が実装を再現しても、ユーザーの意図は未判定。
初稿と期待値を同じ実装から生成すると、古い表示を正解扱いする。これは履歴から復元した実製品の公開契約ではなく、意図的な対照例である。

|対象・出典|読解と仮説|実行した証拠・反証|例での判断と未確認条件|
|---|---|---|---|
|Editor.start、update → job_start、dict_update|1要求・1更新に限定。戻り値、開始済み、保留、版を観測|pair.json の valid と expired は開始直後の pending が同じ。後者は版が異なる|対応。実時計、複数回の版周回は範囲外|
|Editor.finish の M1、実装由来の exact テスト|世代さえ合えば古い完了も表示。テストも同じ誤りを含む|元実装は初稿に適合し、修正版と許容別実装が exact に反する。通常テスト U は更新なしの最終表示だけを assert し、更新後の正解を示さない|実装記録として保存。上の契約に反し、正解には採用しない|
|#321 の独立仮説と Editor.finish の版照合 → job_finish_and_ui_show|失効時は拒否し、正常完了を保護する|expired の3操作目は M1 で GUARD_FALSE。版照合を戻すと valid と expired とも成功|例の設計者が採用。全完了を禁止する blocked は正常例に反し却下|
|Editor.cancel、finish の events。M2、M7|取消後は無変更。保存義務は上の例の契約から導入|M2 は表示だけ成功、M7 は拒否して書く。4項目の状態だけでは両方見逃す|イベント列も採用。実ストレージの故障・再試行は未確認|
|更新後に自動で再要求する案|旧要求を破棄するだけか、新要求を自動で発行するか|update の直後、明示 start なしで最新結果が届くかを確認したい|独立根拠なしで保留。自動発行の成否を期待値や回帰検査に入れない|
|[OSS の公開テスト](blind/README.md) 番号0|既存テストは 10^101 の数字列を明示。後発の単位表記と競合|修正版ではそのテストが失敗|仕様変更を検出成功にしない。過去の公開例を未記載の数値へ外挿しない|

## 検査の順序

ビルド済みルートで Python 3.11 以上、CaDiCaL、Linux を使用する。

```sh
python3 -B research/recovery/editor/replay.py
python3 -B research/recovery/editor/experiment.py
python3 -B research/recovery/editor/followup.py
python3 -B research/recovery/blind/score.py
```

各スクリプトの終了0は期待した違反も含む検算成功。モデル単体は check で VERIFIED（0）。
diff は初稿から要求案への REMOVED（1）、distinguish は DISTINGUISHED（0）、capability の正常完了は SATISFIED（0）。
[同期と規則](editor/accepted.toml) は job.finish と ui.show を1操作に束ねる。非同期の完了通知はドライバーが明示的に配送する。
局所3モデルの forbid false では部品間の違反は見えない。辞書更新は保留中に独立に入る。
版ガードを戻すと SAFE（0、6状態）、外すと VIOLATION（1）。compose accepted→original は CHANGED（1）、最初の分岐は start→update→finish の3操作目。
masked は更新と取消を同期して競合を隠し SAFE、blocked は完了不能で BLOCKED（1）。
同一モデル比較は MATCH（0）、深さ1なら INCOMPLETE（3）、異なる状態列の比較はエラー（2）で判定なし。

[生成物](editor/fixture) を新規ディレクトリに再生成し照合する。逐次24ケース64操作の修正版は CONFORMS（0）、M1 は GUARD_FALSE（1）、復元後も元の結果と一致。
ドライバーは一つの要求だけを受け付ける。拒否された完了通知は未反映のまま保留し、次の取消は可能。表示の有無は ui_shown で観測し、唯一許された文字列 old 以外の表示はドライバーが IMPLEMENTATION_ERROR（1）として報告する。拒否時に別の文字列を表示する対照例も再生する。これは採点用の9変異には加えない。二世代と外部イベント列は別途 experiment.py で調べる。
完了順を明示した逐次実験なので、通知と表示の間の割込み、実際のスケジューラ、版再利用、探索外の順序には結論を出さない。
更新停止・公平な配送・処理完了を必要とする「いつか表示される」は未検証。
