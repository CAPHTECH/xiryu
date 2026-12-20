# 残数の差から追加検査を作る

**同じモデル状態に至る2列を用意し、同じ操作を続けて利用者に見える差を調べる。** 通知では再登録後の配信失敗を再現した。新しい対象 cacheout の盲検比較では、追加の書き込みで検出した修正は0件。開封後に読み取り方を変えると、2件の実修正に対応する差が現れた。

## 入力と使い方

ビルド済みのモノレポと CaDiCaL を準備する。次のコマンドは保存結果を使い、外部のコードは実行しない。

```sh
p=research/requirement-sufficiency/adaptive
python3 -B "$p/check.py" -v
python3 -B "$p/advise.py" listener
python3 -B "$p/advise.py" cache --seed 7
```

終了0は記録の検査または提案の出力が完了したことを表す。通知では evidence の status が effect_difference、キャッシュでは no_difference_on_extension となる。実行エラーや対照の不一致は unresolved に残す。follow_up は次に照合する経路と API、posthoc_differences は開封後の測定にその選択を適用した結果。手法の有効性の独立評価には使えない。

1. 人が [CONFIG](generate.py) に状態の使用数を表すフラグ、観測したい効果、追加可能な操作、対象列と対照列を与える。操作の意味と実装への対応は人の判断に依存する。
2. [通知](listener.dsl)と[キャッシュ](cache.dsl)で共通の生成器を使う。check、既存の到達グラフ、capability を利用。両列が同じ**全モデル状態**で終わることを確認し、使用数が増えて観測値も変わる長さ2以下の続きを幅優先で生成する。分岐が一意でない経路は拒否する。選んだ両経路の期待値をネイティブの実行証拠と再照合する。実装の隠れた状態が等しい保証はない。
3. [実測](trial.py)では初期の主要な効果が両者とも期待と合い、対照の残数は期待どおりで対象だけ多いときに excess とする。計測とは別に新しいインスタンスで操作を最初から再生する。件数を読むことで後続の検査対象が変わることを避ける。
4. [選択規則](select_probes.py)は初期結果だけで順位を決める。続きの実測は選択後。枠が多く見えても遅延削除は許され得る。次の処理の失敗が観測されるまで、残数の差を実装不具合としない。

## 既知の事例

[pymitter の前回の調査](../insertion/README.md)を利用。v1.1.3 で通知2回の逐次実行と入れ子実行を比較した。上限2回で両方とも呼び出しは2回。残る登録数が0と1に分かれた。subscribe だけでは観測したい delivered が変わらないため、生成器は subscribe → notify まで延ばした。登録枠1で逐次側は次の通知が届き、入れ子側は届かなかった。試験用の候補はこの1組のみで選択の優位性は評価していない。

## cacheout の盲検比較

[事前計画](protocol.ja.md)と[固定ファイル](freeze.sha256)を参照。v0.11.0 の README、署名、docstring を使い、実装・テスト本文・修正履歴を確認する前に候補と選択規則を保存した。ハッシュはローカル照合用で、学習時の情報混入は排除できない。

容量2、TTL 1または無期限。外部時計を100から2ずつ進める。初期列は12組で、期限経過を含む7組に残数の差があった。各キーの get は別々の再生で確認し、size も別に観測した。対象のキー・値は固定。キャッシュが満杯のときに3番目を加える置換順、任意の値や TTL 境界の厳密な時刻は対象外。モデルで同じ状態と判定するのはこの範囲に限る。

| 追加4組の選び方 | 残数に差がある組の選択数（seed 7 / 19 / 31） | 取得値の不一致を解消した変更 |
|---|---|---:|
| 乱択 | 3 / 2 / 2 | 0 |
| モデル上の経路・操作の多様性 | 3 / 2 / 3 | 0 |
| 残数の差を優先した後に多様性 | 4 / 4 / 4 | 0 |

全46候補を実行しても追加の書き込み後に取得値の差はなかった。キャッシュでは残数の差を優先するだけで検出力が上がるという根拠は得られなかった。

[保存結果](results.json)は第1親系列の42変更について、親と変更後で各2回実行し結果の一致を確認したもの。changes の後半2数値は outcomes の添字、trial は trials の添字。全版が同一の検査結果だった。親の tests/test_cache.py が両版で全件通った変更は38件。7905407、8a041cf、7b5cea8 は変更後に旧テストの失敗、0c31ca7 は EvictionCause のインポートエラー。これら4件は両版での通常テスト成功と扱わない。旧版の非同期テストには pytest-asyncio の auto 設定が必要だったため、全件を同条件で再実行した。変更数は不具合数ではない。

## 開封後の再検査

[追加規則](advise.py)では、残数の差があるのに続きで差が出ないときに、同じ対照を持つ入力順違いを探し、別の読み取り API を照合する。対応する API は人が指定した。初期7組を対象に、[追試](alternate.py)で計62版を各2回実行した。下記は[全観測](alternate.json)の差で、上の4組の予算とは別集計。

- [47a8530](https://github.com/dgilland/cacheout/commit/47a8530) の親では、期限切れキーに対し get が欠落を返し has が偽でも、in は真だった。変更後は偽。親テストは両版で47件成功。開始版の has は期限を考慮すると説明されており、in まで同じ意味とする根拠は後の修正と追加テストで確認した。
- [daa966d](https://github.com/dgilland/cacheout/commit/daa966d) の親では、期限付き b、無期限 a、期限経過の順で get_many("*") が OrderedDict mutated during iteration を送出した。書き込み順を逆にすると例外はなく、期限切れ b を None として含んだ。変更後はいずれも a のみを返した。親テストは両版で48件成功。旧仕様では欠落時の既定値を許すため、None の有無だけを独立の不具合としない。

**次の仮説**　残数と取得値が食い違ったときには、書き込みだけを増やすより、同一の論理状態を単体・一括・存在判定の複数経路から見る方が効果的か。今回の履歴で調整した規則は別対象で検証する必要がある。

## 全再現

信頼する外部の過去版コードを隔離環境で実行する。計画はリポジトリの Python 3.11 以上で生成する。履歴の実行には旧版の asyncio.coroutine に対応する Python 3.10.22 を使った。

```sh
cd research/requirement-sufficiency/adaptive
tmp=$(mktemp -d)
git clone --no-checkout https://github.com/dgilland/cacheout.git "$tmp/cache"
git clone --no-checkout https://github.com/riga/pymitter.git "$tmp/listener"
uv venv --python 3.10 "$tmp/env"
py="$tmp/env/bin/python"
uv pip install --python "$py" setuptools==75.8.0 pytest==8.4.2 pytest-asyncio==0.25.3
python3 -B generate.py > "$tmp/plans" && cmp plans.json "$tmp/plans"
"$py" -B score.py "$tmp/cache" "$tmp/listener" > "$tmp/results" && cmp results.json "$tmp/results"
"$py" -B alternate.py "$tmp/cache" > "$tmp/alternate" && cmp alternate.json "$tmp/alternate"
```
