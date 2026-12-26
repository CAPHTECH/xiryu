# 実測結果（#316 手続き的並行処理 DSFL PoC）

集計正本: [results.json](results.json) / 意味論・条件: [PROTOCOL.md](PROTOCOL.md)

## 1. Peterson 3 条件の再現と Path A/B 照合

| 変種 | `.proc` 行数 | 生成 `.xry` 行数 | 到達状態数 | 遷移数 | デッドロック | Path A↔B 照合 | BMC（`steps=10`） | `induction`（補助なし） | `induction`（補助あり） |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- | :--- | :--- |
| `peterson_atomic` | 17 | 15 | **10** | 16 | 0 | `MATCH` | `VERIFIED` (0, 15.49ms) | `INCONCLUSIVE` (3) | `VERIFIED` (0, k=2, 7.86ms) |
| `peterson_flag_then_turn` | 15 | 17 | **20** | 34 | 0 | `MATCH` | `VERIFIED` (0, 18.82ms) | `INCONCLUSIVE` (3) | `VERIFIED` (0, k=2, 9.14ms) |
| `peterson_turn_then_flag` | 15 | 17 | **32** | 60 | 0 | `MATCH` | `VIOLATION` (1, 18.49ms) | `INCONCLUSIVE` (3) | — |

- 3 変種とも Issue #316 の独立 BFS 予備結果（**10 / 20 / 32 状態**）と完全一致し、Path A（生成 `.xry` の独立 BFS）と Path B（AST 直接 BFS）は状態集合・ラベル付き遷移集合・デッドロック数・違反判定のすべてで 1 対 1 一致した。
- `BMC` の `VERIFIED` は `<= 10` ステップの有界検査であり、無制限証明は補助不変条件付き `mode induction`（DRAT 証明済み）で得た。補助なし `induction` は `INCONCLUSIVE`（終了 `3`）となり、安全とも違反ともみなさない。

## 2. 逆順反例のソース復元（`peterson_turn_then_flag`）

`xiryu check --json --full-trace` の反例（6 ステップ）を元ソース行と割り込み区間へ復元した出力:

1. `Worker[1]` line 7 (`turn = j`) — `P1.turn=0`（変化なし: 初期 `turn=0`）
2. `Worker[0]` line 7 (`turn = j`) — `P0.turn=1` (`turn: 0 -> 1`) — **`Worker[1]` が line 7 (`turn = j`) と line 8 (`flag[i] = true`) の間で停止中**
3. `Worker[0]` line 8 (`flag[i] = true`) — `P0.flag=true` (`flag_0: false -> true`) — **`Worker[1]` が line 7 と line 8 の間で停止中**
4. `Worker[0]` line 9 (`await !flag[j] or turn == i`) — `P0.enter` — **`Worker[1]` が line 7 と line 8 の間で停止中**
5. `Worker[1]` line 8 (`flag[i] = true`) — `P1.flag=true` (`flag_1: false -> true`)
6. `Worker[1]` line 9 (`await !flag[j] or turn == i`) — `P1.enter` → 両者が `critical` に入り `count(Worker.critical) <= 1` 違反

## 3. 公平性・活性（`ltl_complete`）と `VACUOUS`

| 条件 | 判定（終了コード） | ステップ数（完全性境界） | 時間 |
| :--- | :--- | ---: | ---: |
| `peterson_atomic` + 両プロセス `weak_fair` | `VERIFIED` (0) | 13 | 1572.93ms |
| `peterson_atomic` + `Worker[1]` のみ `weak_fair` | `VIOLATION` (1) | 2（lasso） | 17.9ms |
| `peterson_flag_then_turn` + 両プロセス `weak_fair` | `VERIFIED` (0) | 28 | **32793.53ms** |
| `vacuous_assume.proc`（`assume turn == 0 and turn == 1`） | `VACUOUS` (3) | — | Path B `MATCH` |

- `peterson_flag_then_turn` では要求部分の中間状態が追加されたため、完全性境界が `13 -> 28` に増え、探索時間は約 **20.9 倍**（1.57s → 32.79s）になった。
- 公平性を片側に落とすと 2 ステップの飢餓 lasso（`P0.atomic(flag,turn)` → `stutter`）を即検出した。

## 4. 原子性解除（De-Atomization）診断

