"""Read a captured file length, skipping payloads and tolerating a live tail."""

import csv
import hashlib
import json
import math
import os
import struct
import subprocess
import time

from packets import probe


SEGMENT = 0x18538067
CLUSTER = 0x1F43B675
SEGMENT_CHILDREN = {
    0x114D9B74: "seek_head", 0x1549A966: "info", 0x1654AE6B: "tracks",
    CLUSTER: "cluster", 0x1C53BB6B: "cues", 0x1043A770: "chapters",
    0x1254C367: "tags", 0x1941A469: "attachments",
}


def vint(file, stop, element_id=False):
    if file.tell() >= stop:
        raise EOFError
    first = file.read(1)
    if not first or not first[0]:
        raise EOFError
    width = 9 - first[0].bit_length()
    if file.tell() + width - 1 > stop or (element_id and width > 4):
        raise EOFError
    rest = file.read(width - 1)
    if len(rest) != width - 1:
        raise EOFError
    value = int.from_bytes(first + rest, "big")
    if element_id:
        return value
    value -= 1 << (7 * width)
    return None if value == (1 << (7 * width)) - 1 else value


def scan(path, element_limit=500_000):
    with path.open("rb") as file:
        size = os.fstat(file.fileno()).st_size
        digest = hashlib.sha256(file.read(min(size, 1024))).hexdigest()
        file.seek(0)
        result = dict(bytes=size, header_prefix_sha256=digest, elements={}, clusters=0, scale_ns=1_000_000,
                      duration_ticks=None, first_cluster_tick=None, last_cluster_tick=None,
                      min_cluster_interval_ticks=None, max_cluster_interval_ticks=None,
                      min_cluster_bytes=None, max_cluster_bytes=None, scan_status="complete")
        # Bound offsets by the observed file length even if the file grows mid-scan.
        stack = [(0, size, True)]
        for _ in range(element_limit):
            parent, stop, sized = stack[-1]
            offset = file.tell()
            if offset >= stop:
                if len(stack) == 1:
                    break
                stack.pop()
                continue
            try:
                element = vint(file, stop, True)
                length = vint(file, stop)
            except EOFError:
                result["scan_status"] = "partial_tail"
                break
            start = file.tell()
            end = start + length if length is not None else stop
            if parent == CLUSTER and element in SEGMENT_CHILDREN:
                stack.pop()
                file.seek(offset)
                continue
            if parent == SEGMENT and element in SEGMENT_CHILDREN:
                name = SEGMENT_CHILDREN[element]
                result["elements"].setdefault(name, offset)
            if element == SEGMENT and parent == 0:
                result["unknown_segment_size"] = length is None
                stack.append((element, min(end, stop), length is not None))
                continue
            if parent == SEGMENT and element in (0x1549A966, CLUSTER):
                if element == CLUSTER:
                    result["clusters"] += 1
                    if length is not None:
                        track_range(result, "cluster_bytes", end - offset)
                stack.append((element, min(end, stop), length is not None and end <= stop))
                continue
            if length is None:
                result["scan_status"] = "unknown_element_size"
                break
            if end > stop:
                result["scan_status"] = "partial_tail"
                break
            if parent == 0x1549A966 and element == 0x2AD7B1 and 1 <= length <= 8:
                result["scale_ns"] = int.from_bytes(file.read(length), "big")
            if parent == 0x1549A966 and element == 0x4489 and length in (4, 8):
                ticks = struct.unpack(">f" if length == 4 else ">d", file.read(length))[0]
                if math.isfinite(ticks):
                    result["duration_ticks"] = ticks
            if parent == CLUSTER and element == 0xE7 and 1 <= length <= 8:
                tick = int.from_bytes(file.read(length), "big")
                last = result["last_cluster_tick"]
                if last is None:
                    result["first_cluster_tick"] = tick
                else:
                    track_range(result, "cluster_interval_ticks", tick - last)
                result["last_cluster_tick"] = tick
                # A sized Cluster can be skipped after obtaining its timestamp.
                if sized:
                    end = stop
            file.seek(end)
        else:
            result["scan_status"] = "element_limit"
    return result


