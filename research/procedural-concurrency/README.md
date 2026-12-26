# 手続き的並行処理 DSFL と原子性の仮定の検証（#316）

有限個のプロセスを手続き的に記述し、既存の Xiryu Core（`.xry`）へ変換して共有変数の更新途中の割り込み・原子性仮定・公平性仮定を検証する**隔離 PoC** です。既存の `xiryu-kernel`、`xiryu-forge-rs`、CLI、出力契約には一切手を入れていません。

## 要旨・採用判断

- **判断: 現時点では隔離 PoC に留め、本番 CLI へはまだ組み込まない。**
- 理由（良かった点）:
  - 手書きの `pc0`/`pc1` と重複プロセス記述をなくし、Issue #316 の Peterson 3 条件（`10 / 20 / 32` 状態）と逆順反例をそのまま再現できた。
  - 反例をプロセス ID・元ソース行・文・共有変数差分・**割り込み区間**へ復元できた。
  - 原子性解除診断により、`check_then_act`（逐次割り込みで即違反: `REQUIRED_FOR_SEQUENTIAL_INTERLEAVING`）と `Peterson`（宣言順は安全・逆順で違反: `SENSITIVE_TO_REORDERING`）を区別できた。
  - 独立した AST 参照実行器（Path B）により Path A 変換器への変異注入 **3/3** を検出できた。
- 理由（まだ本番組み込みを見送る点）:
  - 複合式・複数共有読み取りの途中割り込み分割（一時 PC の導入と弱双模倣・stuttering 照合）が未実装。
  - `peterson_flag_then_turn` の `ltl_complete`（`k=28`）は **32.8s** かかり、`peterson_atomic`（`k=13`, **1.6s**）の約 21 倍のコストとなった。非原子化による状態爆発への対処（補助不変条件の合成・対称性削減・部分順序削減など）が未整備。
  - 弱メモリモデル、動的プロセス生成、チャネル、および実ランタイム実行履歴（`#29`）への計装は対象外。
- **本番昇格の条件**: (1) 複数読み取り式の分割と射影照合関係の定義、(2) 3 プロセス以上や実業務モデルでの探索時間・記述量比較、(3) `skills/xiryu/` および CLI 契約の更新を同一 PR で実施。

## ファイル構成

- [PROTOCOL.md](PROTOCOL.md): 遷移粒度・`critical`/`atomic` 意味論・公平性・Path A/B 照合・`#312`/`#313`/`#29` 接続条件
- [proc_dsfl.py](proc_dsfl.py): パーサー、Path A（`.xry` 変換）、Path B（独立 AST BFS）、独立 `.xry` BFS 照合、ソース反例復元、原子性解除診断、変異注入
- [models/](models/): `peterson_atomic.proc`, `peterson_flag_then_turn.proc`, `peterson_turn_then_flag.proc`, `check_then_act_atomic.proc`, `vacuous_assume.proc`
- [run_study.py](run_study.py): 再現スクリプト（`--write-results` で `results.json` を再生成）
- [RESULTS.md](RESULTS.md) / [results.json](results.json): 実測結果の詳細

## 再現コマンド

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B research/procedural-concurrency/run_study.py --write-results
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tests python3 -B -m unittest -v tests/test_procedural_concurrency.py
```
