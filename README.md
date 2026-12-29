# MiniDVR2ProRes

**Mini DVR (NTSC) の録画AVIを、DaVinci Resolve で編集しやすい MP4 / ProRes に変換する Windows 用ツール**

*Converts Mini DVR (NTSC) captures — AVI files that hold one video field per frame — into MP4 / ProRes for DaVinci Resolve, keeping every field and the correct 4:3 picture.*

[open-minidvr-50i](https://github.com/eonflux7/open-minidvr-50i) のファームで録画した AVI は、1フレームに「1フィールド」(704×240)しか入っていません。そのままでは縦に潰れて見えるうえ、AVIヘッダのフレームレートや長さも正しくありません。このツールは、そうした AVI を正しく組み直します。
minidvr-50iでもコンバートツールは配布されていますが、使い勝手に難があります。また、GR8dvrのコンバートツールでは出力映像に色調整やトリミングがされてしまいます。
以上の理由から、撮影した映像を最良の状態で得るためにこのツールを作成しました。


> 本プロジェクトは上記のプロジェクトとは無関係の、非公式のツールです。それらのコードは含みません。

## 特長

- **全フィールドを残して**、59.94p または 29.97i に組み直す(縦に潰れない、4:3)
- **フィールド順(tff / bff)を映像から自動判定**(録画ごとに上下フィールドの並びが違うため)
- AVIヘッダの誤ったフレームレート/長さを補正し、NTSC の 59.94 に合わせる。録画開始時に欠落するフィールドも補う。録画中に映像だけ止まっていた場合は静止画で補って音声と同期させる
- 周囲を数ピクセルトリミングして、上端の暗い線を隠す(4:3 のまま)
- **斜め縞ノイズを除去**(既定で有効)。アナログ経路の干渉による斜め縞と、色副搬送波の輝度への漏れを、フィールド段階で周波数ノッチフィルタにより消す。GUI のチェックボックス / `--no-destripe` で無効化、`--destripe-strength 0.7` のように強さも調整できる
- 変換結果を一覧表示し、出力フォルダをワンクリックで開く
- GUI とコマンドラインの両対応。管理者権限なしでインストールできる

## 出力

| 選択肢 | 内容 | ファイル名 |
|---|---|---|
| **MP4**(既定) | H.264、960×720、59.94p、正方画素 4:3。Windows で再生・サムネイル表示でき、Resolve でも軽快に編集できる | `元の名前_h264.mp4` |
| ProRes edit60sq | ProRes 422 HQ、960×720、59.94p、正方画素 4:3 | `元の名前_edit60sq_prores.mov` |
| ProRes archive | ProRes 422 HQ、インターレース 29.97i。全フィールドを無劣化で保存する元データ用 | `元の名前_archive_prores.mov` |

※ Windows のメディアプレーヤーは ProRes を再生できません(VLC なら可能)。確認用には MP4 が便利です。

## インストール(Windows 10 / 11)

1. [Releases](../../releases) から `MiniDVR2ProRes_Vx.x.zip` をダウンロードして展開します。
2. `install.bat` をダブルクリックします。
3. 案内に従います(Python 3 と ffmpeg が無ければ、自動インストール/ダウンロードを提案します)。
4. スタートメニューの「MiniDVR2ProRes」から起動します。

詳しい手順は [`installer/README.txt`](installer/README.txt) を参照してください。

### ソースから動かす場合

Python 3.8 以上(Tk 付き)と、[ffmpeg](https://ffmpeg.org/)(`PATH` に通すか、`src/` に `ffmpeg.exe` を置く)が必要です。

```
python src/mdvr2prores.py                       # GUI
python src/mdvr2prores.py clip.AVI              # MP4 に変換(既定)
python src/mdvr2prores.py clip.AVI --preset archive --trim 4
python src/mdvr2prores.py clip.AVI --no-destripe          # 縞除去なし
python src/mdvr2prores.py clip.AVI --destripe-strength 0.7  # 縞除去を弱める
python src/mdvr2prores.py --help
```

## DaVinci Resolve での使い方

- プロジェクトのフレームレートを **59.94** にします(最初の素材を入れる前に)。
- MP4 と edit60sq は、正方画素の 960×720 (4:3) のプログレッシブ素材です。
- archive はインターレース素材です。フィールド順は .mov に正しく記録されています。

## 仕組み

要点だけ書きます。詳細は [`docs/TECHNICAL.md`](docs/TECHNICAL.md) にあります。

1. AVI の各フレーム(=1フィールド)を、10bit 4:2:2 に変換してから、2枚ずつ織り合わせる(フィールドごとに色を処理するので、フィールド間で色が滲まない)。
2. AVIの枠番号から、本来の 59.94 Hz の時刻を計算する。欠落した枠は、直前のフィールドで埋めて、上下の並びを保つ。
3. 隣り合うフィールド間の「半ライン分の縦ずれ」から、上下の並びを自動判定する。
4. 縞除去も ffmpeg の `fftfilt` で行う(追加の依存なし)。輝度のみに、織り合わせ前のフィールド段階で適用する。

5. すべて ffmpeg で処理する。

## 動作確認の範囲

- 作者の環境(Windows 11、Python 3.13)で、実機の Mini DVR で録画した NTSC の AVI を変換して確認しています。
- 他の機種・他のファームウェアの AVI では未確認です。「1フレーム=1フィールドのMJPEG」の構造を前提にしています。
- GR8DVR で変換済みの MP4 は、入力に使えません(元の AVI が必要です)。
- `tools/build_exe.bat`(単体 exe 化)は未検証です。

## テスト

ffmpeg があれば、次で実行できます(疑似AVIを自動生成して検証します)。

```
python -m unittest discover -s tests -v
```

## リリースZIPの作り方(開発者向け)

```
python tools/make_release.py        # dist/MiniDVR2ProRes_Vx.x.zip ができる
```

できた ZIP を、GitHub の Releases に添付します。

## ライセンス

[MIT License](LICENSE)

ffmpeg は別のプロジェクトで、それぞれのライセンスに従います。このリポジトリには ffmpeg は含まれません。
