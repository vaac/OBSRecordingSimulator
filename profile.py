"""Read only the recording fields used by the CLI and its preview."""

import configparser
from fractions import Fraction
import json
import os
from pathlib import Path

from backend import muxer_options


def profile_root(custom=None, obs_bin=None):
    if custom:
        return custom.resolve()
    if obs_bin:
        portable = obs_bin.resolve().parents[1] / "config" / "obs-studio" / "basic" / "profiles"
        if portable.is_dir():
            return portable
    return Path(os.environ["APPDATA"]) / "obs-studio" / "basic" / "profiles"


def load(root, name):
    if Path(name).name != name or name in {".", ".."}:
        raise ValueError("Select a profile folder name")
    directory = root / name
    config = configparser.ConfigParser(interpolation=None, strict=False)
    if not config.read(directory / "basic.ini", encoding="utf-8-sig"):
        raise ValueError("Profile not found")
    mode = config.get("Output", "Mode", fallback="Simple")
    advanced = mode.casefold() == "advanced"
    section = "AdvOut" if advanced else "SimpleOutput"

    def value(key, default=None):
        return config.get(section, key, fallback=default)

    fps_type = config.getint("Video", "FPSType", fallback=0)
    if fps_type == 1:
        fps = config.get("Video", "FPSInt", fallback="30")
    elif fps_type == 2:
        fps = Fraction(config.getint("Video", "FPSNum"), config.getint("Video", "FPSDen"))
    else:
        raw = config.get("Video", "FPSCommon", fallback="30")
        fps = {"23.976": "24000/1001", "29.97": "30000/1001", "59.94": "60000/1001",
               "119.88": "120000/1001"}.get(raw, raw)
    uses_stream = value("RecEncoder", "none") in ("none", "use_stream") if advanced else value("RecQuality", "Stream") == "Stream"
    encoder = value("Encoder" if uses_stream else "RecEncoder", "obs_x264" if advanced else "x264")
    codec = "av1" if "av1" in encoder.lower() else ("hevc" if "hevc" in encoder.lower() else "h264")
    audio = value("AudioEncoder" if uses_stream and not advanced else "RecAudioEncoder", "aac")
    if audio == "none":
        audio = value("AudioEncoder", "aac")
    container = value("RecFormat2", value("RecFormat", "mkv"))
    output_type = value("RecType", "Standard") if advanced else "Standard"
    mask = int(value("RecTracks", "1"), 0)
    layout = config.get("Audio", "ChannelSetup", fallback="Stereo")
    fields = dict(fps=str(Fraction(fps)), codec=codec, sample_rate=config.getint("Audio", "SampleRate", fallback=48000),
                  audio_tracks=(mask & 63).bit_count())
    for setting, ini_key in (("width", "OutputCX"), ("height", "OutputCY")):
        if config.has_option("Video", ini_key):
            fields[setting] = config.getint("Video", ini_key)
    inferred = {"codec": "encoder identifier", "fps": "OBS defaults when omitted",
                "audio_tracks": "recording mask", "encoder": "synthetic FFmpeg encoder is used"}
    unsupported = []
    if output_type != "Standard" or container != "mkv":
        unsupported.append("Only standard Matroska recording is supported")
    rescale = value("RecRescaleRes", "")
    if advanced and config.getboolean(section, "RecUseRescale", fallback=False):
        dimensions = rescale.lower().split("x", 1)
        if len(dimensions) == 2 and all(item.isdecimal() for item in dimensions):
            fields["width"], fields["height"] = map(int, dimensions)
        else:
            unsupported.append("Recording rescale settings require an explicit width and height")
    if layout in ("Mono", "Stereo"):
        fields["channels"] = 1 if layout == "Mono" else 2
    else:
        unsupported.append("Audio channel layout requires override to mono or stereo")
    if audio not in ("aac", "ffmpeg_aac", "CoreAudio_AAC", "libfdk_aac"):
        unsupported.append("Only AAC audio is supported; select a supported override")
    if advanced:
        settings_path = directory / ("streamEncoder.json" if uses_stream else "recordEncoder.json")
        settings = json.loads(settings_path.read_text(encoding="utf-8-sig")) if settings_path.is_file() else {}
        for destination, source in (("bitrate", "bitrate"), ("bframes", "bf")):
            if type(settings.get(source)) is int:
                fields[destination] = settings[source]
        interval = settings.get("keyint_sec", 0)
        if interval:
            fields["gop"] = round(Fraction(fps) * int(interval))
        rate = settings.get("rate_control")
        if rate in ("CBR", "VBR", "CQP", "CRF"):
            fields["rate_control"] = rate
        elif encoder in ("obs_x264", "x264") and not rate:
            fields["rate_control"] = "CBR"
            inferred["rate_control"] = "OBS x264 default"
        elif rate:
            unsupported.append("The encoder rate control requires an explicit simulator override")
        for setting in str(settings.get("x264opts", "")).split():
            key, _, val = setting.partition("=")
            if key in ("bframes", "keyint") and val.isdecimal():
                fields["bframes" if key == "bframes" else "gop"] = int(val)
        for key in ("cqp", "qp", "crf"):
            if type(settings.get(key)) is int:
                fields["quality"] = settings[key]
                break
        tracks = [index for index in range(1, 7) if mask & (1 << (index - 1))]
        rates = [int(value(f"Track{track}Bitrate", "160")) for track in tracks]
        if rates:
            fields["audio_bitrate"] = max(rates)
        if len(set(rates)) > 1:
            unsupported.append("Different audio track rates are approximated with the maximum rate")
    elif uses_stream:
        fields.update(rate_control="CBR", bitrate=int(value("VBitrate", "6000")),
                      audio_bitrate=int(value("ABitrate", "160")))
    else:
        unsupported.append("Simple recording quality preset is approximated by the simulator preset")
    try:
        fields["muxer"] = " ".join(f"{key}={val}" for key, val in muxer_options(value("RecMuxerCustom", value("MuxerCustom", ""))).items())
    except ValueError:
        unsupported.append("Profile muxer options include unsupported keys or values")
    return dict(profile=name, mode=mode, output_type=output_type, container=container, encoder=encoder,
                audio_encoder=audio, settings=fields, inferred=inferred, unsupported=unsupported)
