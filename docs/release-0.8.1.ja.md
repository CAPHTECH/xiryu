# xiryu 0.8.1

逐次テストで、CLI が報告した違反を SDK が「失敗ケースがない」として読み取れない問題を修正しました。

## 影響するケース

実装が確実に有効な操作を拒否し、同じプローブの後続操作を環境の制約で実行できなかったとします。
その操作が実行全体で一度も適用されなければ、全体の判定は従来どおり
`CONFORMANCE_VIOLATED`（`NEVER_APPLIED`、終了コード1）です。
0.8.1 では違反の原因となったプローブにもその判定を記録します。
無関係な未完了ケースの理由は保持します。JSON スキーマに変更はありません。

ビルド済みのチェックアウトで次のコマンドを実行すると、[混在するケースの要求](../selftest/attribution/requirements.dsl)と実際の判定を照合できます。

```sh
python3 -B tests/test_selftest.py SelfConformance.test_mixed_probe
```

終了コード0は、拒否した例で違反（1）、受理した例で環境操作が未完了（3）になることを確認した結果です。
並行実行や他の入力は検査範囲に含みません。実装の再生には Python と同じバージョンのソースが必要です。

## レビュー手順

[テストと要求のレビュー](../skills/xiryu/references/adequacy-review.md)で、入力・観測・要求の不足と実装不具合を切り分けられます。
[自己検証の比較結果](../selftest/conformance/comparison.md)と[既存実装からの仕様復元の研究](../research/recovery/README.md)には、見逃しや追加検出がなかった条件も記載しています。
