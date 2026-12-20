# 再提案で失われる操作列の保持

[事前条件](protocol.md)に沿って、AIが選ぶ初案・再案を固定し、初案を残す場合と再案に消失ケースを加える場合を比較した。自動採用は行わない。成功条件は親で適合違反、対応する修正版で適合し、両版とも2回の再生が一致すること。各案の判定は最初の違反で止まる。

## 前回の見逃しを再現

[cachetools](../ai-blind/README.md) の条件 E、シード19の初案は TTL 0 の上書きの誤りを検出した。再案は見逃した。`test plan compare` は終了3で2列を消失と判定し、`--retain` の4列で再検出した。修正版は3案すべて適合した。これは開発に使った既知事例である。

## 別の OSS での結果

Sorted Containers v2.4.0 上で同じローカルモデルに5操作×2列を選ばせ、診断と未検査の操作対から再考させた。以前の SortedList とは別の SortedSet を使用した。シードとモデルは前回と同じ。プロンプトは [generate.py](generate.py) にある。対象コードや通常テストを入力した前回とは直接比較できない。修正差分と採点結果は AI に提示していない。調査者は修正の題名を見て対象を選んだ。

| 過去の修正 | 初案 | 再案 | 消失時に初案維持 | 消失分を追加 |
|---|---:|---:|---:|---:|
| [集合の破壊的和](https://github.com/grantjenks/python-sortedcontainers/commit/94b7d8f6e1e3514db0a315e840677c1d99f0bf98) | 0/3 | 1/3 | 0/3 | 1/3 |
| [逆向きの差集合](https://github.com/grantjenks/python-sortedcontainers/commit/01242ace85227018708c6d81f742d330a74fc244) | 0/3 | 0/3 | 0/3 | 0/3 |

- 分母は同じ不具合に対する3シード。7と31は初案と再案が同じで、19のみ2列とも入れ替わった。このとき統合案は10操作から20操作に増える。初案を維持するだけでは新たな検出も失う。
- シード19の再案 AAACE は 0 を追加・削除してから別名を介して |= を行う。古い実装は同じ集合を更新せず、元の変数の観測が食い違った。
- どの案も reverse を選ばなかった。別予算の全64組では逆向きの差集合を再現した。先の集合和修正では全64組は修正版でも別の違反を示したため、この対照を集合和の検出成功には数えない。
- 検査対象は2要素の在否と reverse の結果のみ。短い列を保持しても未検査 API の到達や一般的な検出率向上は保証できない。既存単体テストの追加検出力はこの別標本では未測定。

## 保存した操作列を再採点

ビルド済みモノレポのルートから実行する。信頼するローカルの OSS リポジトリを使う。古い Sorted Containers は Python 3.9.25 で実行した。初回は Python 3.9 が match 構文を読めず、既存の互換アダプターに切り替えた。起動エラーを検出に含めていない。

```sh
export XIRYU="$PWD/xiryu-forge-rs/target/release/xiryu"
export PY39=/absolute/path/to/python3.9
export PYTHONPATH="$PWD/research/ai-blind"
study="$PWD/research/plan-retention"
(
  export CACHE_REPO=/absolute/path/to/python-sortedcontainers
  cd "$(mktemp -d)"
  bash "$study/prepare.sh"
  cp "$study/frozen.jsonl" .
  sha256sum -c "$study/freeze.sha256"
  python3 -B "$study/score.py"
  cmp results.json "$study/results.json"
)
(
  export CACHE_REPO=/absolute/path/to/cachetools
  cd "$(mktemp -d)"
  bash "$PYTHONPATH/prepare.sh"
  cp "$PYTHONPATH/frozen.jsonl" .
  sha256sum -c "$PYTHONPATH/freeze.sha256"
  python3 -B "$study/cache_replay.py"
)
```

AI 生成をやり直す場合は Sorted Containers の prepare.sh 実行後にコピーの代わりに [前回の GGUF 環境](../ai-blind/README.md)で MODEL を設定して `python -B "$study/generate.py"` を使う。生成結果は環境に依存する。保存済み入力のハッシュ検査は再生成には適用しない。
