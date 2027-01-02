# xiryu 0.16.0

合成検査 `compose` の増分検証と新旧比較、比較結果から実装照合用のテストを作る機能、Python の公開 API に対する検証漏れの検出を加えたマイナーリリースです。新しい機能はすべて追加のオプションやサブコマンドで使います。

## 主な追加・改善

### `compose` の探索戦略（`#489`〜`#502`）

- `--strategy auto` は、必須操作の到達性を成分ごとに確かめ、全探索を省ける場合があります。禁止条件があるモデルでは、全探索が候補の上限に達したときに精緻化と依存範囲ごとの探索を試します。
- `--strategy refine` は抽象化した反例を具体化し、実際には起きない反例を除きます。`refine-cached` は前回の状態分割を、`impact` は変更の影響を受けない範囲の結果を、`--incremental` は到達経路を再利用します。この3つはモデルと同じ場所の `.xiryu-cache/` に保存するので、必要なら `.gitignore` に加えてください。
- 既定は全探索の `full` です。新しいオプションを付けない場合の JSON は、これまでと同じ `xiryu-compose/v1` です。`--strategy`、`--incremental`、`--observe` などを使うとスキーマが変わることがあるので、先に `schema` を確認してください。

### 新旧モデルの観測の比較（`#504`〜`#510`）

- `compose OLD MODEL` は、到達する遷移が同じなら旧版の探索結果を再利用します。出力の形式は変わりません。
- `compose --observe OWNER OLD MODEL` は、選んだ成分から見える操作と状態の履歴を比べ、差があれば最短の例を示します。
- `--refusals` は拒否された操作も比較に含めます。`--suggest-observations` は、差を見分けるために追加で観測すべき成分を、最少の数で提案します。

### 差を再現する実装テスト（`#512`〜`#520`）

- `test plan generate --compose MODEL --against OLD --observe OWNER` は、新旧の差を再現する固定プランを作ります。`--shortest-common` は両版に共通する最短の入力列を、`--cover-differences` は最初に差が現れる遷移ごとのテスト群を作ります。
- `test plan summarize` は、新旧の実装の照合結果を差分ごとに集約します。
- `conformance --continue-on-violation` は、固定プランで違反が見つかっても次のケースを続け、複数の違反を1回で報告します。

### Python の公開 API の検証漏れ（`#527`〜`#535`）

- `test source --api-coverage` は、公開操作のうちモデルに対応がないものを列挙します。`--structure --probe-python` で信頼するドライバーを実行すると、呼ばれていないものも分かります。確認が必要なら終了値3です。
- `--suggest-tests`、`--suggest-sequences`、`--select-checks` は、足りない検査の候補を提案します。xiryu が候補を実行することはありません。

### list との比較（`#539`〜`#564`）

- `test source --api-coverage --compare-list` は、Python の list と同じ動作を約束するクラス向けに、比較用の検査を生成します。対象は `extend`、`insert`、`pop`、`reverse`、自己追加、再初期化、加算とスライスの戻り値の型、浅いコピー、添字とスライスの代入・削除です。
- `--include-inherited` は、同じファイルの基底クラスと、`collections.abc`、`typing`、`collections.UserList` の基底クラスもたどります。
- **検出できる範囲は限られます。** 公開 OSS の285変更で測ったところ、確認できた14件の修正のうち、提案された検査が見分けたのは3件でした。負の刻みのスライス、負の位置への `insert`、`==`、反復中の変更などは調べません。詳しくは[測定結果](../research/unseen-lists-2/README.md)を参照してください。

### その他

- LTL と公平性の判定を、独立した実装の Tokimori 0.6.0 と照合するテストを CI に加えました（PR `#549`）。
- 同梱のプラグイン例の制限時間を、10秒から既定の30秒に延ばしました（`#554`）。
- リポジトリ内のスキル `design-debt-review` を削除しました。boundary-driven-dev の `bodd-design-debt` を使ってください（PR `#469`）。配布アーカイブには影響しません。

## 更新時の互換性

- 0.15.0 からの変更で、出力の回帰テスト（`tests/golden/`）が持つ既存の期待値は、版番号の表示を除いて変わっていません。
- `xiryu --version` の出力は `xiryu 0.16.0` になります。
- `action.yml` および `contract/action.yml` は `version: v0.16.0` を指定して利用できます。
- 証明カーネル（`xiryu-kernel`、`xiryu-proof`）の変更は、版番号だけです。
