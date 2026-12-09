import struct
from datetime import datetime

from fake_dvr import access_units, frame, wrap_annexb, wrap_timed
from zoio.xmstream import Demuxer, frame_time, pack_time


def test_frame_time_round_trip():
    when = datetime(2026, 12, 8, 20, 43, 59)
    assert frame_time(pack_time(when)) == when
    assert frame_time(0) is None  # hora zerada: quadro sem hora


def test_frames_have_time_and_size(hevc_es):
    start = datetime(2026, 12, 8, 11, 40, 0)
    data = wrap_timed(hevc_es, start, fps=15, width=320, height=240)
    demux = Demuxer()
    frames = []
    for i in range(0, len(data), 777):  # pedaços que cortam quadros no meio
        frames += demux.frames(data[i : i + 777])
    keys = [f for f in frames if f.key]
    assert keys and keys[0].time == start
    assert all(f.codec == "hevc" and f.fps == 15 and (f.width, f.height) == (320, 240) for f in keys)
    assert [f.time for f in keys] == sorted(f.time for f in keys)
    assert sum(len(f.data) for f in frames) == len(hevc_es)  # nada perdido nem duplicado
    assert len(frames) == len(access_units(hevc_es))
    assert demux.info.audio_frames > 0


def test_feed_still_returns_the_video(hevc_es):
    data = wrap_annexb(hevc_es)
    demux = Demuxer()
    out = b"".join(demux.feed(data[i : i + 1000]) for i in range(0, len(data), 1000))
    assert out == b"".join(f.data for f in Demuxer().frames(data))
    assert demux.info.codec == "hevc" and demux.info.video_frames > 0


def test_jpeg_and_garbage_are_skipped():
    payload = b"\x00\x00\x00\x01\x40\x01" + b"x" * 20
    jpeg = b"\x00\x00\x01\xfe" + struct.pack("<BBBBII", 0, 0, 10, 10, 0, 4) + b"JPEG"
    data = b"lixo" + jpeg + frame(0xFC, payload)
    frames = Demuxer().frames(data)
    assert len(frames) == 1 and frames[0].key and frames[0].data == payload
