# M33 開封後の判定一覧

各 SHA は上流の差分にリンクする。[事前条件](protocol.md)に従い、複数の変更がある場合も対象の修正を優先した。
括弧内は Box の test/test_box_list.py のテスト名。[直接検査と分母の解釈](README.md#開封後の確認)も参照。

## frozenlist/__init__.py

| 変更 SHA | 判定 | 差分の内容と根拠 |
|---|---|---|
| [1feb7fa2](https://github.com/aio-libs/frozenlist/commit/1feb7fa29ee8dd94513758df770e4df44429bcda) | 対象外 | 版番号のみ（"1.3.3"） |
| [22c6535a](https://github.com/aio-libs/frozenlist/commit/22c6535a19dcfd077896192f2f2a25827634b6ec) | 対象外 | 版番号のみ（"1.5.1.dev0"） |
| [2538a00e](https://github.com/aio-libs/frozenlist/commit/2538a00ef8fd852bc5f4ed18f5da36d118cf83c9) | 対象外 | __all__ の書式と __repr__ の f 文字列化 |
| [266d2b09](https://github.com/aio-libs/frozenlist/commit/266d2b09aea47ced5bb8483a98e6292ce5d72383) | 対象外 | __class_getitem__ のシグネチャ |
| [3b0ffd9b](https://github.com/aio-libs/frozenlist/commit/3b0ffd9b008903e5a57579aa16ebc06005766fc0) | 対象外 | 型引数の Python 3.8 互換分岐を削除 |
| [3d740da6](https://github.com/aio-libs/frozenlist/commit/3d740da6797415680f6621cef3059998dc51a090) | 対象外 | 版番号のみ（"1.4.1.dev0"） |
| [3e0b4c1d](https://github.com/aio-libs/frozenlist/commit/3e0b4c1dca90adab4a4fd84721272ceaf2bfc751) | 対象外 | 型引数用の __class_getitem__ を追加 |
| [3e15fbb2](https://github.com/aio-libs/frozenlist/commit/3e15fbb255600dbeb10d2d9943bf11462a8f8486) | 対象外 | 版番号のみ（"1.3.1"） |
| [457b28e2](https://github.com/aio-libs/frozenlist/commit/457b28e247af3df54e3ab946b34e8ef3d12d691d) | 対象外 | 版番号のみ（"1.4.1"） |
| [46936c19](https://github.com/aio-libs/frozenlist/commit/46936c19e09e457932dbb3db264796bba9a36225) | 対象外 | 版番号のみ（"1.6.2"） |
| [48324aff](https://github.com/aio-libs/frozenlist/commit/48324affeecc2fff8f84f38368f720426c0354cf) | 対象外 | 版番号のみ（"1.8.0"） |
| [4ac901ce](https://github.com/aio-libs/frozenlist/commit/4ac901ce08cefe65aba99ccf6c97a145371d011e) | 対象外 | 空行を追加 |
| [4c8207aa](https://github.com/aio-libs/frozenlist/commit/4c8207aac1a9f8865c444eb0622f4b0a6151a571) | 対象外 | 版番号のみ（"1.6.0"） |
| [52488374](https://github.com/aio-libs/frozenlist/commit/52488374586961418efc18c238be25d4756f5a94) | 対象外 | 版番号と引用符の書式 |
| [53b9ccff](https://github.com/aio-libs/frozenlist/commit/53b9ccfff701a142f14931ebbcc753bf1cfe1df2) | 対象外 | 版番号のみ（"1.3.2"） |
| [5667ab9b](https://github.com/aio-libs/frozenlist/commit/5667ab9bf3fc8602d8fc95ded794bda7c0d40674) | 対象外 | 版番号のみ（"1.7.1.dev0"） |
| [5cf7bcc6](https://github.com/aio-libs/frozenlist/commit/5cf7bcc6870512b2f92bf1b65592add6726fe56c) | 対象外 | NO_EXTENSIONS による C 拡張の読み込み制御 |
| [63cbd49b](https://github.com/aio-libs/frozenlist/commit/63cbd49b3df13fcd661ae79e5e2eb66c46a1684a) | 対象外 | 版番号のみ（"1.7.0"） |
| [7b65e795](https://github.com/aio-libs/frozenlist/commit/7b65e795a63aac1d823453510444f3981b296dc1) | 対象外 | 版番号のみ（"1.4.0"） |
| [91991e39](https://github.com/aio-libs/frozenlist/commit/91991e39d37700f4200a11cb24f6318872aac971) | 対象外 | 版番号のみ（"1.5.0"） |
| [94c57c8d](https://github.com/aio-libs/frozenlist/commit/94c57c8d519787eed65dbdc56f0cab2f0df223df) | 対象外 | 版番号のみ（"1.3.0"） |
| [9f1e15f4](https://github.com/aio-libs/frozenlist/commit/9f1e15f48a5f2c5802516a79cc520e726ceb7360) | 対象外 | 版番号のみ（"1.3.0a0"） |
| [a3a2cf2f](https://github.com/aio-libs/frozenlist/commit/a3a2cf2fd6f4be35d73e30866be0cbc9bd374bf5) | 対象外 | 版番号のみ（"1.2.0"） |
| [b08b3073](https://github.com/aio-libs/frozenlist/commit/b08b3073b42dc7f8002e3caade37c2c1acbfc8be) | 対象外 | 凍結後に使える __hash__ の追加 |
| [b71742c6](https://github.com/aio-libs/frozenlist/commit/b71742c67fd23625e79ec1618ce18aaeb76ea0bd) | 対象外 | 版番号のみ（"1.6.1"） |
| [b92916d1](https://github.com/aio-libs/frozenlist/commit/b92916d1aa2e13f3d50a33d1cb6f30fe9e6a0651) | 対象外 | __class_getitem__ の Python 3.9 互換分岐 |
| [cb36d35d](https://github.com/aio-libs/frozenlist/commit/cb36d35de6ac24ebe7929d642718c2281edbac81) | 対象外 | 版番号のみ（'1.1.1'） |
| [d953baa4](https://github.com/aio-libs/frozenlist/commit/d953baa45a8d29562308300842bbc36bbdc075e8) | 対象外 | 空行を削除 |
| [da9a56ae](https://github.com/aio-libs/frozenlist/commit/da9a56ae8951d4b87f4f568f9dadd000e2f9d545) | 対象外 | 版番号のみ（'1.1.0'） |
| [e203d610](https://github.com/aio-libs/frozenlist/commit/e203d610eaf5aa6bebcfe56894c84f3cdb0d765d) | 対象外 | 未使用の typing.Tuple のインポート |
| [e93a233f](https://github.com/aio-libs/frozenlist/commit/e93a233f8b534ed83d22c16727bc9e7510f8fc03) | 対象外 | 版番号のみ（"1.6.1.dev0"） |
| [ef1e9f3a](https://github.com/aio-libs/frozenlist/commit/ef1e9f3ad5206fea10634b7601e308048e9c478b) | 対象外 | 版番号のみ（"1.4.2.dev0"） |
| [f9f33231](https://github.com/aio-libs/frozenlist/commit/f9f332314046a5ab5d38fd920bc492c619d51183) | 対象外 | __hash__ の凍結判定と例外メッセージ |

## box/box_list.py

| 変更 SHA | 判定 | 差分の内容と根拠 |
|---|---|---|
| [0bfcb2d3](https://github.com/cdgriffith/Box/commit/0bfcb2d37ddc4c60f5aa48a8c258f8a324e24d18) | 対象外 | シリアライズ引数などの Optional 注釈 |
| [25caeb5d](https://github.com/cdgriffith/Box/commit/25caeb5d9b33143c4829fc4dae5b7eb8b14fae9a) | 見逃し | 自己追加（test_extend_self） |
| [4a505124](https://github.com/cdgriffith/Box/commit/4a505124686c1f0b79ea84bb292aec331ee70f51) | 対象外 | pathlib.Path のインポートを削除 |
| [4b66113d](https://github.com/cdgriffith/Box/commit/4b66113d193690191d488e45818f80a1f7f85285) | 対象外 | コンバーターのインポート順 |
| [580663d4](https://github.com/cdgriffith/Box/commit/580663d45f6af6881f3da2989ddc1b4ddd601a3e) | 対象外 | 型注釈と TOON シリアライズの追加 |
| [70794d11](https://github.com/cdgriffith/Box/commit/70794d11a115dbc15dce54da764e7d3ac84f2133) | 見逃し | 再初期化（test_reinitialize_without_values_clears_contents） |
| [9170539f](https://github.com/cdgriffith/Box/commit/9170539f2f41fe800e4074488ec0a6979e40473d) | 対象外 | from_json など読み込み時の引数 |
| [91cc956a](https://github.com/cdgriffith/Box/commit/91cc956aa2d480202aebb21cda01e19d351624b5) | 対象外 | default_box 設定時のドット区切りの代入 |
| [985df838](https://github.com/cdgriffith/Box/commit/985df83887c8a72625c8e86cef2b8a3276b93013) | 対象外 | repr 表示 |
| [a23451d2](https://github.com/cdgriffith/Box/commit/a23451d2869a511280eebe194efca41efadd2706) | 対象外 | 循環参照への対応とタプル添字の追加 |
| [e61a7d23](https://github.com/cdgriffith/Box/commit/e61a7d238f9def9faa81ed05f84ab3e76c95271a) | 対象外 | _convert のネスト変換と to_list の注釈 |
| [e6d83100](https://github.com/cdgriffith/Box/commit/e6d83100b32019eca1f53bc14544e8e353229217) | 見逃し | 加算の戻り値（test_add_keeps_boxlist_and_converts） |
| [ec0be743](https://github.com/cdgriffith/Box/commit/ec0be743d556dd453b83fb95b7c1420edb241ef7) | 見逃し | スライスの戻り値（test_slice_returns_a_box_list） |
| [f5c326c9](https://github.com/cdgriffith/Box/commit/f5c326c9d498cb1bfaabc8f51441ac81f1ec3844) | 対象外 | super() の記法と TOML 出力 |
