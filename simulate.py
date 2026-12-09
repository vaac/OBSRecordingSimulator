"""Windows CLI for growing Matroska recording tests."""

import argparse
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

import analyzer
from backend import discover, ObsMuxer, muxer_options
from packets import CODECS, encode_cycle
import profile as profiles
from scheduler import Scheduler


GIB = 1024**3
PRESETS = {
    "lightweight": dict(width=320, height=180, fps="30", codec="h264", gop=60, bframes=0,
                        bitrate=1000, audio_tracks=1, audio_bitrate=128),
    "realistic": dict(width=1920, height=1080, fps="60", codec="h264", gop=120, bframes=2,
                      bitrate=15000, audio_tracks=2, audio_bitrate=160),
}


def seconds(value):
    if value.endswith("h"):
        value = float(value[:-1]) * 3600
    else:
        value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 7 * 86400:
        raise ValueError("Duration must be between zero and seven days")
    return value


def emit(data):
    print(json.dumps(data, ensure_ascii=True, default=str), flush=True)


def effective(args):
    settings = dict(PRESETS[args.preset], sample_rate=48000, channels=2, rate_control="CBR",
                    quality=23, pattern="testsrc2", seed=0, muxer="")
    profile = None
    if args.profile:
        profile = profiles.load(profiles.profile_root(args.profile_root, args.obs_bin), args.profile)
        if profile["output_type"] != "Standard" or profile["container"] != "mkv":
            raise ValueError("The selected OBS profile does not use standard MKV recording")
        settings.update(profile["settings"])
    overridden = [name for name in settings if getattr(args, name) is not None]
    settings.update({name: getattr(args, name) for name in overridden})
    settings["fps"] = Fraction(settings["fps"])
    s = SimpleNamespace(**settings)
    if not (16 <= s.width <= 3840 and 16 <= s.height <= 2160 and s.width % 2 == s.height % 2 == 0):
        raise ValueError("Set even width and height from 16x16 through 3840x2160")
    if not (1 <= s.fps <= 240 and s.fps.numerator < 1_000_000 and 1 <= s.gop <= 1200
            and 0 <= s.bframes <= 8 and 0 <= s.audio_tracks <= 6 and 1 <= s.channels <= 2
            and s.sample_rate in (44100, 48000) and 64 <= s.bitrate <= 100000
            and 32 <= s.audio_bitrate <= 512 and 0 <= s.quality <= 51):
        raise ValueError("FPS, GOP, B frames, audio settings or bitrate are out of range")
    if s.codec == "av1" and s.bframes:
        raise ValueError("AV1 requires --bframes 0")
    muxer_options(s.muxer)
    return s, profile, overridden


