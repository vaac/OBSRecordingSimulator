"""Adapter for the private Windows x64 OBS Studio 33.0.3 muxer protocol."""

import ctypes as C
from ctypes import wintypes
import os
from pathlib import Path
import struct
import subprocess

from packets import extradata


SUPPORTED_VERSION = "33.0.3"
PACKET_HEADER = struct.Struct("<qqIIi?3x")
SAFE_OPTIONS = {"cluster_size_limit": (-1, 16 * 1024**2), "cluster_time_limit": (-1, 10_000),
                "reserve_index_space": (0, 1024**2), "cues_to_front": (0, 1), "write_crc32": (0, 1)}


def exe_version(path):
    version = C.WinDLL("version", use_last_error=True)
    version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, C.c_void_p]
    version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, C.c_void_p]
    version.VerQueryValueW.argtypes = [C.c_void_p, wintypes.LPCWSTR, C.POINTER(C.c_void_p),
                                       C.POINTER(wintypes.UINT)]
    size = version.GetFileVersionInfoSizeW(str(path), None)
    data = C.create_string_buffer(size)
    info, length = C.c_void_p(), wintypes.UINT()
    if not size or not version.GetFileVersionInfoW(str(path), 0, size, data):
        raise ValueError(f"No Windows version information for {path}")
    if not version.VerQueryValueW(data, "\\", C.byref(info), C.byref(length)) or length.value < 24:
        raise ValueError(f"Invalid Windows version information for {path}")
    fields = C.cast(info, C.POINTER(wintypes.DWORD))
    ms, ls = fields[2], fields[3]
    return f"{ms >> 16}.{ms & 65535}.{ls >> 16}"


def architecture(path):
    with path.open("rb") as file:
        if file.read(2) != b"MZ":
            raise ValueError(f"Invalid PE executable: {path}")
        file.seek(60)
        file.seek(struct.unpack("<I", file.read(4))[0])
        if file.read(4) != b"PE\0\0":
            raise ValueError(f"Invalid PE executable: {path}")
        return struct.unpack("<H", file.read(2))[0]


def discover(obs_bin=None):
    bin_dir = (obs_bin or Path(os.environ.get("ProgramFiles", "C:/Program Files"))
               / "obs-studio" / "bin" / "64bit").resolve()
    exe, helper = bin_dir / "obs64.exe", bin_dir / "obs-ffmpeg-mux.exe"
    version = exe_version(exe)
    return {"version": version, "exe": str(exe), "helper": str(helper),
            "architecture": "x64" if architecture(exe) == architecture(helper) == 0x8664 else "unsupported",
            "libraries": sorted(file.name for file in bin_dir.glob("av*.dll")),
            "protocol_supported": version == SUPPORTED_VERSION}


def muxer_options(value):
    result = {}
    for item in value.split():
        key, sep, number = item.partition("=")
        if not sep or key not in SAFE_OPTIONS or len(number) > 10 or not number.isascii() or not number.lstrip("-").isdigit():
            raise ValueError("Unsupported muxer option; use allowlisted numeric Matroska options")
        minimum, maximum = SAFE_OPTIONS[key]
        if not minimum <= int(number) <= maximum:
            raise ValueError(f"Muxer option {key} must be between {minimum} and {maximum}")
        result[key] = number
    return result


class ObsMuxer:
    def __init__(self, installation, output, settings, metadata, stderr):
        if not installation["protocol_supported"] or installation["architecture"] != "x64":
            raise ValueError(f"The OBS backend requires Windows x64 OBS Studio {SUPPORTED_VERSION}")
        tracks = settings.audio_tracks
        fps = settings.fps
        args = [installation["helper"], str(output), 1, tracks, settings.codec, settings.bitrate,
                settings.width, settings.height, 1, 1, 1, 1, 1, 0, fps.numerator, fps.denominator, 0]
        if tracks:
            args.append("aac")
            for track in range(tracks):
                # The discarded negative AAC priming packet is outside the repeated cycle.
                args.extend([f"Track {track + 1}", settings.audio_bitrate, settings.sample_rate,
                             1024, 0, settings.channels])
        custom = " ".join(f"{key}={value}" for key, value in muxer_options(settings.muxer).items())
        args += ["", custom]
        self.process = subprocess.Popen([str(value) for value in args], stdin=subprocess.PIPE,
                                        stdout=stderr, stderr=stderr, cwd=Path(args[0]).parent,
                                        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        self.payload_bytes = 0
        try:
            for index, stream in enumerate(metadata):
                self.write(index, 0, 0, False, extradata(stream))
        except BaseException:
            self.finish(abrupt=True)
            raise

    def write(self, index, pts, dts, key, data):
        packet_type = int(index > 0)
        track = index - packet_type
        self.process.stdin.write(PACKET_HEADER.pack(pts, dts, len(data), track, packet_type, key))
        self.process.stdin.write(data)
        self.payload_bytes += len(data)

    def finish(self, abrupt=False):
        if abrupt and self.process.poll() is None:
            self.process.kill()
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            return self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            raise RuntimeError("The muxer failed to stop within 15 seconds")
