# 生存変異からDSFLの記述を見直す

[前回のFIFO実験](../README.md)の追加調査。推奨する書き方は、操作が許される条件、操作後の結果、それを判定できる観測値を対にすること。実装に加えた変異は、要求の抜けを探す手掛かりとして扱う。生存したという事実だけで期待値を決めない。

## 1. 許可する操作をガードから独立に記述する

旧仕様の push_a と push_b のガードは not pair。pair はちょうど2件を表す。キューのテストでは3件目も受け入れたいのに、旧モデルではこの操作列が存在しない。TypeScriptの上流テストは3件以上の投入を明示的に使う。Rustの対象は容量制限を設けていないLinkedListを使い、今回の比較では同じ3件投入を要求した。実際の製品で上限2件が契約なら、拒否時の状態保持を要求すべきである。

[要求ファイル](obligations.txt) に次の2行を置く。

```text
must_enable third_a: push_a when pair
must_enable third_b: push_b when pair
```

「ガードが真なら許す」というガードの言い換えを避け、利用者が期待する状態を条件にする。capability は指定した操作列が一つ実行可能かを検査する。must_enable は条件を満たす到達状態ごとに次の操作が可能かを検査する。条件に一致する状態の有無、探索の完了も確認する。

|同じ2要求で比較|結果|
|---|---|
|[旧仕様](../queue.dsl)|[UNSATISFIED](queue.json)、終了1。2操作で到達した状態で追加操作のガードが偽|
|[改訂案](expanded.dsl)|[SATISFIED](expanded.json)、終了0。各要求12状態、計24ケースを生成|
|改訂案の不変条件|[VERIFIED](check.json)、終了0。帰納検証と29状態の明示探索。適用範囲はモデル内|

改訂案は既存の pair の意味を保ち、triple を追加した。3件から取り出すときの次の先頭を決めるため middle_b を隠れ状態とした。モデルは中央の値を過去の挿入から保持し、取り出し後に公開APIの先頭で間接的に検査する。[観測設定](obs.toml) とドライバーの件数上限も合わせて変更した。4件目は依然として範囲外。steps を増やすだけでは偽のガードを越えられない。

## 2. 更新後の状態と操作結果を分ける

[改訂案](expanded.dsl) の pop の効果から抜粋する。

```text
(next.returned <-> occupied) and (next.value_b <-> front_b)
```

右辺は操作前の状態。左辺は取り出し結果の有無と値。空のケースも検査し、他の操作では前の結果をリセットする。返り値を隠すと両言語で2種類を見逃した。Pythonの[一括更新の実験](../../oss/holdout/README.md)でも保存状態が正しいままID一覧が失われた。状態が同じでも結果が変わる操作では、成功・拒否、結果の有無、内容、必要な副作用を個別に観測する。集合、順序、重複のどれが契約かも明記する。

## 3. 代表経路と履歴依存の要求を併記する

[要求一覧](requirements.txt)に、空になるまで取り出す、消去後の再投入、同じ値の連続投入、複数件の一括消去を残した。さらに a,b,a を投入して順に取り出す drain_three を追加。到達状態が同じでも、過去の追い出しや再利用で内部の欠陥が変わる場合は、短い代表経路で置き換えない。実例は[LRUの履歴依存の変異](../../oss/README.md)を参照。

## 4. 実装に対する再評価

[完全版](plan.json)は5本の操作列と自動生成24ケース、総計29ケース129操作。旧版4ケース18操作から増えた。両言語とも同じ15種類の変異で14/15から15/15に改善。原本、既知等価対照、復元後は全件成功した。cap_two の最初の違反は drain_three の3操作目。CLIは最初の違反で停止する。

手書きの操作列をすべて外した[2要求だけのPlan](only.json)も独立に実行した。24ケース104操作を生成し、両言語で原本成功、cap_two が third_a/0 の3操作目で EFFECT_MISMATCH、復元後成功。こちらの変異対象はcap_twoだけ。件数の観測とモデルを更新した上での結果であり、要求ファイルの追加だけで旧仕様のまま実装を検査できるわけではない。元の変異を見て設計した事後評価であり、未知の欠陥への改善率には加算しない。

## 5. 今後の機能提案（未実装）

優先順に、まず記述ガイドに「許可条件・結果・履歴・検査上限」の例を加える。次に、生存変異ごとに実行した最大保持数、要求が対象とした状態数、観測した返り値、未実行ケースを示す。件数のような業務上の量はモデル作者が対応付ける。変異の差が公開契約に反するかは利用者が確認する。最後に、有限列の先頭・末尾・取り出し値を簡潔に記述して既存の遷移式に展開する構文を検討する。長い論理式の読みやすさと、上限変更時の更新漏れが課題。追加構文の要否は複数ドメインで再評価する。

## 再現

[全42実行の集計](results.csv)と[実行証跡](evidence.zip)を収録。ログのホームパスは置換済み。保存結果の監査はこのディレクトリで次を実行する。

```sh
T=$(mktemp -d)
unzip -q evidence.zip -d "$T"
python3 -B audit.py "$T"
```

実装の再実行には[前回の手順](../README.md)で取得した作業ディレクトリ W と同じ環境を使う。変異対象メソッドのマーカーと以前のハッシュを照合する。モデルと観測の変更はこの実験用ディレクトリと一時コピーだけに適用する。

```sh
R=$(git rev-parse --show-toplevel)
X=$R/xiryu-forge-rs/target/release/xiryu
"$X" capability --domain protocol --req obligations.txt ../queue.dsl --json >queue.json || test "$?" = 1
"$X" capability --domain protocol --req obligations.txt expanded.dsl --json >expanded.json
"$X" check --domain protocol expanded.dsl --json >check.json
python3 -B "$R/scripts/dsfl_plan.py" generate --domain protocol --req requirements.txt expanded.dsl obs.toml >plan.json
python3 -B "$R/scripts/dsfl_plan.py" generate --domain protocol --req obligations.txt expanded.dsl obs.toml >only.json
python3 -B replay.py "$W" "$W/model"
python3 -B audit.py "$W/model"
```
