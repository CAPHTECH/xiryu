# 隔離PoCの再現手順

対象は xiryu 870436e84bfc0ae7689327fe506d7c74e6b5afe4 の Linux checkout。ここにあるファイルは実験用で、製品SDKには組み込まない。リポジトリ直下から実行する。検証に使ったバージョンは親の報告書を参照。専用の作業環境を使い、Pythonの最適化モードは無効にする。実験は現在のHEADの追跡ファイルから実装とSDKを取り出す。未コミットのアプリ変更は取り込まない。

## 同じ入力で比較する

```sh
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release)
(cd sdk/typescript && npm ci && npm run build)
(cd sdk/rust && cargo fetch --locked)
# CaDiCaL と pytest が PATH 上にある環境で実行
P=research/payment-mutation/poc
W=$(mktemp -d)
for lang in python typescript rust; do
  python3 -B "$P/run.py" "$lang" "$W/full" || exit 1
done
python3 -B "$P/summarize.py" "$W/full" "$W/runs.csv"
```

各起動は新しい一時ツリーを作り、そのパスを最初に表示する。調査用にツリーを残す。出力先は上書き禁止。TSのnode_modulesだけ元checkoutのインストールを参照する。SDKは同一、アプリはコピー内のもの。Rustはオフラインビルド。テストコマンドとハッシュは各 runs.json に記録する。変異候補を必ず原本に対して適用し、1件ずつ新規プロセスを起動。baselineとrestoredでは同じ観測用コードを入れた原本を実行し、最後に計測用の印も取り除く。比較用の型注釈、Rustのテスト関数などは実験ツリーにのみ存在する。

別の3言語は対応するSDKのビルド環境を用意してから以下を実行。Gradleは依存取得済みの状態で使う。

```sh
for lang in go swift kotlin; do
  python3 -B "$P/extra.py" "$lang" "$W/full" || exit 1
done
```

## 外部ツールを試す

以下は実験の手順。各ツールごとに別の空ディレクトリを用意する。ディレクトリ全体を使い捨てる。通常開発ツリーに --in-place を指定しない。各ツールの未加工スコアはエラーを含み得るため、ログと内側の判定を確認する。

```sh
ROOT=$PWD
P=$ROOT/research/payment-mutation/poc
export XIRYU_BIN=$ROOT/xiryu-forge-rs/target/release/xiryu
for lang in py ts rs; do
  mkdir "$W/$lang"
  git archive HEAD sdk examples/api examples/conformance/payment | tar -x -C "$W/$lang"
done
```

### Python

```sh
cp "$P/mutmut.toml" "$W/py/pyproject.toml"
python3 -m venv "$W/env"
"$W/env/bin/python" -m pip install mutmut==3.10.0 pytest==9.2.0
(cd "$W/py" && "$W/env/bin/mutmut" run --max-children 1)
# この版では stats で対象テストなしと停止。変異生成済みのコピーを確認して次へ
"$W/env/bin/python" -B "$P/forced.py" "$W/py/mutants" "$W/forced"
```

forced.py は今回のソースと版の生成関数番号70〜80だけを使う。番号・関数名の一致を確認すること。MUTANT_UNDER_TEST を payment.x_payment__mutmut_80 のようにプロセス生成前に設定する。公開CLIの安定した選択APIとしては扱えない。通常の実行では対象ソースを examples ディレクトリ経由で import せず、ファイルの親を sys.path に載せて payment としてロードする。

### Rust

```sh
cargo install cargo-mutants --locked --version 27.1.0 --root "$W/tools"
export PATH="$W/tools/bin:$PATH"
cat "$P/unit.rs" >> "$W/rs/sdk/rust/src/bin/payment.rs"
(
  cd "$W/rs/sdk/rust"
  for arm in U D UD; do
    case "$arm" in
      U) opt=--bin=payment ;;
      D) opt=--test=payment ;;
      UD) opt=--no-fail-fast ;;
    esac
    mkdir "$W/rs$arm"
    cargo mutants --in-place --file src/bin/payment.rs -F '::(reset|step)' \
      --timeout 30 -o "$W/rs$arm" --cargo-test-arg="$opt"
  done
)
```