| モデル / `atomic` ブロック | 原子版 | 宣言順分割 | 逆順分割 | 分類 | 実装側で確認が必要な仮定 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `peterson_atomic.proc` line 7–10 (`flag[i] = true; turn = j`) | 10 状態 `VERIFIED` (0) | 20 状態 `VERIFIED` (0) | 32 状態 `VIOLATION` (1) | `SENSITIVE_TO_REORDERING` | 単一ロックは不要（SC 下）だが、**書き込み順の逆転防止（fence / release-acquire / SC）が必須** |
| `check_then_act_atomic.proc` line 5–8 (`await !lock; lock = true`) | 3 状態 `VERIFIED` (0) | 13 状態 `VIOLATION` (1) | — | `REQUIRED_FOR_SEQUENTIAL_INTERLEAVING` | 逐次割り込みでも破れるため、**CAS / ロック / トランザクションによる原子実行が必須** |

## 5. Path A 変換器への変異注入（`peterson_flag_then_turn.proc`）

| 注入した変換バグ | 検出 | 検出理由（Path B 照合） |
| :--- | :--- | :--- |
| `drop_await_guard` | ○ | state set (32 vs 20), edge set (64 vs 34), violation (True vs False) |
| `swap_atomic_order`（非原子隣接代入の入替） | ○ | state set (32 vs 20), edge set (60 vs 34), violation (True vs False) |
| `corrupt_assign_value` | ○ | state set (42 vs 20), edge set (82 vs 34), violation (True vs False) |

合計 **3/3 検出**。なお、初回実行で `peterson_atomic.proc` の `atomic` ブロック内にある異なる 2 変数への代入を入替えても意味的に等価（検出されないのが正当）だったため、非原子の `peterson_flag_then_turn.proc` を対象に変更した。

## 6. 手書きモデルとの比較

| モデル | モデル行数 | 安全性行数 | 活性行数 | 手動 PC 数 | 重複プロセス定義 | 逆順変異の表現 | 安全性時間 | 活性時間 |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- | ---: | ---: |
| 手書き Core `.xry`（`examples/poc_peterson/`） | 14 | 10 | 11 | 2 | 2 | **不可**（`p0_req` / `p1_req` が一括） | 8.79ms | 435.36ms |
| 手書き宣言的 DSFL（`examples/declarative/peterson_*`） | 14 | 10 | 11 | 2 | 2 | **不可**（同上） | 13.71ms | — |
| 手続き PoC（`peterson_atomic.proc` / `flag_then_turn.proc`） | 17 / 15 | —（モデル内 `invariant`） | —（オプション） | **0** | **0** | **可**（文の入替・解除診断） | 7.86ms / 9.14ms（補助あり） | 1572.93ms / 32793.53ms |

- **記述量と保守性**: 2 プロセスの小規模例では総行数に大差はないが、手動 PC 変数とプロセスごとのコピペが 0 になり、`turn -> flag` のような中間状態を伴う変異や原子性解除が直接表現できる。
- **速度差**: 手続き PoC の `peterson_atomic` の `ltl_complete` が手書き `.xry`（435.36ms）より遅い（1572.93ms）のは、生成 `action` 名・`weak_fair` 指定やプロセスインスタンス展開の差による。非原子化（`flag_then_turn`）では状態数倍増（10→20）により完全性境界が `13 -> 28` へ伸びて 32.79s となった。

## 7. 限界と後続課題

- 複数共有変数を参照する複合式（例: `await !flag[j] or turn == i`）は 1 遷移内で原子的に評価している。式内部の読み取り順・割り込みは未モデル化であり、後続で一時 PC に分割する場合は弱双模倣（stuttering 等価）による射影照合が必要。
- 逐次一貫性（SC）のみを対象としており、弱メモリ（TSO / ARM 等）のストアバッファ、動的プロセス生成、チャネルは未対象。
- `#312` / `#313`（合成検証）とは共有変数インターフェースの assume/guarantee 境界で接続すべきであり、モノリシックな展開はスケールしない。
- `#29`（実行履歴検査）との接続には、`ActionMap` のラベルに沿った実ランタイム計測（書込・fence・クリティカル出入り）が必要。**モデル上の `VERIFIED` から実装全体の正しさは推論できない。**