def generate(args):
    settings, profile, overridden = effective(args)
    if not math.isfinite(args.max_gib) or not 1 / 32 <= args.max_gib <= 2048:
        raise ValueError("The byte cap must be between 32 MiB and 2 TiB")
    cap = int(args.max_gib * GIB)
    wall_cap = args.max_wall_seconds
    initial_speed = 0 if args.initial_speed == "max" else float(args.initial_speed)
    if (args.initial_speed != "max" and (not math.isfinite(initial_speed) or initial_speed <= 0)
            or not math.isfinite(args.live_speed) or args.live_speed <= 0
            or not math.isfinite(wall_cap) or wall_cap <= 0):
        raise ValueError("Speeds and time limits must be positive and finite")
    if cap > GIB and not args.allow_large:
        raise ValueError("Above 1 GiB requires explicit authorization with --allow-large")
    live_seconds = None if args.live_seconds == "unlimited" else seconds(args.live_seconds)
    initial_seconds = seconds(args.initial)
    if live_seconds is not None and initial_seconds + live_seconds <= 0:
        raise ValueError("Set a positive initial or live duration")
    root = args.output_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(root).free < cap + GIB:
        raise ValueError("Insufficient free space for the requested limit plus a 1 GiB margin")
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', args.filename) or not args.filename.lower().endswith(".mkv"):
        raise ValueError("Choose a plain .mkv filename")
    if args.stall_seconds and (args.stall_after is None or args.backend != "obs"):
        raise ValueError("A scheduled synthetic stall requires the OBS backend and --stall-after")
    if args.fault_payload_mib is not None and (not 0 < args.fault_payload_mib < args.max_gib * 1024
                                              or args.backend != "obs"):
        raise ValueError("Set a positive synthetic payload fault below the byte limit with the OBS backend")
    if (args.stall_after is not None and (not math.isfinite(args.stall_after) or args.stall_after < 0)
            or not 0 <= args.stall_seconds <= 3600):
        raise ValueError("Invalid stall timestamp or duration")
    if not 0 <= args.burst_interval <= 10 or (args.burst_interval and args.backend != "obs"):
        raise ValueError("Burst interval must be between zero and ten seconds with the OBS backend")
    if args.drop_video_every and (args.drop_video_every < 2 or settings.bframes or settings.gop != 1
                                  or args.backend != "obs"):
        raise ValueError("Synthetic dropped frames require the OBS backend, all-intra video and interval >= 2")
    if args.backend == "ffmpeg" and initial_speed:
        raise ValueError("FFmpeg fallback supports only --initial-speed max")
    installation = discover(args.obs_bin) if args.backend == "obs" else None
    run = root / f"recording-{uuid.uuid4().hex[:12]}"
    run.mkdir()
    output = run / args.filename
    manifest = dict(backend=args.backend, installation=installation, effective=vars(settings),
                    profile=profile, overridden=overridden, output=str(output),
                    initial_seconds=initial_seconds, initial_speed=args.initial_speed,
                    live_seconds=live_seconds, live_speed=args.live_speed, max_bytes=cap,
                    max_wall_seconds=wall_cap, visual_timecode="repeats with the encoded seed",
                    synthetic_faults=dict(stall_after=args.stall_after, stall_seconds=args.stall_seconds,
                                          burst_interval=args.burst_interval, drop_video_every=args.drop_video_every,
                                          fault_payload_mib=args.fault_payload_mib))
    emit(dict(event="created", run=str(run), output=str(output)))
    with (run / "events.jsonl").open("x", encoding="utf-8", buffering=1) as log:
        def event(name, **fields):
            data = dict(event=name, **fields)
            log.write(json.dumps(data, default=str) + "\n")
            emit(data)

        seed = run / "seed.mp4"
        cycle, metadata = encode_cycle(seed, settings)
        bitrate = sum(len(packet.data) for stream in cycle.streams for packet in stream) / float(cycle.duration)
        estimate = (initial_seconds + live_seconds) * (bitrate * 1.02 + 1024) if live_seconds is not None else None
        manifest.update(cycle_seconds=str(cycle.duration), video_frames_per_cycle=cycle.frames,
                        cycle_preserves_gop_cadence=cycle.frames % settings.gop == 0,
                        audio_samples_per_cycle=cycle.audio_samples, measured_seed_bytes_per_second=bitrate,
                        estimated_output_bytes=round(estimate) if estimate is not None else None,
                        timeline=dict(video_frame_step=str(1 / settings.fps),
                                      first_video_pts=0, audio_packet_step=str(Fraction(1024, settings.sample_rate))))
        (run / "manifest.json").write_text(json.dumps(manifest, default=str, indent=2) + "\n", encoding="utf-8")
        if estimate is not None and estimate + 4 * 1024**2 > cap:
            raise ValueError("Measured seed predicts an output above the byte cap")
        event("seed_ready", cycle_seconds=float(cycle.duration), estimated_output_bytes=estimate)
        if (run / "stop").exists():
            event("finished", reason="stop", output=None)
            return 0
        (run / "backend.log").touch(exist_ok=False)
        with (run / "backend.log").open("ab", buffering=0) as stderr:
            if args.backend == "obs":
                reason = run_obs(args, settings, cycle, metadata, installation, run, output, stderr,
                                 initial_seconds, initial_speed, live_seconds, cap, event)
            else:
                reason = run_ffmpeg(args, settings, seed, run, output, stderr, initial_seconds,
                                    live_seconds, cap, event)
        report = analyzer.scan(output) if output.is_file() else {}
        event("finished", reason=reason, output=str(output), ebml=report)
        if reason not in ("abort", "synthetic_write_failure") and (not report.get("clusters") or "cues" not in report["elements"]):
            raise RuntimeError("The output was not finalized with Clusters and Cues; see backend.log")
        if reason == "synthetic_write_failure":
            return 4
        return 3 if reason in ("byte_limit", "low_space", "wall_limit") else 0


