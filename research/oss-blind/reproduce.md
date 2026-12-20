# 履歴評価の再実行

Linux のビルド済みチェックアウトで CaDiCaL、Git、tar、Python 3.13.5、uv を使用した。
上流の過去のソースとテストを実行する。信頼できる履歴を確認し、機密・本番環境から切り離した
使い捨ての環境で実行する。履歴の取得と依存の準備後はオフラインで実行できる。
一時コピーはサンドボックスではない。Sorted Containers は古い collections API と
nose のためテスト対象のプロセスに限って Python 3.9 を使用する。

```sh
p=research/oss-blind
w=$(mktemp -d)
git clone https://github.com/tkem/cachetools.git "$w/cachetools"
git clone https://github.com/grantjenks/python-sortedcontainers.git "$w/sorted"
uv venv --python 3.9.25 "$w/env"
export BLIND_PYTHON="$w/env/bin/python"
uv pip install --python "$BLIND_PYTHON" pytest==7.4.4 nose==1.3.7
python3 -B "$p/run.py" "$w/cachetools" "$w/a"
python3 -B "$p/compare.py" cachetools "$w/a/raw.json"
python3 -B "$p/sorted/replay.py" "$w/sorted" "$w/b"
python3 -B "$p/compare.py" sorted "$w/b/raw.json"
```

各実行器の終了0は記録完了を示す。テスト失敗も記録に含む。
compare は記録の件数、両版、比較手法、各2回の一致を調べ、時間以外を初回の
記録と比較する。終了0で matched 14 pairs、matched 12 pairs を期待する。
ログは番号、版、検査、反復ごとに出力先に保存する。差が出た場合は
該当するログ、上流環境、CLI の版を調べる。障害として採用するかの判定は別途人手で行う。

## 開発時の生成物を照合する場合

下記は上記の変数を使用する。両方の prepare は初期固定 Plan に見逃しがあるため終了3。
出力先は新規とし、生成し直した Plan を採点用の固定ファイルに上書きしない。

```sh
sh "$p/prepare.sh" "$w/cachetools" "$w/c" || test "$?" = 3
sh "$p/sorted/prepare.sh" "$w/sorted" "$w/d" || test "$?" = 3
for item in "$p:$w/c" "$p/sorted:$w/d"; do
  dir=${item%:*}
  out=${item#*:}
  cmp "$dir/pairs" "$out/pairs"
  cmp "$dir/fixed.json" "$out/train/plan.json"
  cmp "$dir/sample.json" "$out/train/sample/plan.json"
  cmp "$dir/selected.json" "$out/train/round-1/candidate-1/plan.json"
  cmp "$dir/selected.toml" "$out/train/round-1/diagnosis/review-obs-1.toml"
done
```

## 開封後の補足検査

```sh
python3 -B "$p/after/replay.py" "$w/sorted"
```

親で2回ずつ CONFORMANCE_VIOLATED / ENABLED_REJECTED（終了1）、修正版で2回ずつ
CONFORMS（終了0）を期待する。確認できた場合のスクリプトの終了は0。
固定した盲検の結果ファイルは変更しない。
