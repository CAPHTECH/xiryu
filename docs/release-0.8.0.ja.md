# xiryu 0.8.0

決済と在庫のように、別々に記述した要求を組み合わせて検証できるようになりました。要求の変更によって可能になった操作列を調べ、同じモデルから実装を検査するテストも生成できます。

## 決済後に在庫を解放できてしまう例

[サンプル](../examples/composition)を含むチェックアウトのルートから実行します。

```sh
d=examples/composition
xiryu compose --json --graph "$d/system.toml"
xiryu compose --json "$d/system.toml" "$d/revised.toml"
```

1. 元のモデルは3状態・4遷移を探索し、SAFE（終了コード0）を返します。
2. 変更後のモデルとの比較は CHANGED（終了コード1）です。`delta.impact.first_divergence` を見ると、在庫確保、決済、在庫解放の3操作目で、元のモデルのガードが解放を防いでいたことが分かります。
3. [テスト生成と実装の検査](../skills/xiryu/references/composition.md#generate-implementation-tests)では、元のモデルから12ケースを生成します。正常例は24操作で CONFORMS、不具合を入れた例は GUARD_FALSE で違反を報告します。

## 利用条件

配布アーカイブのネイティブ CLI で合成と差分検証を実行できます。テスト生成と conformance には、同じバージョンのソースと Python を含む開発環境を使ってください。ケースごとに実装を初期化するため、使い捨ての環境で実行します。

SAFE は宣言したモデルの安全性に関する判定です。探索上限に達した場合は INCOMPLETE（終了コード3）です。生成したテストの成功が示す範囲は観測した逐次操作列に限られ、並行実行や未観測の状態は対象外です。