def run_obs(args, settings, cycle, metadata, installation, run, output, stderr,
            initial_seconds, initial_speed, live_seconds, cap, event):
    muxer = ObsMuxer(installation, output, settings, metadata, stderr)
    scheduler = Scheduler(initial_seconds, initial_speed, args.live_speed, args.burst_interval)
    start = time.monotonic()
    next_sample = start
    paused = None
    reason = "duration_limit"
    media = 0.0
    interrupted = False
    stall_start = None
    stall_done = False
    video_packets = dropped = 0

    def interrupt(*unused):
        nonlocal interrupted
        interrupted = True

    previous_handler = signal.signal(signal.SIGINT, interrupt)
    total = initial_seconds + live_seconds if live_seconds is not None else None
    try:
        for timestamp, index, offset, packet in cycle.packets(settings.fps, settings.sample_rate):
            media = float(timestamp)
            if total is not None and media >= total:
                break
            now = time.monotonic()
            deadline, entered_live = scheduler.deadline(media)
            if entered_live:
                event("live", seconds=now - start, media_seconds=media)
            while True:
                now = time.monotonic()
                if args.stall_seconds and not stall_done and media >= args.stall_after:
                    stall_start = now
                    stall_done = True
                    event("synthetic_stall", media_seconds=media, seconds=args.stall_seconds)
                if (run / "abort").exists():
                    reason = "abort"
                    break
                if interrupted or (run / "stop").exists():
                    reason = "stop"
                    break
                if now - start >= args.max_wall_seconds:
                    reason = "wall_limit"
                    break
                is_paused = (run / "pause").exists() or (
                    stall_start is not None and now < stall_start + args.stall_seconds)
                if is_paused and paused is None:
                    paused = now
                    event("paused", media_seconds=media)
                elif not is_paused and paused is not None:
                    scheduler.anchor += now - paused
                    deadline += now - paused
                    paused = None
                    event("resumed", media_seconds=media)
                if now >= next_sample:
                    written = output.stat().st_size if output.is_file() else 0
                    event("sample", seconds=now - start, media_seconds=media, observed_bytes=written,
                          payload_bytes=muxer.payload_bytes)
                    next_sample = now + 0.5
                    if shutil.disk_usage(run).free < GIB:
                        reason = "low_space"
                        break
                if not is_paused and now >= deadline:
                    break
                time.sleep(0.05 if is_paused else min(0.05, max(0, deadline - now)))
            if reason != "duration_limit":
                break
            # Include margin for headers, Clusters, Cues and muxer options.
            if (muxer.payload_bytes + len(packet.data)) * 1.02 + 4 * 1024**2 >= cap:
                reason = "byte_limit"
                break
            if args.fault_payload_mib is not None and muxer.payload_bytes >= args.fault_payload_mib * 1024**2:
                reason = "synthetic_write_failure"
                break
            if index == 0 and args.drop_video_every:
                video_packets += 1
                if video_packets % args.drop_video_every == 0:
                    dropped += 1
                    continue
            muxer.write(index, packet.pts + offset, packet.dts + offset, packet.key, packet.data)
    except BaseException:
        muxer.finish(abrupt=True)
        raise
    else:
        status = muxer.finish(abrupt=reason in ("abort", "synthetic_write_failure"))
    finally:
        signal.signal(signal.SIGINT, previous_handler)
    event("muxer_exit", code=status, media_seconds=media, seconds=time.monotonic() - start,
          payload_bytes=muxer.payload_bytes, dropped_video_packets=dropped)
    if status and reason not in ("abort", "synthetic_write_failure"):
        raise RuntimeError("OBS helper failed; see backend.log")
    return reason


