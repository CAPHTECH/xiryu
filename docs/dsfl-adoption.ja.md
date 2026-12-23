# 作る前に、小さな DSFL で要求を固める

[#219](https://github.com/CAPHTECH/xiryu/issues/219) の導入判断の案。2026-12-23 までの評価に基づく。

**状態、操作順、権限、再試行、中断が関わる機能では、実装の前に小さな DSFL を書き、決まっていない要求を探すことを勧める。**
テストの検出数を増やすために一律に必須化することはしない。過去の実際の修正で比べると、通常の検査への追加はほとんどなかった。

要求を固める使い方の根拠は、xiryu 自身で試した1回だけである。DSFL を使わないレビューとの比較はまだない。
効果は[評価計画の案](../research/requirement-first/protocol.md)で確かめる。

## 進め方

1. **書かれていることだけをモデルにする。** 文書が禁じていない結果は、すべて起こりうる動作として残す。
   実装を読んで結果を1つに絞ると、決まっていないことが見えなくなる。1つのモデルは20行程度までにする。
2. **矛盾と必要な操作を調べる。** `check` で禁止した状態に届かないこと、`capability` で必要な操作列を実行できることを確かめる。
3. **結果が分かれる入力を探す。** `ambiguity` が、同じ入力から2通りの結果になる例を出す。
   不具合とは限らない。意図した自由なら残し、そうでなければ質問にする。
4. **人が決め、モデルに反映する。** 禁止条件を足すだけでは足りない。遷移の条件も直し、2と3をやり直す。
   判断は `judgment` で保存でき、後の変更と照合できる。
5. **決めた要求で実装を検査する。** 同じモデルを固定 Plan や `conformance` に使う。
   計算、丸め、入力の境界はユニットテストで確かめる。

支払い通知の例では、2回届いた通知で1回だけ発送するか、2回発送するかが決まっていない。
ビルド済みのルートで実行する。

```sh
x=xiryu-forge-rs/target/release/xiryu
old=examples/api/payment_webhook_ambiguity.dsl
new=$(mktemp)
ask() { "$x" ambiguity --domain workflow --input-actions recv_payment_ok --internal-actions ship_order,dedup_ignore --observe shipments "$1"; }
"$x" check --domain workflow "$old"
ask "$old"
sed 's/when shipments < 2/when not already_shipped/' "$old" > "$new"
echo 'forbid shipments > 1' >> "$new"
"$x" check --domain workflow "$new"
ask "$new"
"$x" capability --domain workflow --capability "recv_payment_ok -> ship_order -> recv_payment_ok -> dedup_ignore" "$new"
```

順に VERIFIED（0）、DIVERGENT（1）、VERIFIED（0）、NO_DIVERGENCE（0）、SATISFIED（0）。
最初の `check` は合格するので、安全性の検査だけではこの抜けに気づけない。
最後の `capability` は、2回目の通知を拒否せず受け取れることを確かめている。

## 判断

|対象|CI|エージェント|
|---|---|---|
|実装の前に、小さな DSFL で要求を固める|任意。決めた要求の `check` を残してよい|状態と操作順が関わる機能で勧める。利用者が決めるまで合格条件にしない|
|再現を確認した不具合の固定 Plan|採用したプロジェクトでは、通常の回帰テストと同じ扱いで必須|修正のたびに追加する|
|状態、再試行、権限、操作順の要求を実装で検査|任意。要求を確認してから固定 Plan にする|任意。要求を固めたモデルがあれば再利用する|
|DSFL を中心にしてユニットテストで補う構成|任意。標準にはしない|状態と操作順が中心の機能なら選んでよい|
|別実装・旧版・標準ライブラリとの突き合わせ|任意。正解側の版を固定する|該当する実装があれば勧める|
|状態を持つ PBT、実装の変異|任意。手動または QA で動かす|任意。通常テストが薄い箇所から使う|
|条件一覧と到達照合|合否に使わない|未検査の条件の確認にだけ使う|
|検出数を増やすための、同じ文書から自作したモデルとの毎手照合|見送り|標準の手順にしない|
|観測関係の自動推定、AI が推定した要求|見送り|質問の材料にだけ使い、利用者が確認するまで合格条件にしない|

次の場合はモデルを書かない。単純な計算や変換、状態を持たない処理、正解にできる別の実装がすでにある処理。
実装の検査では、まず文書の境界条件を普通のテストで直接確かめる。xiryu 自身の CI の自己検査は変更しない。

## 根拠

### 要求を固める

[xiryu 自身の3領域](../research/requirement-first/README.md)（保存したレポートの受け入れ、中断、出力先）で、
文書に書かれた約束だけを18行以下のモデルにした。

- 調べた22通りの入力のうち12通りで、2つの結果がどちらも許されていた。
- その入力を実物で試すと、仕様書自身を出力先にすると上書きして失う不具合と、出力が詰まっている間は中断で終わらない不具合が見つかった。
  直前の独立レビュー3件は、どちらも報告していなかった。ただし上書きは以前からの不具合で、レビューの対象は変更の差分だった。
- 文書で決まっていなかった3点は、利用者が選んで仕様にした。

結果が分かれる入力を挙げたのは、モデルを書いた AI である。xiryu は、挙げていない入力を見つけない。
同じ時間をかけて質問を書き出すだけでも見つかった可能性があり、DSFL による増加とは言えない。

### 実装の検査

#### 人工的に入れた誤り

|対象|通常テスト|DSFL などを加えた結果|読み方|
|---|---:|---:|---|
|[決済、固定8変異](../research/payment-mutation/README.md)|3・6・7件|7・7・7件|通常テストを強くすると追加は4・1・0件に減る|
|[配送、予約した4変異](../research/mutation-holdout/README.md)|2件|初期2件、要求と境界を追加して4件|PBT 単独でも4件|
|[SortedList、13変異](../research/review-loop/README.md)|7件|7件|AI 案は単独で3件。すべて通常テストと重なる|
|[xiryu 自身、7変異](../research/selftest-feedback/README.md)|4件|7件|既存群にも DSFL のテストが含まれる|

#### 過去の実際の修正

検査を固定してから修正を開封した評価。比較の基準は評価ごとに違うので、件数を合算しない。

|対象|比較できた件数|基準の検出|追加|
|---|---:|---:|---:|
|[Sorted Containers](../research/oss-blind/README.md)|2|0|0|
|[more-itertools](../research/independent/README.md)|4|0|0|
|[boltons](../research/boltons/README.md)|5|0|0|
|[python-dotenv](../research/ordered/README.md)|7|0|0|
|[DiskCache、Tenacity](../research/blind-interactions/README.md)|4|0|0|
|[bidict](../research/observation-relations/README.md)|3|0|0|
|[anytree、treelib](../research/auto-relations/README.md)|3|0|0|
|[NetworkX のグラフ操作](../research/relations/README.md)|3|0|1|
|[humanize](../research/recovery/blind/README.md)|2|0|1|

NetworkX、bidict、anytree、treelib の基準は小さな固定検査で、既存のユニットテスト全体ではない。
[multidict](../research/requirement-sufficiency/relations/README.md) では48変更から1原因を見つけた。
同じ操作経路を直接検査しても見つかる。[cachetools](../research/oss-blind/README.md) は比較できる不具合が0件だった。

担当を分けた比較でも、手法による増加は確認できなかった。

|対象|通常群（担当別）|比較する群|費用の差（出力トークン）|
|---|---|---|---:|
|[TOML Kit、76件](../research/condition-detection/README.md)|19・22・24件|条件一覧 7・21・22件|+32%|
|[pydash、202件](../research/model-oracle/README.md)|11・8・11件|自作モデル 6・9・10件|+58%|

TOML Kit では両群とも標準の tomllib などを正解に使い、多くの不一致を見つけた。別実装を使わない群は置いていないので、
突き合わせによる増加は測れていない。勧める理由は、期待値を書き写さずに済み、実際の不一致を見つけた点にある。

#### DSFL を中心にした構成

[決済と承認の2サービス](../research/dsfl-centered/README.md)で、伏せた誤り48件を、同じ行数で書いた2つの構成（各3担当）で比べた。

|構成|検出（担当別）|出力トークン（平均）|実行時間（平均、1サービス）|
|---|---:|---:|---:|
|ユニットテスト中心|48・48・47件|87,000|3.6秒|
|DSFL 中心、ユニットテストで補強|47・48・48件|186,000|12.0秒|

ほぼ全員がほぼ全件を見つけたので、優劣は判断できない。DSFL の部分だけでは36〜37件で、残りはユニットテストが補った。
ユニットテスト中心の3担当のうち2担当は、指示なしで小さなモデルを Python で書き、同じように毎手突き合わせていた。
要求の矛盾の発見、要求が変わったときの直しやすさ、別の言語での使い回しは、DSFL が有利になりうるが測っていない。

## 代表例

- **追加で検出**: 決済の再試行上限を1回分厳しくした実装。通常テストに2回目の再試行がなければ通り、固定 Plan は拒否を検出する。
- **見逃し**: Sorted Containers の逆順スライスへの代入と空列の追加。どの Plan もその操作を実行していなかった。
  見逃しの多くは、操作・入力・観測のどれかが検査に入っていないことが原因だった。
- **誤警報**: humanize では、実装から推定した期待値が修正版の23呼出し中18〜19件と食い違った。期待値を裏付ける独立した根拠はなかった。
  anytree と treelib で自動推定した関係の警告は、修正版での9件（重複を除くと7種類）がすべて誤警報だった。

追加検出の例は、ビルド済みのルートで再現できる。

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment
set -- --domain workflow examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml --plan "$p/plan.json"
"$x" conformance "$@" --cmd "python3 -B $p/payment.py"
"$x" conformance "$@" --cmd "python3 -B $p/payment.py 1"
```

順に CONFORMS（0）と CONFORMANCE_VIOLATED（1）。後者は second_retry の4手目が ENABLED_REJECTED になる。

## 限界と見直しの条件

- 要求を固める効果は1つのプロジェクトで1回試しただけで、比較する群がない。モデルを書いた AI は実装もよく知っていた。
- モデルを書く時間と、質問に答える人の時間は測っていない。モデルの誤りで、誤った質問や見落としが起きる可能性もある。
- 過去の修正の評価は Python のライブラリーに偏り、1対象の件数も少ない。サービス、並行処理、業務アプリケーションでの効果は分からない。
  追加0件は、効果がないことの証明ではない。
- 多くの評価で設計者と採点者が同じ系列の AI。事前学習で修正を知っていた可能性も残る。
- AI レビューに DSFL の結果を加える3群比較（#217）は実施していない。
- **要求を固める使い方**は、評価計画の第1段階の結果で見直す。DSFL 群が見つける件数が増えなければ、
  勧める範囲を、同じモデルを実装の検査にも使う場合に絞る。
- **テストとしての使い方**は、次のどちらかが得られたら見直す。状態を持つ未使用の対象で、封印した不具合10件以上、各群3担当以上の比較に
  差が出た場合（2026-12-22 の1回目は差なし）。または、実プロジェクトで通常テストが見逃した不具合を、
  費用の記録とともに継続して検出できた場合。
