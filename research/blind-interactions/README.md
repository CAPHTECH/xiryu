# 通常の検査に組み合わせ探索を加えると、過去の不具合を検出できるか

[#330](https://github.com/CAPHTECH/xiryu/issues/330) と [#331](https://github.com/CAPHTECH/xiryu/issues/331)。
[事前計画](protocol.md)、[DiskCache](cache/design.md)、[Tenacity](retry/design.md) と判定器を
[開封前に固定](https://github.com/CAPHTECH/xiryu/commit/b7fd5fb)した。
選定者は2人の独立したAI担当。探索はそれぞれ別のAI担当と主担当。先頭の親版を読み、
操作と条件を人為的に選び、xiryu の compose と #327 の履歴探索で各16終端から列を選んだ。
既存のDSFLが上流にあったわけではない。通常群も同じ探索空間で条件を一つだけ発火させた。
比較しているのは列の選び方であり、AIと人間やツール間の優劣は測っていない。

## 再現

ビルド済みのチェックアウトで以下を実行する。終了0。最初の2つが出力する JSON は
各対象の plan.json と一致する。最後は記録の要約で、外部ソースは実行しない。

```sh
python3 -B research/blind-interactions/plan.py cache
python3 -B research/blind-interactions/plan.py retry
python3 -B research/blind-interactions/compare.py research/blind-interactions/results.json
```

過去のコードとテストを実行する場合だけ、信頼した版を使い、隔離した Linux 環境で行う。
モノレポのルートから実行し、作業用ディレクトリは空のものを使う。外部コードはCIで実行しない。

```sh
d=$(mktemp -d)
git clone --bare https://github.com/grantjenks/python-diskcache.git "$d/diskcache.git"
git clone --bare https://github.com/jd/tenacity.git "$d/tenacity.git"
uv venv --python 3.11.17 "$d/py"
py="$d/py/bin/python"
uv pip install --python "$py" pytest==8.4.2 nose==1.3.7 setuptools==80.10.2 typeguard==4.4.4 mock==5.2.0 typing_extensions==4.16.0 tornado==6.5.2 six==1.17.0
p=research/blind-interactions
"$py" -B "$p/run.py" "$d" > "$d/results.json"
"$py" -B "$p/compare.py" "$d/results.json"
"$py" -B "$p/peek.py" "$d"
"$py" -B "$p/followup.py" "$d"
```

[選定1](cache/selected.json)・[選定2](retry/selected.json)の親子を照合し、版ごと、群ごと、
反復ごとに新しい一時領域に対象と指定テストのみを展開。U は親の同じファイルのテスト、
R は修正時の指定テストだけ。古い nose テストは当時の引数なしラッパーを unittest で呼ぶ。
比較器の U と R の順は親2回、修正後2回。各検査の番号は0始まり。cleared は親で警告、
修正後に警告が消えた列の候補。実際の検出判定には原因の照合が必要。

## 結果

**比較可能な4件では、通常検査に組み合わせ4列を足しても対象の追加検出は0件。**
一方、組み合わせだけで見つけた別の不整合が1種類ある。下の表の修正による解消とは区別する。

|修正と R の親での観測|U のテスト数|B・E・P の評価と見逃した条件|
|---|---:|---|
|[DiskCache peek](https://github.com/grantjenks/python-diskcache/commit/17a5f42facc312dae6e98b7b53345e2ed02be21d) 2回目の読出しが6秒で打切り|32|全群が peek を実行せず。P は別の警告|
|[DiskCache pop](https://github.com/grantjenks/python-diskcache/commit/a6caf688a72cffe9bd9d9e5a0d9016c015968c82) ファイルに保存した値を返せない|62|全群で両版に transact がなく欠測。pop に到達しない|
|[Tenacity wait](https://github.com/jd/tenacity/commit/b6201eceedfc719e996dcbc3f6c17f21011fb236) 待機1が0に変化|141|偽と評価される callable がない|
|[Tenacity enabled](https://github.com/jd/tenacity/commit/26f719dc73d3c5612b9c1b8d18a7883837790ad8) 無効時も再試行し元の例外が RetryError に変化|139|無効設定がない|
|[Tenacity cause](https://github.com/jd/tenacity/commit/e5179bdab9939a748dc3e88ff21309e12e5361e0) 元の例外の代わりに TryAgain を送出|123|明示再試行はあるが元の例外がない|

R は修正版ですべて2回成功。peek は時間切れだけでは原因を判定できない。
[開封後の補助確認](peek.py)で同じ大きさの値を push し、最初の peek の戻り値、キー在否、
get での値一致を調べた。親は True True False、修正側は True True True が各2回。
修正差分でもファイル削除が除かれており、二度目の読出し前に既に内容を失う同一原因として扱った。
時間切れの例を外しても共通分母で0/3。補助確認を探索の検出には加算しない。

|検査|共通4件の検出|U+Bから追加 / 喪失|修正版での警告列（反復を除く）|
|---|---:|---|---:|
|U 既存モジュール|0/4（全体0/5）|対象外|失敗0件|
|B 通常4列|0/4|対象外|0/16|
|E 追加の単独4列|0/4|対象外|0/16|
|P 組み合わせ4列|0/4|対象外|4/16|
|U+B|0/4|基準|0/16|
|U+B+E|0/4|0 / 0|0/32|
|U+B+P|0/4|0 / 0|4/32|

[実行記録](results.json)はパス・メモリアドレスを伏せ、検査ごとに整形した。
U は全5組で両版通過。全ての評価可能な列は同じ版で観測が2回一致した。
修正後の4警告は対象修正の検出という観点では全て対象外。同じ現象にまとまり、
独立に誤りと確定した警告は0件。未裁定の原因が1件あり、誤警報率は確定できない。
各群のプロセス経過時間の合計は U 233.527 秒、R 19.872 秒、B 5.346 秒、
E 5.230 秒、P 5.086 秒。失敗・時間切れを含む5組×2版×2回、最大5組並行。
git 展開、設計、補助実験は除く。列生成の別計測は cache 23 ms、retry 21 ms（各1回）。
実際の再試行数やデータ量は異なるので速度や費用対効果の一般化はできない。

## 両版に残った警告

DiskCache では大きな値と中断の両方を選ぶと、replace、delete、pop、evict の全列で
中断後のマーカーは消えても、元の値、期限、タグを再取得できなかった。
同じ4操作で単一条件を選ぶ8列では警告がなかった。これは4件の独立な障害ではない。

[追加実験](followup.py)は取得した[上流の版](https://github.com/grantjenks/python-diskcache/blob/17d309381f06554895dada348eda3465370568fd/diskcache/core.py#L678-L750)
で delete に絞り、時刻の模擬、期限、タグを外した。再オープンして各行を2回確認した。

|元の長さ|終了|マーカー|元のキーが存在|元の値が一致|
|---:|---|---|---|---|
|1|コミット|あり|いいえ|いいえ|
|1|中断|なし|はい|はい|
|65536|コミット|あり|いいえ|いいえ|
|65536|中断|なし|はい|いいえ|

[トランザクションの原子性の説明](https://github.com/grantjenks/python-diskcache/blob/17d309381f06554895dada348eda3465370568fd/docs/tutorial.rst#transactions)
と、内部操作がファイルを削除した後で外側の SQL だけがロールバックされる実装から、
「例外で中断した場合、別ファイルの値も同じように復元されるべきか」が確認事項になる。
上流での既知性、保守者の判定と修正による解消は未確認。外部への報告は行っていない。

## 適用範囲

Cache の選定では回帰テストのない変更、性能、機能追加、競合、別API、重複修正を除外。
Retrying は同期呼出しを優先し、非同期、類似する待機や無効化、デコレータ、保守変更を除外した。
git merge-base で DiskCache の2行目と Tenacity の後の2行は、それぞれ先頭親の祖先と確認した。
これら3件は修正後の実装を間接的に参照できた。各先頭親だけに限ると追加検出は0/2で、
完全な未知標本とは扱えない。
探索側が実装を読んで発火条件を選ぶため、一般の不具合の無作為標本でも、自動的な要求抽出でもない。
権限変更、並行更新、実プロセス停止は未評価。
単独条件を保護し、追加検査では操作名だけでなく引数の性質、例外の由来、
保存形態と再読込を確認する。未対応APIは未検査として明示する。
現段階では専用CLIの追加を支持する根拠はなく、既存の合成探索とスキルを使う。
