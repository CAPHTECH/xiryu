# PBT の探索と反例縮小の再評価

[比較条件](protocol.md)を先に固定し、配送と容量2のキューの Python 実装に各14件の変異を作った。
各状態で特定の操作を受理するかどうかを反転した。各モデル7件ずつで候補を開発し、残り7件ずつで評価した。
どちらの集合も14変異 × 3 seed で42試行。分母には対象操作を試さなかった試行も含む。同じ変異の繰り返しを含むため独立な42件の欠陥ではない。
mutation には対象の操作名を与えた。縮小は無効。原本での通過と再現を伴う detected を数えた。

|方式|開発用 基準→候補|保留用 基準→候補|保留用 採用版|保留用の中央値 基準→採用版|
|---|---|---|---|---|
|random|19→19|27→27|27|146.3→149.3 ms|
|coverage|27→30|29→27|29|147.4→149.1 ms|
|mutation|33→34|29→28|29|145.7→148.9 ms|

最初のエピソードだけ有効な操作を優先する候補では、保留用の配送で coverage が16→18、mutation が15→18に増えた。
一方でキューでは13→9、14→10に減った。拒否の検査も必要なため既定の探索方針を維持した。
探索を pbt_search.py に移し、判定は conformance.py に残した。正常実装も含めた276組で
記録項目（計画のハッシュ、判定、理由、手数、遷移数等）は時間以外すべて一致した。
逐次実行で起動時間も含み、速度改善や全入力での同値性は確認していない。

## 反例と要求の見直し

payment の36操作で余分な操作が連続する場合を各3回測った。予算30回で従来は23操作、30回起動、中央値622 ms。
16操作以上で区間削除を先に試すと5操作、19回起動、中央値319 ms。各回で長さと起動回数が一致した。
[元の測定](shrink-before.jsonl)と[変更後](shrink-after.jsonl)を参照。末尾と違反の一致を2回確認する条件は共通。
区間削除が効きにくい列では単独削除の予算が減る。最短性も一般的な高速化も主張しない。

[診断例](../../docs/requirement-diagnosis.ja.md#pbt)では、初回リトライだけの要求で0/2、候補を取り入れた再評価で2/2を検出。
同じ変異を改善に利用している。通常のユニットテストへの上乗せ効果の推定には使えない。

## 再現方法

リリースビルド済みのリポジトリのルートで Bash と Python 3 を使う。保存済みの集計は
`python3 -B research/pbt-review/summary.py` で検証できる。実測し直す場合は以下で一時コピーを用意する。
パッチは今回の実装に対する差分なのでハッシュが一致することを確認する。

```bash
set -e
r=research/pbt-review
sha256sum -c "$r/fixtures.sha256"
for v in base candidate; do
  root=$(mktemp -d)
  echo "$v $root"
  cp -R xiryu-forge "$root/"
  mkdir "$root/scripts"
  cp scripts/dsfl_{diagnose,plan}.py "$root/scripts/"
  ln -s "$PWD/domains" "$PWD/xiryu-kernel" "$PWD/xiryu-forge-rs" "$PWD/examples" "$root/"
  if [ "$v" = base ]; then
    patch -R -d "$root" -p1 < "$r/implementation.patch"
    (cd "$root" && sha256sum -c -) < "$r/baseline.sha256"
  else
    patch -d "$root" -p1 < "$r/candidate.patch"
    (cd "$root" && sha256sum -c -) < "$r/candidate.sha256"
  fi
  for split in dev holdout; do
    XIRYU_HOME="$root" python3 -B "$r/bench.py" "$split" >"$root/$v-$split.jsonl"
  done
  if [ "$v" = base ]; then
    XIRYU_HOME="$root" python3 -B "$r/shrink.py" >"$root/shrink-before.jsonl"
  fi
done
unset XIRYU_HOME
python3 -B "$r/bench.py" dev
python3 -B "$r/bench.py" holdout
python3 -B "$r/shrink.py"
```

## 既存の外部実装での確認

[前回の標本](../payment-mutation/oss/cohort.json)のうち6件を目的別に選んだ。
原本の対象ファイルのハッシュを照合し、別の一時ディレクトリにコピーして変異を適用した。
`python3 -B research/pbt-review/oss.py DIR` の DIR に msiemens-tinydb-10644a0 と tkem-cachetools-d6957d8 を置く。
[保存結果](oss.jsonl)では cachetools の c23、c24、c30 を211、5、2操作で検出した。
TinyDB の t19、t22、t31 は各240操作で生存した。この測定での観測に更新・削除された ID の戻り値が含まれない。
[追試](../observation/README.md)で、t31 はID指定削除の操作も不足していたと確認した。
操作列を増やしても観測できない差がある。行の実行、等価性、上流テストに対する追加検出は未確認。

## SDK 再生

次の実行は違反で終了1となる。各 SDK の [payment テスト](../../sdk/README.md) に
`XIRYU_SUITE="$w/mutant/regression-suite.json"` を環境変数として渡した。

```sh
x=xiryu-forge-rs/target/release/xiryu
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
p=examples/conformance/payment
d="python3 -B $p/payment.py"
w=$(mktemp -d)
echo "$w"
"$x" conformance --domain workflow "$s" "$o" --cmd "$d 1" --pbt "$w/mutant" \
  --pbt-strategy mutation --mutation-action retry_gateway_timeout \
  --reference-cmd "$d" --episodes 12 --depth 12 --seed 7
```

pytest、Vitest、Jest、cargo test、Go testing、Swift Testing、JUnit 5 で PAYMENT_LIMIT=2 は全て成功。
PAYMENT_LIMIT=1 では全て pbt/7/0 の4操作目 retry_gateway_timeout で ENABLED_REJECTED。
cargo test の終了コードは101、他は1。共通の Python ドライバーを使った SDK の互換性検査であり、各言語の実装変異を測定したものではない。
