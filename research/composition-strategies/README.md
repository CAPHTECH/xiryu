# 全探索が候補上限に達した後の戦略選択（M11、#496）

[M15 の新旧比較](M15.md)では、到達グラフを再利用できる条件と時間・メモリの変化を調べた。
[M14 の比較と選択条件](M14.md)では、精緻化でも判定できなかった場合の
依存範囲ごとの再試行と、明示的なキャッシュ利用を評価した。以下は M11 と M12 の記録。

[事前計画](PROTOCOL.md)を `9ec798f`、CLI の適用条件と試験を `9ff62b8` で固定した。
[変更前の測定値](baseline.csv)と[変更後の測定値](retry.csv)には、参照判定を含めて各 108 回の実行を収録した。

## 再現方法

Linux、Python 3、CaDiCaL とビルド済みの release バイナリを使う。リポジトリ直下で実行する。

```sh
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
python3 -B research/composition-strategies/check.py > /tmp/xiryu-m11.csv
```

変更前を再測定する場合は、別のチェックアウトで `2858645` の両バイナリをビルドし、
このディレクトリの `check.py` を同じ相対位置にコピーして `--baseline` を付ける。
どちらの版も判定、終了値、具体反例、反復間の JSON の一致とキャッシュの有無を検査する。
検査に成功すると終了値は 0。個々の CLI の判定と終了値は CSV の `result`、`exit_code` に残る。

## 結果

変更前 `2858645` と変更後 `218a2e1` を同じ測定スクリプトで比較した。
実行環境は Linux x86_64、Ryzen 9 9955HX、Python 3.13.5、rustc 1.99.1、CaDiCaL 2.1.3。
下表は各条件 3 回の中央値。各セルを「経過時間 ms / 最大常駐量 MiB」で示す。
時間は `elapsed_ns` を 100 万、メモリは `maxrss_kib` を 1024 で割った。
旧 auto 以外はすべて変更後の測定値。参照は候補上限 30000 の full。

| モデル | 参照 | full | 旧 auto | auto | refine | 増分初回 | 増分再実行 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 独立 6 成分 | 279.3 / 257.5 | 79.2 / 86.1 | 20.1 / 13.0 | 18.3 / 13.1 | 79.6 / 86.4 | 18.4 / 13.1 | 17.4 / 13.1 |
| 承認後 | 6.6 / 13.1 | 6.7 / 13.1 | 6.9 / 13.0 | 6.7 / 13.1 | 6.7 / 13.1 | 6.8 / 13.1 | 6.8 / 13.1 |
| 審査中 | 6.7 / 13.1 | 7.1 / 13.1 | 7.2 / 13.0 | 6.8 / 13.1 | 6.9 / 13.1 | 7.0 / 13.1 | 6.9 / 13.1 |
| 承認後 + 4 成分 | 114.4 / 120.4 | 111.4 / 97.2 | 107.0 / 97.0 | 93.6 / 97.4 | 18.9 / 13.1 | 111.8 / 97.1 | 115.3 / 97.1 |
| 審査中 + 4 成分 | 221.9 / 195.7 | 104.0 / 89.3 | 100.1 / 89.4 | 83.7 / 89.5 | 18.1 / 13.1 | 103.4 / 89.2 | 102.1 / 89.4 |
| 審査中、候補 1 | 6.8 / 13.1 | 7.0 / 13.1 | 6.5 / 13.0 | 6.8 / 13.1 | 6.7 / 13.1 | 6.6 / 13.1 | 7.0 / 13.1 |

### どこで判定が変わったか

