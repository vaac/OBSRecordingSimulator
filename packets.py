"""Build a bounded, independently decodable packet cycle from synthetic media."""

from dataclasses import dataclass
from fractions import Fraction
from heapq import merge
import json
from math import lcm
import os
from pathlib import Path
import subprocess


CODECS = {"h264": "libx264", "hevc": "libx265", "av1": "libaom-av1"}


@dataclass(frozen=True)
class Packet:
    pts: int
    dts: int
    key: bool
    data: bytes


@dataclass(frozen=True)
class Cycle:
    streams: list
    duration: Fraction
    frames: int
    audio_samples: int

    def packets(self, fps, sample_rate):
        def repeat(index, packets):
            audio = index > 0
            step = self.audio_samples if audio else self.frames * fps.denominator
            rate = sample_rate if audio else fps.numerator
            offset = 0
            while True:
                for packet in packets:
                    yield Fraction(packet.dts + offset, rate), index, offset, packet
                offset += step

        return merge(*(repeat(index, packets) for index, packets in enumerate(self.streams)),
                     key=lambda entry: (entry[0], entry[1]))


def probe(path, *options):
    result = subprocess.run(
        ["ffprobe", "-v", "error", *options, "-of", "json", str(path)],
        capture_output=True, check=True, timeout=120,
    )
    return json.loads(result.stdout)


def extradata(stream):
    return bytes.fromhex(" ".join(line.split(":", 1)[1].strip().split("  ", 1)[0]
                                  for line in stream["extradata"].splitlines() if ":" in line))


def encode_cycle(path: Path, settings):
    fps = settings.fps
    samples_per_frame = settings.sample_rate / fps
    frames = settings.gop
    if settings.audio_tracks:
        audio_alignment = (samples_per_frame / 1024).denominator
        # Prefer full GOPs so the loop seam doesn't introduce an extra keyframe.
        joint = lcm(settings.gop, audio_alignment)
        joint_duration = joint / fps
        if joint_duration <= 120 and float(joint_duration) * (settings.bitrate + 6 * settings.audio_bitrate) * 125 <= 90 * 1024**2:
            frames = joint
        else:
            frames = ((settings.gop + audio_alignment - 1) // audio_alignment) * audio_alignment
    duration = frames / fps
    if duration > 120 or float(duration) * (settings.bitrate + 6 * settings.audio_bitrate) * 125 > 90 * 1024**2:
        raise ValueError("The encoded cycle would exceed the seed time or size limit; use a shorter GOP or lower rate")

    source = f"{settings.pattern}=size={settings.width}x{settings.height}:rate={fps}"
    filters = []
    if settings.pattern == "testsrc2":
        font = (Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "consola.ttf").as_posix()
        font = font.replace(":", r"\:")
        filters.append(f"drawtext=fontfile='{font}':text='%{{pts\\:hms}}':"
                       "x=8:y=8:fontsize=20:fontcolor=white:box=1:boxcolor=black")
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
               "-f", "lavfi", "-i", source]
    for track in range(settings.audio_tracks):
        base_tone = 220 + ((settings.seed + track * 43) % 660)
        tone = round(base_tone * duration) / float(duration)
        command += ["-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate={settings.sample_rate}"]
    command += ["-map", "0:v"]
    for track in range(settings.audio_tracks):
        command += ["-map", f"{track + 1}:a", f"-metadata:s:a:{track}", f"title=Track {track + 1}"]
    command += ["-t", f"{float(duration):.9f}", "-frames:v", str(frames),
                "-c:v", CODECS[settings.codec], "-threads:v", "2", "-pix_fmt", "yuv420p",
                "-g", str(settings.gop), "-bf", str(settings.bframes), "-sc_threshold", "0",
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
                "-color_range", "tv", "-video_track_timescale", str(fps.numerator)]
    if filters:
        command += ["-vf", ",".join(filters)]
    if settings.rate_control == "CBR":
        bitrate = f"{settings.bitrate}k"
        command += ["-b:v", bitrate, "-minrate", bitrate, "-maxrate", bitrate, "-bufsize", bitrate]
    elif settings.rate_control == "VBR":
        command += ["-b:v", f"{settings.bitrate}k"]
    else:
        command += ["-qp" if settings.rate_control == "CQP" and settings.codec != "av1" else "-crf",
                    str(settings.quality)]
        if settings.codec == "av1":
            command += ["-b:v", "0"]
    if settings.codec == "h264":
        options = "open-gop=0:scenecut=0:force-cfr=1"
        if settings.rate_control == "CBR":
            options += ":nal-hrd=cbr:vbv-init=1"
        command += ["-preset", "ultrafast", "-x264-params", options]
    if settings.codec == "hevc":
        options = "open-gop=0:scenecut=0:pools=2:log-level=error"
        if settings.rate_control == "CBR":
            options += ":strict-cbr=1:hrd=1"
        command += ["-preset", "ultrafast", "-x265-params", options]
    if settings.codec == "av1":
        command += ["-cpu-used", "8", "-lag-in-frames", "0"]
    if settings.audio_tracks:
        # Fade the two sides of the PCM seam before AAC encoding.
        fade = "afade=t=in:d=0.005," + f"afade=t=out:st={float(duration) - 0.005:.9f}:d=0.005"
        command += ["-af", fade, "-c:a", "aac", "-b:a", f"{settings.audio_bitrate}k",
                    "-ac", str(settings.channels)]
    subprocess.run([*command, "-fs", str(96 * 1024**2), str(path)], check=True, timeout=180)

    metadata = probe(path, "-show_streams", "-show_data")["streams"]
    records = probe(path, "-show_packets",
                    "-show_entries", "packet=pts,dts,pos,size,flags,stream_index")["packets"]
    streams = [[] for _ in metadata]
    with path.open("rb") as source_file:
        for item in records:
            index = item["stream_index"]
            audio = index > 0
            pts, dts = int(item["pts"]), int(item["dts"])
            if audio and not 0 <= pts < int(duration * settings.sample_rate):
                continue
            tick = Fraction(metadata[index]["time_base"])
            clock = settings.sample_rate if audio else fps.numerator
            pts, dts = pts * tick * clock, dts * tick * clock
            if pts.denominator != 1 or dts.denominator != 1:
                raise ValueError("Seed timestamp does not align with the OBS encoder time base")
            source_file.seek(int(item["pos"]))
            data = source_file.read(int(item["size"]))
            if len(data) != int(item["size"]):
                raise ValueError("Incomplete seed packet")
            streams[index].append(Packet(int(pts), int(dts), "K" in item["flags"], data))
    if len(streams) != 1 + settings.audio_tracks or len(streams[0]) != frames or not streams[0][0].key:
        raise ValueError("The seed did not contain the expected video frames and tracks")
    if sorted(packet.pts for packet in streams[0]) != list(range(0, frames * fps.denominator, fps.denominator)):
        raise ValueError("The video seed contains a presentation timestamp gap")
    if any([packet.pts for packet in stream] != list(range(0, int(duration * settings.sample_rate), 1024))
           for stream in streams[1:]):
        raise ValueError("The audio seed contains a presentation timestamp gap")
    for index, stream in enumerate(streams):
        step = fps.denominator if index == 0 else 1024
        if any(second.dts - first.dts != step for first, second in zip(stream, stream[1:])):
            raise ValueError("The seed contains a decode timestamp gap")
    return Cycle(streams, duration, frames, int(duration * settings.sample_rate)), metadata
