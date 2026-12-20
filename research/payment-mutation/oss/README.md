# 既存の上流テストにDSFLを加えると何が変わるか

[前回のpayment実験](../README.md)の追試。対象は [TinyDB 4.8.2](https://github.com/msiemens/tinydb/tree/v4.8.2) と [cachetools 6.2.1](https://github.com/tkem/cachetools/tree/v6.2.1) のPythonライブラリ本体。実務アプリ全体、他言語、既存の変異ツールによる自動選択への一般化は未検証。

**既存テストが成功した変異を、事前に作ったDSFLが新たに検出した件数は0件。** 上流テストが成功したのは75件中TinyDBの3件だけだった。3件ともDSFLの観測・操作に穴があり、事後に2ケースを加えると3件すべてが違反になった。同じ契約を直接書いたpytestも3件を検出した。ここからDSFL固有の検出力の優位や、未知の不具合に対する改善率は推定できない。

## 事前に固定した比較

[変異一覧](cohort.json) は [cohort.py](cohort.py) が対象メソッドのASTだけから列挙。条件の反転、境界の変更、呼び出し・書き込みの省略、戻り値のNone化。対象はTinyDB Tableの7メソッドとCache/LRUCacheの計10メソッド。1行で表現できる対象に限定し、追い出しループの唯一の進行処理を直接消す変更を除外した。75ソースはそれぞれコンパイル可能でプロジェクト内のハッシュ重複なし。意味の重複・等価性は未判定。モデル、ドライバー、SDKは変異対象外。[固定ファイル](frozen.sha256) は事後実験と区別するために記録した。

|群|検査内容|
|---|---|
|U|元の tests 全体。TinyDB 204件、cachetools 220件。テスト本体は無変更。pytestのプロジェクト設定と外部プラグインは外した|
|E|[trial.py](trial.py) の例示的な手書き5操作。各ライブラリ1ケース|
|R|Dと同一の操作列、初期化、[観測](subject.py)を使い、辞書による独立の期待値と直接pytestで比較|
|D|同じ観測を別プロセスからPython SDKの plan_test と whole_plan で検査。状態・操作の可否・効果・プロパティを確認|

[生成器](makeplans.py)で capability 1件と各操作の境界ケースを結合。[TinyDB](tinydb/model.dsl) はMemoryStorageで2キーの存在、印、検索結果との整合を検査。55ケース160操作。[cachetools](cachetools/model.dsl) は容量2、3キーの存在、取得値とサイズの整合を検査。使用順は隠れ状態。71ケース180操作。到達状態への代表経路で同じ抽象状態に至る異なる履歴すべては網羅しない。RとDは観測コードを共有し、共通の見落としがある。RはDSFLの生成結果を利用しており、独立に設計した通常テスト群の代表はU。

### 観測結果

[全316実行](runs.csv) は原本と復元後の16実行を含む。[集計](summary.json) の各行の内訳は下表。全群で原本・復元後は成功。

|対象|群|検出|成功・行到達|成功・行未観測|判定保留|時間切れ|中央値 秒|
|---|---|---:|---:|---:|---:|---:|---:|
|TinyDB 44|U|34|3|0|7|0|5.799|
||E|6|8|17|13|0|0.515|
||R|19|8|8|9|0|0.515|
||D|19|8|8|9|0|0.791|
|cachetools 31|U|21|0|0|5|5|2.719|
||E|11|5|7|6|2|0.515|
||R|12|4|7|6|2|0.515|
||D|12|4|7|6|2|0.815|

U、R、Dのすべてで成功か検出を判定できた共通集合を分母とする。成功・行未観測も分母に含め、等価性による除外なし。別々に実行した検出集合の和を併用とした。混在実行の干渉は調べていない。

|対象|判定可能件数|U|D|R|U∪D|U∪R|Uからの増分|
|---|---:|---:|---:|---:|---:|---:|---:|
|TinyDB|34/44|31/34|19/34|19/34|31/34|31/34|0ポイント|
|cachetools|15/31|15/15|7/15|7/15|15/15|15/15|0ポイント|
|合計|49/75|93.9%|53.1%|53.1%|93.9%|93.9%|0ポイント|

- 比較可能な49件ではUだけが検出したものが20件、両方が26件、どちらも成功が3件。U成功を条件としたDの追加検出率はTinyDB 0/3、cachetoolsは分母0で算出不能。EもU成功例の追加検出は0件。
- 全75件で確認できた検出の下限はU 55件、D 31件、和60件。差の5件はUが例外のみのc22、c23と時間切れのc07、c10、c25。Uで失敗や停止が起きたため、通常テストをすり抜けた不具合として数えない。判定保留の除外は偏りを生むため、49件の率だけで比較しない。
- RとDの検出集合は75件で完全に一致。Dの実行時間中央値はRに対しTinyDBで0.276秒、cachetoolsで0.300秒長い。8並列、各変異でU→E→R→Dの固定順、1回ずつ、失敗時早期終了と計測処理込み。起動・IPC・判定処理の個別内訳、作成や維持の工数、統計的有意差は測っていない。

### 判定と監査

[実行器](probe.py)は変異ごとの一時コピーでソースを差し替え、終了時に復元してSHA-256を検査。各群は新規プロセス、bytecode再利用防止のためコピー時にキャッシュを除外し書き込みも停止。Uは25秒、他は10秒でプロセス群を停止。[計測](sitecustomize.py)はモジュールロード時のファイルハッシュ、PID、変異行のLINEイベントを記録。Dの検出では親以外のロードPIDで変異行に到達。行到達は部分式の実行や因果関係の証明ではない。未観測を確定的なNo Coverageとしない。

U/E/Rはpytest終了1かつassertion失敗の行を含む場合に検出とした。例外が併発した場合も含む。例外だけの失敗、CLI異常などは保留。DはCLIの違反とpytestの失敗を照合した。初回の実行器はログに skipped があると一律errorにしたため、最初の違反以降がNOT_RUNになる正常な打ち切りも誤分類した。[再集計](summarize.py)でCLIのケース順、違反理由、pytestの失敗、skip数を突き合わせて補正した。CSVの outcome は元の値、audited が集計値。未実行ケースへの検出帰属は行わない。

## 事後実験

### 1. 返り値を観測する

[2ケースの要求](followup/ids.txt) と [観測](followup/driver.py) を追加した。結果を見てから選んだ3件だけを再実行したため、事前の分母に加算しない。

|変異|最初の見落とし|検出した要求と操作|
|---|---|---|
|t19 全件更新時のID追加を省略|更新後の状態は正しく返り値を捨てた|update_ids の insert_a → mark_all|
|t22 全件更新でNoneを返す|同上|update_ids の同じ2操作|
|t31 ID指定削除でNoneを返す|条件指定削除しか試していない|remove_ids の insert_a → remove_by_id|

3件とも2操作目に EFFECT_MISMATCH。原本と復元後は成功。[直接pytest](followup/checks.py) でも同じ結果。観測不足と操作不足を分けることが改善に役立った。単一文書だけの検査で、複数IDの順序や重複は未確認。

### 2. 同じモデルのまま操作列を探索する

c28は削除時のLRU順序管理の更新を省く。Dは対象行に到達し71ケース成功。Uは例外、Eはassert失敗。[探索コード](search.py)は原本と変異版で7操作の長さ1〜4の全2,800列を毎回初期化して実行した。長さ3までは差なし。列挙順469番目で最初の正常応答同士の差を得た。

`put_a → put_b → put_c → clear` で容量超過による追い出し後に全消去すると、変異版ではcが残った。既存の境界ケースは追い出しを経ない2件の挿入でも同じモデル状態に到達できる。差を capability に変換し既存の generate でPlan化すると、原本はCONFORMS、変異時は4操作目の EFFECT_MISMATCH、復元後はCONFORMS。minimize は5実行で4操作を維持。比較対象は実装2版で、仕様間の distinguish は直接使っていない。差分を候補に限定し、採否は既存DSFLで判定する流れを確認した。

### 3. 実在した回帰不具合

[TinyDB #560](https://github.com/msiemens/tinydb/issues/560) を読んだ後で [上書き要求](followup/history.txt) を作成。4.8.1の元のテストは203件成功。4.8.2 → 4.8.1 → 4.8.2を比較し、CRUDのDは全て55件成功した。内部の tinydb.utils.LRUCache に対し同一キーへ1、2と書いて読み出すと旧版のみ3操作目で違反。4.8.2の test_lru_cache_set_update も旧版だけ実値1、期待値2で失敗。minimize は4実行で3操作を維持。実際の欠陥を再現できたが、事前発見の実績には含めない。TinyDBの[説明と実装](https://github.com/msiemens/tinydb/blob/v4.8.2/tinydb/utils.py)で最近使用した要素を置く端と追い出す端の表現が逆。内部順序は判定に使っていない。

## 次の判断

既存の言語別ツールとSDKを組み合わせる方針を維持する。まず上流テスト成功例を抽出し、行未到達なら操作や入力を増やす。到達して差が外部に出ない場合は返り値・副作用・観測の契約を確認する。既存の観測で差が出る場合は短い操作列を探索し、仕様で違反になるものだけを最小化して再評価する。原本と異なるだけの振る舞いを要求に昇格しない。探索は指数的に増えるため今回は4操作に限定した。

次の評価では改善用の変異と未使用の評価用変異を先に分ける。上流成功例を十分確保し、同じ追加工数で書いた直接テストと比較する。主要指標は上流成功かつ追加検出の件数、上流成功件数を分母にした率、共通分母での増分、実行・作成時間。対象ごとの未判定率も併記する。今回の3件は評価用に再利用しない。

## 再現

xiryu 870436e、Linux、Python 3.12.13、pytest 9.2.0。モノレポのこのディレクトリで実行する。保存した [証跡](evidence.zip) は上流ソース一式を含まず、ログ中のホームパスを置換した。まず保存ログだけで再集計できる。

```sh
W=$(mktemp -d)
unzip -q evidence.zip -d "$W/logs"
sha256sum -c frozen.sha256
python3 -B summarize.py "$W/logs"
python3 -B audit.py "$W/logs"
```

再実行にはビルド済みのネイティブCLI、上記Python環境、gh、bashを使用。タグの展開先は cohort.py と follow.py にあるコミット接頭辞を確認する。作業用コピーはローカルプロセスで実行するため、信頼できるソースに限定する。

```sh
W=$(mktemp -d)
R=$(git rev-parse --show-toplevel)
P=$(command -v python3)
gh api repos/msiemens/tinydb/tarball/v4.8.2 | tar xzf - -C "$W"
gh api repos/msiemens/tinydb/tarball/v4.8.1 | tar xzf - -C "$W"
gh api repos/tkem/cachetools/tarball/v6.2.1 | tar xzf - -C "$W"
"$P" -B cohort.py "$W" | diff - cohort.json
"$P" -B makeplans.py
sha256sum -c frozen.sha256
"$P" -B probe.py "$W" "$W/run" > "$W/probe.log"
"$P" -B summarize.py "$W"
bash followup/generate.sh
"$P" -B follow.py "$W" "$W/post" > "$W/post.log"
"$P" -B search.py "$W" "$W/search" > "$W/search.log"
D=$PWD
OLD=$W/msiemens-tinydb-ad63e2e
(cd "$OLD" && PYTHONPATH="$OLD:$D" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 XR_TARGET="$OLD/tinydb/utils.py" XR_LINE=0 XR_TRACE="$W/old.hits" "$P" -B -m pytest -q -c /dev/null -p no:cacheprovider tests > "$W/old.log")
PYTHONPATH="$OLD:$R/sdk/python" MODEL=history PYTHONDONTWRITEBYTECODE=1 "$P" -B "$R/scripts/dsfl_plan.py" minimize "$W/post/old/D.json" followup/history.dsl followup/history.toml --cmd "$P -B $D/followup/driver.py" > "$W/min.json"
"$P" -B audit.py "$W"
```

再集計は runs.csv と summary.json を更新する。実時間とタイムアウトは環境に依存する。
