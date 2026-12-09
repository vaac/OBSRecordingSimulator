# Verification

## OBS backend investigation

Windows reported OBS Studio 33.0.3, x64, under `C:\Program Files\obs-studio\bin\64bit`. The matching x64 `obs-ffmpeg-mux.exe` uses the local OBS FFmpeg libraries, including `avformat-62.dll`, `avcodec-62.dll` and `avutil-60.dll`. The tested protocol sends a 32-byte little-endian header followed by the payload. Its header contains PTS, DTS, data length, track index, packet kind and keyframe flag. The first packets carry codec extradata. Video timestamps use the OBS FPS rational and audio timestamps use sample ticks. The helper rescales them for the container. The simulator uses MP4 seed packet payloads and separately extracted codec configuration.

The tagged implementation uses a 64 KiB AVIO buffer and a local file writer backed by a queue. That queue starts at 1 MiB and can grow up to 256 MiB. File writes can lag behind packet submission. EOF on the helper pipe triggers trailer writing and final header updates. Forced termination leaves a growing-style file and can interrupt a Cluster. The application selects a separate output implementation for hybrid containers and custom FFmpeg output. This project invokes the installed helper as a separate process and ships no OBS binaries. The source files carry their respective GPL and permissive license notices. [OBS 33.0.3 sender](https://github.com/obsproject/obs-studio/blob/33.0.3/plugins/obs-ffmpeg/obs-ffmpeg-mux.c) · [Helper](https://github.com/obsproject/obs-studio/blob/33.0.3/plugins/obs-ffmpeg/ffmpeg-mux/ffmpeg-mux.c) · [Packet header](https://github.com/obsproject/obs-studio/blob/33.0.3/plugins/obs-ffmpeg/ffmpeg-mux/ffmpeg-mux.h)

## Measured OBS comparison

The 20-second reference used a portable copy of OBS controlled over authenticated obs-websocket. The active scene contained one simulator seed media source. The test muted and disabled the separate copy's global audio devices before recording. The settings were H.264/x264, 320 × 180, 30 fps, CBR 1,000 kbps, 2-second GOP, and one stereo AAC track at 48 kHz and 128 kbps. Both files were readable by ffprobe during writing.

| Observation | Actual OBS | Simulator |
| --- | --- | --- |
| Growing near 10 s | 1,437,696 bytes, 5 Clusters | 1,499,136 bytes, 5 Clusters |
| Growing EBML | Unknown Segment size, no SeekHead, Duration or Cues | Same |
| Observed Cluster intervals | 1,984–2,006 ms | 1,984–2,006 ms |
| Finalization | Known Segment size, SeekHead, Duration and Cues | Same |
| Final file | 2,920,356 bytes, 11 Clusters | 3,025,209 bytes, 10 Clusters |
| Maximum Cluster size | 293,425 bytes | 317,399 bytes |

The comparison used exact agreement for track formats, timestamp scale and EBML element presence. Size, cluster count and write cadence are sample observations. The renderer, input audio, x264 version/settings, encoder priming, stop timing and packet interleaving can change the file. The test recorded file lengths and header hashes visible to a concurrent reader. It did not trace Windows kernel write offsets or measure per-frame writer visibility.

The machine-readable comparisons are [growing](reports/obs-vs-simulator-growing.json) and [finalized](reports/obs-vs-simulator-finalized.json). The reference script was also run for 12 seconds from a fresh portable lab directory. Its local trace and analyzer snapshots are under `runs/reference/`.

## Chronos result

Both original Chronos folders were on `test/growing-mkv-v2` with uncommitted work. The repair was built from the local `fix/chapter-based-seek` v0.1.9 commit `36d35028b120cda8547c0dbdd81ac24e7ba13d65` in `D:\codex\Chronos-OBSRegression`. The branch and working copies were preserved. The patch was checked with `git apply --check` against this base.

The bundled libmpv was `0.41.0-514-g06f4ce75a`. Its native Matroska demuxer constructs an in-memory index by reading blocks up to a seek target if it lacks Cues. Reopening drops that index. An unfinished file also reported only 1.6 seconds of duration to libmpv in this run. Chronos's duration watcher could miss the initial readable range if the file grew before the watcher first sampled it, which could cause extra reloads and discard the index again. [mpv Matroska demuxer](https://github.com/mpv-player/mpv/blob/06f4ce75a/demux/demux_mkv.c) · [Matroska Cues](https://www.rfc-editor.org/rfc/rfc9559.html#name-cues-index)

| Test | Result |
| --- | --- |
| Original libmpv, growing H.264 15,000 kbps setting, 13.17 GB at open | First seek to 7,200 s took 3.723 s and read 12,390.69 MiB. Repeating the seek in the same open file took 2 ms. |
| Same high-rate file after finalization, 13,422,901,332 bytes | First seek to 7,200 s took 2 ms and read 2.69 MiB. |
| Original libmpv, growing 2-hour duration control, 0.976 GB at open | First seek to 7,200 s took 326 ms and read 919 MiB. |
| Patched Chronos worker, same growing duration control | 7,200 s in 152 ms, chapter boundary at 3 s in 51 ms, repeated 7,200 s in 51 ms. Seeks took place while paused and matched the requested position within 40 ms. Worker timings include 25 ms polling. |

The patch gives libmpv a read-only virtual MKV view with Cues for complete Clusters that start with a video keyframe. It adds the Cues in memory and maps the rest of the reads to the original file. It extends the temporary index when new data is needed. The existing duration watcher also scans the byte range observed at open before processing later growth. The optimized path applies to compatible growing MKVs over 128 MiB. Finished MKVs and unsupported layouts use the existing path.

Core regression checks passed for chapter state, sidecars, paused seeks in finished and growing MP4/MKV/TS, and seeks into appended data in three-hour MKV/TS fixtures. In a short growing x264 15 Mbps run, the patched worker sought to 93 seconds in 51 ms, then sought to newly written material at 97 seconds in 50 ms and resumed playback. The high-rate 13.42 GB run isolated the original behavior, and the 0.998 GB run exercised the patched worker over the same media duration. A patched run against a comparably sized growing file and long-session GUI, CPU and RAM measurements remain outstanding. The exact user recording was unavailable for comparison.

```powershell
Set-Location D:\codex\Chronos-OBSRegression
$env:Path = "$PWD\target\release;$env:Path"
cargo build --locked --release
cargo test --locked --release
cargo test --locked --release worker_seeks_while_paused_in_finished_and_growing_media -- --ignored
cargo test --locked --release seek_across_appends_in_three_hour_recordings -- --ignored
$env:CHRONOS_GROWING_MKV = "<growing-fixture.mkv>"
$env:CHRONOS_GROWING_TARGET = "7200"
cargo test --locked --release worker_seeks_in_large_unfinalized_obs_recording -- --ignored --nocapture
```

## Simulator checks and scope

- `python -m unittest -v` passed. It checks concurrent reading, absence of Cues during writing, a pause and restart without timeline gaps, ordered DTS, B-frame PTS reordering, two AAC tracks, graceful finalization and complete decoding.
- Standalone FFmpeg, HEVC, AV1, rational 30000/1001 FPS, deliberate packet stall, burst scheduling, all-intra frame drops and abrupt termination were exercised. A separate twelve-second x264 bitrate check produced about 15.09 Mbps of video payload per requested second and decoded without errors.
- The high-rate run queued 7,280 media seconds in 193.344 wall seconds, about 37.7×, then switched to 1× in the same helper session. The two retained 2-hour recordings occupy about 14.42 GB together. The long high-rate run used the earlier seed before full VBV initialization and full GOP alignment were enabled.
- Duration-only 6-hour and 24-hour, 1 fps files finalized with exact container durations at 8,960,466 and 35,896,524 bytes respectively. Bundled libmpv sought to exactly 21,598 and 86,398 seconds and back to 4 seconds. These exercise timeline length independently of large offsets.
- The Tkinter GUI passed a smoke test for starting a recording, continuing into live growth, stopping and exporting analyzer JSON.
- The project provides ordinary MKV only. OBS-equivalent pause timing against a real paused reference, host-level write fault injection, and hybrid or split recordings remain unverified or unsupported.