def run_ffmpeg(args, settings, seed, run, output, stderr, initial_seconds, live_seconds, cap, event):
    command = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-n", "-stream_loop", "-1",
               "-readrate", str(args.live_speed), "-readrate_initial_burst", str(initial_seconds),
               "-i", str(seed), "-map", "0", "-c", "copy"]
    if live_seconds is not None:
        command += ["-t", str(initial_seconds + live_seconds)]
    for key, value in muxer_options(settings.muxer).items():
        command += [f"-{key}", value]
    command += ["-fs", str(cap - 4 * 1024**2), str(output)]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stderr, stderr=stderr,
                               creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    start = time.monotonic()
    reason = "duration_or_byte_limit"
    try:
        while process.poll() is None:
            size = output.stat().st_size if output.is_file() else 0
            elapsed = time.monotonic() - start
            event("sample", seconds=elapsed, observed_bytes=size)
            if (run / "abort").exists():
                reason = "abort"
                process.kill()
                break
            if (run / "stop").exists() or elapsed >= args.max_wall_seconds or shutil.disk_usage(run).free < GIB:
                reason = "stop" if (run / "stop").exists() else ("wall_limit" if elapsed >= args.max_wall_seconds else "low_space")
                break
            time.sleep(0.25)
    except KeyboardInterrupt:
        reason = "stop"
    finally:
        if process.poll() is None and reason != "abort":
            try:
                process.stdin.write(b"q\n")
                process.stdin.flush()
            except BrokenPipeError:
                pass
        process.stdin.close()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise RuntimeError("FFmpeg did not stop within 15 seconds")
    if process.returncode and reason != "abort":
        raise RuntimeError("FFmpeg failed; see backend.log")
    if reason == "duration_or_byte_limit" and output.stat().st_size >= cap - 5 * 1024**2:
        return "byte_limit"
    return reason


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--obs-bin", type=Path)
    cli.add_argument("--profile-root", type=Path)
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("inspect")
    imp = commands.add_parser("import")
    imp.add_argument("name", nargs="?")
    gen = commands.add_parser("generate")
    gen.add_argument("--backend", choices=("obs", "ffmpeg"), default="obs")
    gen.add_argument("--preset", choices=PRESETS, default="lightweight")
    gen.add_argument("--profile")
    gen.add_argument("--initial", default="0")
    gen.add_argument("--initial-speed", default="max")
    gen.add_argument("--live-seconds", default="15")
    gen.add_argument("--live-speed", type=float, default=1)
    gen.add_argument("--output-root", type=Path, default=Path("runs"))
    gen.add_argument("--filename", default="recording.mkv")
    gen.add_argument("--max-gib", type=float, default=1)
    gen.add_argument("--max-wall-seconds", type=float, default=600)
    gen.add_argument("--allow-large", action="store_true")
    gen.add_argument("--stall-after", type=float)
    gen.add_argument("--stall-seconds", type=float, default=0)
    gen.add_argument("--fault-payload-mib", type=float)
    gen.add_argument("--burst-interval", type=float, default=0)
    gen.add_argument("--drop-video-every", type=int, default=0)
    gen.add_argument("--codec", choices=CODECS)
    gen.add_argument("--fps")
    gen.add_argument("--muxer")
    gen.add_argument("--pattern", choices=("testsrc2", "smptebars"))
    gen.add_argument("--rate-control", choices=("CBR", "VBR", "CQP", "CRF"))
    for name in ("width", "height", "gop", "bframes", "bitrate", "audio-tracks", "audio-bitrate",
                 "sample-rate", "channels", "quality", "seed"):
        gen.add_argument(f"--{name}", type=int)
    control = commands.add_parser("control")
    control.add_argument("run", type=Path)
    control.add_argument("action", choices=("pause", "resume", "stop", "abort"))
    scan = commands.add_parser("analyze")
    scan.add_argument("file", type=Path)
    scan.add_argument("--json", type=Path)
    watch = commands.add_parser("poll")
    watch.add_argument("file", type=Path)
    watch.add_argument("csv", type=Path)
    watch.add_argument("--seconds", type=float, default=10)
    watch.add_argument("--interval", type=float, default=0.25)
    compare = commands.add_parser("compare")
    compare.add_argument("reference", type=Path)
    compare.add_argument("simulation", type=Path)
    compare.add_argument("--json", type=Path)
    return cli


def main(args):
    if args.command == "inspect":
        emit(discover(args.obs_bin))
    elif args.command == "import":
        root = profiles.profile_root(args.profile_root, args.obs_bin)
        if args.name is None:
            emit([child.name for child in sorted(root.iterdir()) if (child / "basic.ini").is_file()])
        else:
            emit(profiles.load(root, args.name))
    elif args.command == "generate":
        return generate(args)
    elif args.command == "control":
        manifest = json.loads((args.run / "manifest.json").read_text(encoding="utf-8"))
        if args.action in ("pause", "resume") and manifest["backend"] != "obs":
            raise ValueError("Pause/resume requires the OBS helper backend")
        if args.action == "resume":
            (args.run / "pause").unlink(missing_ok=True)
        else:
            (args.run / args.action).touch()
    elif args.command == "poll":
        if not math.isfinite(args.interval) or not math.isfinite(args.seconds) or args.interval < 0.05 or not 0 < args.seconds <= 86400:
            raise ValueError("Set a polling interval of at least 0.05 seconds and duration up to 24 hours")
        analyzer.poll(args.file, args.seconds, args.interval, args.csv)
    else:
        if args.command == "analyze":
            report = analyzer.analyze(args.file)
        else:
            inputs = [json.loads(path.read_text(encoding="utf-8-sig")) if path.suffix.lower() == ".json"
                      else analyzer.analyze(path) for path in (args.reference, args.simulation)]
            if any(not isinstance(item, dict) or "elements" not in item or "duration_ticks" not in item
                   for item in inputs):
                raise ValueError("Compare two MKV files or JSON snapshots from analyze")
            report = analyzer.compare(*inputs)
        if args.json:
            with args.json.open("x", encoding="utf-8") as file:
                json.dump(report, file, indent=2, allow_nan=False)
                file.write("\n")
        emit(report)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(parser().parse_args()))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        emit(dict(event="error", message=str(error)))
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
