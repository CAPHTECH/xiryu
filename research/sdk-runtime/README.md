# paymentの実装変更とPBTの再生

Linuxで[SDKの準備](../../sdk/README.md)を済ませてから、リポジトリのルートで実行します。TypeScriptは依存とdistをビルド済みにし、RustとKotlinはオフラインビルド用に依存を取得しておきます。Gradle、JDK、Swift、Go、Node、Cargo、CaDiCaLをPATHに置きます。

```sh
python3 -B research/sdk-runtime/run.py > /tmp/payment-runtime.jsonl
# 言語を限定する例
python3 -B research/sdk-runtime/run.py python typescript rust
```

一時コピーでSDKのpayment実装の上限判定と回数更新を個別に変更します。TypeScriptはservice.mjsに型注釈を加えた.mtsからコンパイルします。共通操作に絞った[モデル](retry.dsl)でcoverage探索（seed 7、8エピソード、深さ12）を行い、各言語で同じPlanのハッシュを得ました。[記録](results.jsonl)にはソースのハッシュ、ビルドと生成の時間、各条件3回の再生時間、停止位置を収録しています。

| 言語 | 原本の48操作の再生中央値（ms） |
|---|---:|
| Python | 225.93 |
| TypeScript | 230.61 |
| Rust | 204.24 |
| Go | 205.94 |
| Kotlin | 302.31 |
| Swift | 203.38 |

6言語とも原本と復元後は全操作に適合しました。上限を含むように変更すると8手目に `GUARD_FALSE`、回数更新を無効にすると6手目に `EFFECT_MISMATCH` が発生しました。いずれも最初のエピソードの retry_gateway_timeout で、各3回の違反内容は一致しました。復元後のソースハッシュは原本と一致しました。

再生時間はCLIとドライバーの起動を含み、ビルドを除きます。キャッシュやホスト負荷を統制していないため、言語の速度比較には使えません。検証したのは2種類の手動変異とSDKドライバーです。変更行の実行証明、他の業務システムでの有効性、通常テストとの差はこの測定の対象外です。追加検出力については[別の対照実験](../payment-mutation/README.md)を参照してください。
