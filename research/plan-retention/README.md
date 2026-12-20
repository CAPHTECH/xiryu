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

## 既存 Plan に最大2操作を追加する追試

前回の[統合案](results.json)をすべて残し、[test plan guide](../../skills/xiryu/references/test-plans.md#budgeted-test-guidance) で開発版の実行結果から未適用の操作を調べた。既知の見逃しを使った追試で、未知の障害を使う盲検評価ではない。修正前後を再採点する前に [AI の提案](proposals.json) を保存した。

同じローカルモデル、シード、操作の説明、既存の列を使い、各条件で2操作の候補を3列ずつ生成した。対照条件にも未検査の操作を狙うよう指示した。案内条件ではさらに未適用の操作名を記号に変換して渡した。どちらも同じ選択処理で最大1列を追加した。候補の生成、準備、再採点の実行は操作数の上限に含めていない。

| シード | 上限 | 既存 | 対照 | 案内あり | 差集合の検出（既存 / 対照 / 案内） |
|---|---:|---:|---|---|---|
| 7 | 12 | 10 | CE / 12 | CG / 12 | × / × / ○ |
| 19 | 22 | 20 | 追加なし / 20 | DG / 22 | × / × / ○ |
| 31 | 12 | 10 | AG / 12 | FH / 12 | × / ○ / × |

差集合を調べる G は、シード31の案内条件でも候補 GH に含まれた。未適用の操作を同数含む FH が先に並んでいたので、予算内で GH を選べなかった。未適用の操作名の数だけでは、同点のケースのどちらが有効かは判断できない。集計は同じ1件の不具合に対する 0/3、1/3、2/3 であり、一般的な改善率は推定できない。

集合和を検出した既存の AAACE はシード19の全条件で同じ位置に残った。案内条件の Plan 全体では集合和の修正版でも後続の DG が差集合の違反を示す。そこで既存ケースを単独でも再生し、親版の5操作目の EFFECT_MISMATCH と修正版の適合を確認した。全体の不適合とは区別して [結果](budget-results.json) に `-witness` として記録した。各版とも2回一致を確認している。

再現には上の Sorted Containers 用の環境変数を設定し、同じリポジトリのルートから次を実行する。Python 3.9 は過去版のドライバー用で、採点スクリプトは Python 3.11 以上を使う。

```sh
(
  set -e
  export CACHE_REPO=/absolute/path/to/python-sortedcontainers
  cd "$(mktemp -d)"
  bash "$study/prepare.sh"
  cp "$study/frozen.jsonl" "$study/proposals.json" .
  sha256sum -c "$study/freeze.sha256"
  python3 -B "$study/budget.py"
  cmp budget-results.json "$study/budget-results.json"
)
```

提案を再生成する場合は別の空ディレクトリで準備し、frozen.jsonl のみコピーする。前述のモデル環境で `python -B "$study/budget.py" --generate` を実行する。採点は別の作業ディレクトリで行う。
