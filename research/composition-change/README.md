# 公開中の記事を再編集する変更の検査（#473）

## 例の判断記録と観測境界

架空の編集部で、原稿の承認とウェブサイトの公開を別の担当が管理する。
初期状態は原稿が編集中、サイトが非公開。各操作の結果は適用または拒否で、
拒否時は両者の状態を変えない。

| 操作 | 適用条件 | 変化 |
|---|---|---|
| draft.approve | 編集中 | 承認済みになる |
| draft.reopen | 承認済みかつ非公開 | 編集中に戻る |
| site.publish | 非公開かつ承認済み | 公開になる |
| site.withdraw | 公開中 | 非公開になる |

旧契約 [original.json](original.json) は公開中の編集中原稿を禁止し、
全4操作にそれぞれ到達例があることを要求する。後者は全状態での実行可能性を意味しない。

**判断 E1（例示用）**　公開済みの版を残しながら次の版を編集できるようにする。
公開中の再編集と、それに必要な禁止条件の撤回だけを承認する。公開時に承認を要する条件、
公開停止を含む4操作の到達性は維持する。版の内容と公開先の同一性はモデルに含まれず、
この承認の前提である公開済みの版の不変性は別途確認が必要。
判断記録は実際の利用者の決定を表すものではない。

[editor.py](editor.py) は実装照合用の独立した直列サンプル。
引数なしで旧契約、`--reopen-live` で E1 を適用する。操作名は上表の「.」を「_」に変える。
`draft_state` は `editing` / `approved`、`site_state` は `offline` / `online` を返す。

## 再現

ビルド済みのリポジトリ直下で実行する。CaDiCaL と Python 3.11 以上を使う。

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/composition-change
"$x" compose --json "$d/original.json"   # SAFE (0)
"$x" compose --json "$d/reopened.json"   # SAFE (0)
"$x" compose --json "$d/original.json" "$d/reopened.json"  # CHANGED (1)
python3 -B tests/test_composition_change.py                # 4 tests OK (0)
```

## 結果（xiryu 0.15.0）

各成分で自分の2操作の到達性を調べると両方 SAFE。成分の仕様を固定したまま、
接続条件と合成後の要件だけを変えた。[回帰テスト](../../tests/test_composition_change.py)は
次の各変更を旧契約から独立に作る。比較不能の例だけは状態名も変える。

| 変更 | 候補単独、または比較の結果 | 旧要件の評価 |
|---|---|---|
| 必須操作の列挙順を反転 | MATCH (0) | 禁止条件と全必須操作を維持 |
| 原稿を再編集する際に公開状態を問わなくする | VIOLATION (1) | 禁止条件を破る。判断 E1 の反映前は未承認として扱う |
| 上の変更に加え禁止条件を撤回した [E1 版](reopened.json) | 単独 SAFE (0)、比較 CHANGED (1) | 禁止条件を緩和し、4操作の到達性を維持 |
| E1 版から旧版へ逆方向に比較 | CHANGED (1) | 再編集の制限を強化。E1 で可能になった操作列を失う |
| 公開停止には編集中の原稿を要求 | BLOCKED (1) | 公開中に編集に戻れず、公開停止が不能 |
| 上記に加え公開停止の必須指定も削除 | 単独 SAFE (0)、比較 CHANGED (1) | 禁止条件は維持。旧必須操作の喪失は E1 の対象外 |
| online を published に改名 | 単独 SAFE (0)、比較 ERROR (2) | 列挙値の対応がなく比較不能 |
| E1 との比較を深さ1で打ち切り | INCOMPLETE (3) | 結論を保留 |

E1 版は旧版の3状態に「編集中・公開」が加わる。
`delta.regressions.violations.live_draft` の反例は承認、公開、再編集の順で、
3手目を旧版だけが拒否した。新版では禁止条件を削除しているので末尾の
`violations` は空になる。公開停止の削除例では、旧版で承認、公開、公開停止が
可能だったことを `delta.impact.first_divergence.blocked` で確認できる。
変更の承認や強化・緩和の判断は、差分を上記の要件と突き合わせた人の解釈である。

## 直列実装との照合

テストは両版で `test plan generate --compose` を1回ずつ実行する。
各到達状態へ最短の1経路で進み4操作を個別に試す。生成した Plan を固定し、
同じ `conformance --plan` に両実装を渡した。

| Plan | 実装 | 結果 |
|---|---|---|
| 旧版 | 旧版 | CONFORMS (0)、12ケース、24手、拒否8回 |
| 旧版 | E1 | CONFORMANCE_VIOLATED (1)、再編集を適用、GUARD_FALSE |
| E1 | 旧版 | CONFORMANCE_VIOLATED (1)、再編集を拒否、ENABLED_REJECTED |
| E1 | E1 | CONFORMS (0)、16ケース、40手、拒否9回 |

不一致はいずれも承認、公開に続く3手目。公開状態を保ったまま、E1 実装だけが
編集中に遷移した。比較は明示的に列挙した有限の積に限られる。実装の検査範囲は
各ケースで観測した2項目と操作結果で、同じ状態への別経路、実際の更新の原子性、
同時実行、ページの内容や外部への副作用は確認していない。
