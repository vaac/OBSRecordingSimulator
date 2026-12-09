# OBS Recording Simulator

Windows で、追記中の Matroska ファイルをプレイヤーから開いて検証するツールです。標準のバックエンドは、合成した映像・音声のパケットをインストール済みの OBS Studio 33.0.3 x64 の muxer に渡します。比較用に FFmpeg 単体のバックエンドもあります。

## 起動

Python 3.12 以降と、PATH 上の FFmpeg・ffprobe が必要です。OBS バックエンドを使う場合は OBS Studio 33.0.3 x64、GUI を使う場合は Python の Tkinter が必要です。

```powershell
Set-Location D:\codex\OBSRecordingSimulator
python simulate.py inspect
python simulate.py import
python simulate.py import "YouTube_216_x264"
python gui.py
```

ポータブル版などを指定するときは、サブコマンドの前に `--obs-bin "D:\PortableOBS\bin\64bit"` を置きます。プロファイルの場所は `--profile-root` で指定できます。読み込んだ録画設定は、`--profile` と `--fps 60000/1001 --bframes 2` などの明示設定を組み合わせて上書きできます。コードを VS Code で開くには `code D:\codex\OBSRecordingSimulator` を実行します。

## 追記中のファイルを作る

```powershell
# 30 秒分を高速生成し、同じ muxer セッションで 1 倍速の追記を 60 秒続ける
python simulate.py generate --initial 30 --live-seconds 60

# 約 2 時間の x264 CBR 15 Mbps を先に生成し、その後 120 秒追記する
python simulate.py generate --initial 7200 --live-seconds 120 --bitrate 15000 --bframes 2 --max-gib 13.95 --allow-large
```

`--initial` は秒数のほか `1h`、`6h`、`24h` を指定できます。追記は既定で 1 倍速です。1 GiB を超える容量の指定には `--allow-large` が必要です。15 Mbps の映像だけで 2 時間あたり約 13.5 GB を使います。時間・容量の上限と空き容量は `--live-seconds unlimited` でも有効です。

生成した録画、短いエンコード済みシード、設定とタイムスタンプの規則を記録した JSON、イベントログは実行ごとに新規フォルダーに入ります。画面内のタイムコードはシードごとに繰り返します。指定した停止時刻の付近では、B フレームの順序を維持するため、出力尺が数フレーム長くなる場合があります。

```powershell
# 別の端末で、created イベントに表示されたフォルダーを指定する
python simulate.py control <run-folder> pause
python simulate.py control <run-folder> resume
python simulate.py control <run-folder> stop
python simulate.py control <run-folder> abort
```

OBS バックエンドでは、合成の書き込み停止、バースト、フレーム欠落、途中終了も再現できます。例えば `--stall-after 10 --stall-seconds 2` はパケット供給を 2 秒停止します。 `--gop 1 --drop-video-every 4` は独立して復号できる映像フレームを意図的に間引きます。 `--fault-payload-mib 2` は指定量でテスト用 muxer を終了します。実際にディスクを満杯にする操作は行いません。FFmpeg バックエンドは `--backend ffmpeg` で切り替え、停止と強制終了を利用できます。

## 比較とテスト

```powershell
python simulate.py analyze <recording.mkv> --json analysis.json
python simulate.py poll <recording.mkv> growth.csv --seconds 15
python simulate.py compare <obs.mkv> <simulator.mkv> --json comparison.json
python -m unittest -v
```

実 OBS の検証では、生成フォルダーの軽量プリセットの `seed.mp4` を指定します。PowerShell 7 のスクリプトは実験用フォルダーに OBS をコピーし、専用プロファイルとシーンを使って合成素材を短時間録画します。

`compare` は MKV または `analyze` が保存した JSON を比較できます。追記中同士、停止後同士のように同じ段階で比較します。

```powershell
.\tools\record-reference.ps1 -SyntheticSeed <run-folder>\seed.mp4 -AllowReferenceRecording
```

比較対象は通常の MKV です。ハイブリッド MP4/MOV、カスタム FFmpeg 出力、OBS の分割録画、サラウンド音声の再現には対応していません。プロファイルで指定されたエンコーダーがハードウェア型でも、合成素材は対応するソフトウェアでエンコードします。録画中のファイル長はポーリングによる観測値です。

実 OBS との比較結果、Chronos 修正前後の計測、残っている検証項目は [検証結果](verification.md) に記載しています。