生存変異がある場合の非ゼロ終了を実験全体の起動失敗と混同しない。各回の mutants.json の位置と差分を突合する。生成順、ログファイルの通し番号だけで結合しない。

### StrykerJS

```sh
export REAL_CLI=$XIRYU_BIN
cp "$P/stryker-proxy.py" "$W/spy"
chmod +x "$W/spy"
export XIRYU_BIN=$W/spy
cp -r "$ROOT/sdk/typescript/dist" "$W/ts/sdk/typescript/"
sed -i 's/service.mjs/service.ts/' "$W/ts/sdk/typescript/driver.mjs"
sed 's/let state, risk, authorized, retries;/let state: string, risk: boolean, authorized: boolean, retries: number;/;s/step(action)/step(action: string)/' \
  "$W/ts/examples/conformance/payment/service.mjs" > "$W/ts/examples/conformance/payment/service.ts"
sed 's/service.mjs/service.ts/' "$P/unit.mjs" > "$W/ts/sdk/typescript/unit.vitest.test.mjs"
(
  cd "$W/ts"
  npm init -y
  npm install --ignore-scripts @stryker-mutator/core@10.2.0 vitest@5.1.2
  export STATS="$W/Vitest"
  mkdir "$STATS"
  cat > stryker.config.json <<JSON
{
  "mutate":["examples/conformance/payment/service.ts:24:0-24:87"],
  "testRunner":"command", "coverageAnalysis":"off",
  "commandRunner":{"command":"cd sdk/typescript && $W/ts/node_modules/.bin/vitest run payment.vitest.test.mjs"},
  "reporters":["clear-text","json"], "concurrency":1, "timeoutMS":10000,
  "ignorePatterns":["!sdk/typescript/dist/**"]
}
JSON
  node_modules/.bin/stryker run
  cp reports/mutation/mutation.json "$STATS/stryker.json"
)
```

Node 26 で子プロセスが型消去可能な .ts を直接ロード。コマンドでは空白を含まない一時パスを使用。U は単体ファイル、UD は --no-file-parallelism と両ファイルを指定。境界検査は STRONG=1。Jest は $ROOT/sdk/typescript/node_modules/.bin/jest --runInBand payment.jest.test.cjs を使う。各回で STATS を空の別ディレクトリに向ける。spy は変異ID別にJSONを保存する単発・直列用。dry run と ID 0 の区別が必要。

## 境界探索と再実行

```sh
spec=examples/api/payment_v2_design.dsl
obs=examples/api/payment_diff_obs.toml
python3 -B scripts/dsfl_plan.py generate --domain workflow \
  --req examples/api/payment_v2_capabilities.txt --boundaries complete_authorization \
  "$spec" "$obs" > "$W/search.json"
cp "$W/search.json" "$W/ts/examples/conformance/payment/plan.json"
# VitestのDSFLのみでStrykerを再実行。STATS=$W/BFS。今回の生存変異はID 3
python3 -B scripts/dsfl_plan.py extract "$W/BFS/3.json" > "$W/one.json"
```

抽出ケースを元Plan末尾に追加し、元のDSFL・観測定義と整合した入力ダイジェストを維持する。今回の merged.json は探索で使った要求ファイルのハッシュを含むが、元の手書き2件の出自を示すものではない。再びStrykerを実行し、対象行・置換・位置が一致することを確認する。最小化用の回だけ cleanTempDir=false にし、**変異スイッチを含む方**のサンドボックスのdriverを選ぶ。

```sh
__STRYKER_ACTIVE_MUTANT__=3 python3 -B scripts/dsfl_plan.py minimize \
  "$W/BFS/3.json" "$spec" "$obs" --cmd "node $SANDBOX/sdk/typescript/driver.mjs" > "$W/min.json"
# $SANDBOX は残した計装済みツリー。変異指定なし、3、指定なしの順で再生
"$REAL_CLI" conformance --domain workflow "$spec" "$obs" --plan "$W/min.json" \
  --cmd "node $SANDBOX/sdk/typescript/driver.mjs" --check-properties --json
```

この例に限定して最小化の呼び出しは4回。2回の初期再現と2つの削除候補の検査。変異の選択番号はツールや版、ソース位置が変わると再利用できない。
