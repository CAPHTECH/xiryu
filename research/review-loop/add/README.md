# SortedList の操作追加と未使用の変異

前回の SortedList v0.9.6 のモデルに、現在の範囲より小さい値、既存値、大きい値の
挿入を加えました。要求と入力は [sources.toml](sources.toml) と [extended.py](extended.py)
に記録しています。整合性は Python list と照合します。元の操作 extend でも update から
間接的に add が呼ばれていました。同名の DSFL 操作の不足と API 未到達には違いがあります。

## 結果

- ドライバーは元の34ケースで一致しました。追加3操作が SortedList.add に到達しました。
  別案は VERIFIED、CONFORMS、厳密な構造監査は FAIL です。
- 最初に add の変異を2件評価しました。1件目は通常テストで例外7件、2件目は
  アサーション失敗7件と例外1件が混在しました。両方とも除外し、併用スコアは未評価です。
  2件目で別案の EFFECT_MISMATCH が出たのは元の fill → extend でした。
  追加操作だけの効果とは言えません。
- 次にモデル、入力、通常テストを変更せず、別の読み取り系5関数を固定しました。
  bisect_left、bisect_right、count は現在の変異生成器で対象箇所がありませんでした。
  index は13件中先頭8件、__getitem__ は4件を実行し、各1件を実行エラーで除外しました。

| 方式 | 比較可能な10件での検出 |
|---|---:|
| 通常テスト | 1 |
| 元の DSFL | 0 |
| 操作と観測を追加した DSFL | 0 |
| 通常テストと追加案の和集合 | 1 |

[変異別の結果](outcomes.json)は実装の変異後の SHA-256 をキーにしています。
追加検出は0件、双方の見逃しは9件です。等価変異の判定はしていません。
同一プロジェクト内で選定後に開封した別関数の実験です。未知の実障害への一般化や、
操作追加だけの因果効果を示すものではありません。

## 再実行

[準備手順](../../oss-blind/reproduce.md) の Sorted Containers の履歴と
BLIND_PYTHON を使います。信頼できる上流の過去のテストを隔離環境で実行してください。
ビルド済みチェックアウトのルートで出力先を新規にします。

```sh
p=research/review-loop/add
python3 -B "$p/extension.py" "$w/sorted" "$w/add"
python3 -B "$p/holdout.py" "$w/sorted" "$w/held"
cmp "$p/outcomes.json" "$w/held/outcomes.json"
```

スクリプト内の評価はレビューを示す終了3、両スクリプトと一致時の cmp は終了0です。
評価中に使うプロジェクトとドライバーの一時コピーは終了時に消えます。
