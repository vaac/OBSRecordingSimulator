# OBS Recording Simulator

Generate a Matroska file that a Windows player can open and seek while it is still being written. The default backend feeds synthetic encoded packets to the installed OBS Studio 33.0.3 x64 muxer helper. The FFmpeg backend is available for comparison.

## Run on Windows

Use Python 3.12 or later, FFmpeg and ffprobe on PATH, and OBS Studio 33.0.3 x64 for the default backend. The GUI also uses Python's Tkinter module. There are no Python packages to install.

```powershell
Set-Location D:\codex\OBSRecordingSimulator
python simulate.py inspect
python simulate.py import
python simulate.py import "Your profile folder"
python gui.py
```

Use `--obs-bin "D:\PortableOBS\bin\64bit"` and `--profile-root <directory>` before the subcommand for custom installations. `import` displays recording settings only. The generator accepts `--profile` and explicit overrides such as `--fps 60000/1001 --bframes 2`. The GUI can preview a profile and override the most common settings. Open the code with `code D:\codex\OBSRecordingSimulator`.

## Generate and control recordings

```powershell
# Write 30 seconds quickly, then continue at 1× for a minute in the same muxer session.
python simulate.py generate --initial 30 --live-seconds 60

# Generate a 2-hour seek fixture quickly, then continue appending for two minutes.
python simulate.py generate --initial 7200 --live-seconds 120 --bitrate 15000 --bframes 2 --max-gib 13.95 --allow-large

# Compare with standalone FFmpeg.
python simulate.py generate --backend ffmpeg --initial 30 --live-seconds 60

# Run in a second shell using the path reported by the created event.
python simulate.py control <run-folder> pause
python simulate.py control <run-folder> resume
python simulate.py control <run-folder> stop
python simulate.py control <run-folder> abort
```

The initial duration accepts seconds, `1h`, `6h` and `24h`. The OBS backend accepts `--initial-speed max` or a real-time multiplier. `--live-speed` defaults to 1. `--live-seconds unlimited` still honors wall-time, byte and free-space limits. Each run gets a new directory with its recording, seed, effective manifest, backend log and JSONL events. The estimated size uses the measured seed and includes audio and muxing overhead. Increasing the limit past 1 GiB requires `--allow-large`. At 15 Mbps, video alone uses about 13.5 GB in two hours.

The default format is H.264 with AAC. HEVC and AV1 are available with the compatible FFmpeg encoders. AV1 uses `--bframes 0`. The loop restarts at a closed GOP and rebases PTS/DTS and AAC sample positions. The visible timecode restarts with the seed. The manifest gives the absolute media frame and sample steps. The helper writes reordered frames that were already scheduled near a graceful stop, so the finished duration can exceed the requested end by a few frame intervals.

The OBS backend supports `--stall-after 10 --stall-seconds 2`, `--burst-interval 0.5`, `--gop 1 --drop-video-every 4`, and `--fault-payload-mib 2`. These are synthetic packet timing or termination scenarios. The fault stops the owned helper abruptly and can leave a partial trailing element. It does not create an operating-system disk-full condition. Pause/resume keeps media timestamps continuous. FFmpeg supports graceful stop and abort, with initial speed `max`.

## Analyze and compare

```powershell
python simulate.py analyze <recording.mkv> --json analysis.json
python simulate.py poll <recording.mkv> growth.csv --seconds 15
python simulate.py compare <obs.mkv> <simulator.mkv> --json comparison.json
python -m unittest -v
```

Analyze both recordings at the same phase. `compare` accepts two MKV files or saved analyzer JSON snapshots. The analyzer captures a size boundary, walks EBML headers without loading media payloads and uses ffprobe to sample the first three seconds. CSV file length samples show what a reader observed between polls.

For an actual OBS reference, give the PowerShell 7 script a simulator-generated lightweight `seed.mp4` and explicit permission to record. The script copies OBS to a unique laboratory directory, creates a separate profile and scene, records the seed via authenticated obs-websocket and closes the test instance. The local portable copy consumes additional disk space.

```powershell
.\tools\record-reference.ps1 -SyntheticSeed <run-folder>\seed.mp4 -AllowReferenceRecording
```

The helper protocol is private and version-specific. OBS handles ordinary MKV through the helper. Hybrid MP4/MOV, custom FFmpeg output, OBS split recording, surround audio and encoder-specific tuning are outside this implementation. Hardware profiles are imported as settings for synthetic software encoders. AAC is reproduced with aligned timestamps; the audio waveform and AAC encoder priming vary from real OBS. The default backend reuses the installed helper, while standalone FFmpeg has its own buffering and read-rate behavior. Neither OBS nor FFmpeg binaries are distributed with the project.

See [verification.md](verification.md) for the OBS comparison, Chronos baseline and patched results, and outstanding checks.