def track_range(result, field, value):
    for name, combine in (("min", min), ("max", max)):
        key = f"{name}_{field}"
        result[key] = value if result[key] is None else combine(result[key], value)


def analyze(path):
    report = scan(path)
    manifest = path.parent / "manifest.json"
    if manifest.is_file() and manifest.stat().st_size <= 65536:
        try:
            settings = json.loads(manifest.read_text(encoding="utf-8-sig"))
            if settings.get("backend") in ("obs", "ffmpeg", "obs-reference"):
                install = settings.get("installation") or {}
                report["source"] = {"backend": settings["backend"], "obs_version": install.get("version"),
                                    "effective": settings.get("effective")}
        except (OSError, ValueError, AttributeError):
            pass
    try:
        info = probe(path, "-read_intervals", "%+3", "-show_streams", "-show_packets",
                     "-show_entries", "stream=index,codec_name,codec_type,width,height,avg_frame_rate,sample_rate,channels,time_base:packet=stream_index,pts_time,dts_time,flags")
    except (subprocess.SubprocessError, json.JSONDecodeError):
        report["ffprobe_status"] = "unavailable_or_incomplete"
        return report
    report["tracks"] = info.get("streams", [])
    packets = info.get("packets", [])
    report["packets_head"] = packets
    report["head_timestamps"] = timestamp_summary(packets)
    report["ffprobe_status"] = "sampled_first_3_seconds"
    return report


def timestamp_summary(packets):
    streams = {}
    for packet in packets:
        streams.setdefault(packet["stream_index"], []).append(packet)
    result = {}
    for index, stream in streams.items():
        pts = [float(packet["pts_time"]) for packet in stream if "pts_time" in packet]
        dts = [float(packet["dts_time"]) for packet in stream if "dts_time" in packet]
        result[index] = dict(
            packets=len(stream), first_pts=min(pts, default=None), max_pts=max(pts, default=None),
            dts_monotonic=all(a <= b for a, b in zip(dts, dts[1:])) if dts else None,
            pts_reordered=any(a > b for a, b in zip(pts, pts[1:])),
            key_pts=[float(packet["pts_time"]) for packet in stream
                     if "K" in packet["flags"] and "pts_time" in packet],
        )
    return result


def poll(path, seconds, interval, destination):
    with destination.open("x", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["seconds", "observed_bytes", "readable", "prefix_sha256"])
        start = time.monotonic()
        while time.monotonic() - start <= seconds:
            elapsed = time.monotonic() - start
            try:
                with path.open("rb") as source:
                    size = os.fstat(source.fileno()).st_size
                    header = hashlib.sha256(source.read(min(size, 1024))).hexdigest()
                writer.writerow([f"{elapsed:.3f}", size, True, header])
            except OSError:
                writer.writerow([f"{elapsed:.3f}", "", False, ""])
            file.flush()
            time.sleep(interval)


def compare(reference, simulation):
    result = {"sources": {"reference": reference.get("source"), "simulation": simulation.get("source")}}
    for name in ("unknown_segment_size", "scale_ns"):
        first, second = reference.get(name), simulation.get(name)
        result[name] = comparison(first, second)
    for name in ("seek_head", "info", "tracks", "cues"):
        result[f"{name}_present"] = comparison(name in reference["elements"], name in simulation["elements"])
    result["duration_present"] = comparison(reference["duration_ticks"] is not None,
                                             simulation["duration_ticks"] is not None)
    fields = ("codec_name", "codec_type", "width", "height", "avg_frame_rate", "sample_rate", "channels")
    result["track_format"] = comparison(*[
        [{key: track[key] for key in fields if key in track} for track in report["tracks"]]
        if "tracks" in report else None for report in (reference, simulation)
    ])
    for name in ("bytes", "clusters", "min_cluster_bytes", "max_cluster_bytes",
                 "min_cluster_interval_ticks", "max_cluster_interval_ticks"):
        result[name] = {"reference": reference.get(name), "simulation": simulation.get(name),
                        "status": "observed", "reason": "depends on duration, content and encoder"}
    return result


def comparison(first, second):
    status = "unsupported" if first is None or second is None else ("pass" if first == second else "different")
    return {"reference": first, "simulation": second, "status": status}