- [独立 6 成分](../../examples/composition/channels/independent.json)の参照は 4096 状態で SAFE。既定予算の full と禁止条件がないため全探索する refine は 2273 状態で打ち切り。auto と増分初回は局所探索で合計 24 状態を調べ、各必須操作の到達を確認した。増分再実行は 6 成分の経路を再生し、新規探索は 0 状態。読み込みと再生の費用は残った。
- [承認後](../composition-abstraction/approved.json)と[審査中](../composition-abstraction/pending.json)だけなら full は 8 状態で SAFE、12 状態で VIOLATION。auto は両方で full の出力を維持した。明示 refine では順に 4 状態を 2 回、4 状態を 1 回調べた。
- 独立成分を四つ加えると、参照の状態数は 2048 と 3072。既定予算の full は 1890 と 2071 状態で候補上限に達し、旧 auto と増分も INCOMPLETE。新 auto は同じ上限で精緻化を試し、明示 refine と同じ結果を得た。承認後は 2 手目の公開で状態を分割し、各回 4 状態で SAFE。審査中は 4 状態で VIOLATION。提出・公開・却下の 3 手と各手の具体状態が参照と一致した。追加成分の必須操作は指定していない。
- 候補 1 では全方式が INCOMPLETE のまま。auto は最初の全探索の報告を維持した。以上の禁止条件付きモデルで増分検査はキャッシュを作らなかった。

### 使い分けと限界

完走時の判定と反例は全件で参照に一致した。6 条件中 auto が判定できたのは 3 条件から 5 条件に増えた。
全探索の出力を可能な限り保って候補上限で再試行するには auto が使える。
今回のように全探索の打ち切りが予想できる場合は明示 refine が有利だった。
固定スキーマや具体状態数が必要なら full を指定する。[実行例](../../skills/xiryu/references/composition.md#retry-a-tuple-limit-automatically)も参照。

auto が精緻化で完走したとき、`prior_full_states` は同じ予算の別の full 実行から転記した値。
`round_states` は各回の抽象状態数で、全探索の費用は auto の時間とメモリに含まれる。
追加成分のある 2 例では、再試行を含む auto の時間が打ち切りで終わる full より短かった。
実行順序は固定で、完了時の出力処理も異なる。各 3 回の測定からこの逆転の原因は判断できず、
full や旧版に対する高速化は主張しない。小さな例の最大常駐量は起動元由来の下限の影響を受ける。
未知の業務モデルでの改善率や性能の上限は未確認。

## 追加確認（事前計画の集計外）

レビューを受けて分割が続く場合を確認した。「承認後 + 4 成分」に、追加成分の
4 番目の操作を必須とする条件を一つ加えた。リポジトリ直下から再現できる。

```sh
cd research/composition-strategies
python3 -B - <<'PY'
import json, tempfile
from pathlib import Path
from check import manifest, measure
with tempfile.TemporaryDirectory() as directory:
    model = manifest("approved+4")
    model["require"].append("c0.advance3")
    path = Path(directory) / "model.json"
    path.write_text(json.dumps(model))
    for mode in ("full", "auto", "refine", "reference"):
        run, ns, kib = measure(path, mode, 30000 if mode == "reference" else 10000)
        print(mode, run["result"], run.get("round_states"), ns, kib)
PY
```

full は候補上限で INCOMPLETE。auto と refine はどちらも 5 回の抽象探索
（到達状態数 4、8、12、16、16）で参照と同じ SAFE になった。
分割ごとに探索がやり直されるので、一回あたりの候補上限から総費用は決められない。

## 同じモデルで分割を再利用する（M12、#498）

上の追加確認と同じモデルを使う。M12 のバイナリをビルドし、上のスクリプトの
`for mode` から後を次の内容に置き換える。各実行は別プロセスで、同じ一時ディレクトリを使う。

```python
    for mode in ("reference", "refine", "refine-cached", "refine-cached"):
        run, ns, kib = measure(path, mode, 30000 if mode == "reference" else 10000)
        print(mode, run["result"], run.get("round_states"), run.get("reused"), ns, kib)
        assert run["result"] == "SAFE"
```

明示 refine と refine-cached の初回は、上と同じ 5 回の抽象探索で SAFE（終了 0）。
2 回目は c0 と draft の分割を再利用し、16 状態の抽象探索 1 回で SAFE となった。
候補上限を 30000 にした全探索と判定が一致した。この例で減ったのは探索の反復回数で、
読み込みや再検査を含む実行時間の短縮を保証しない。
[公開条件を変えた例](../../skills/xiryu/references/composition.md#reuse-refined-partitions)では
保存した分割が候補上限内に収まらず、初期分割からやり直す場合もある。
