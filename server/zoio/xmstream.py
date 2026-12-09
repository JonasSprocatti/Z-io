"""Leitura do formato de mídia privado da Xiongmai (gravações baixadas por DVRIP).

O fluxo é uma sequência de quadros, cada um com um cabeçalho que começa
por 00 00 01 + tipo:

    FC / FE  quadro I de vídeo / JPEG (16 bytes: mídia, fps, largura/8,
             altura/8, data/hora, tamanho)
    FD       quadro P de vídeo (8 bytes: tamanho)
    FA       áudio (8 bytes: mídia, taxa, tamanho u16)
    F9       informação extra (8 bytes: tipo, n, tamanho u16)

Depois do cabeçalho vem o quadro em Annex B (H.264/H.265), que pode ser
remuxado para MP4 pelo ffmpeg sem recodificar. A data/hora do quadro I é a
do relógio do DVR (hora local), com resolução de 1 segundo.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from datetime import datetime

KINDS = (0xF9, 0xFA, 0xFC, 0xFD, 0xFE)
CODECS = {1: "mpeg4", 2: "h264", 3: "hevc", 0x12: "h264", 0x13: "hevc"}


def frame_time(value: int) -> datetime | None:
    """Data/hora do cabeçalho do quadro I (campos de bits, hora local do DVR)."""
    try:
        return datetime(
            ((value >> 26) & 0x3F) + 2000,
            (value >> 22) & 0x0F,
            (value >> 17) & 0x1F,
            (value >> 12) & 0x1F,
            (value >> 6) & 0x3F,
            value & 0x3F,
        )
    except ValueError:  # zero ou lixo: o quadro fica sem hora
        return None


def pack_time(when: datetime) -> int:
    """O inverso de frame_time (usado pelos testes e pelo DVR simulado)."""
    return (
        ((when.year - 2000) << 26) | (when.month << 22) | (when.day << 17)
        | (when.hour << 12) | (when.minute << 6) | when.second
    )


@dataclass
class StreamInfo:
    codec: str | None = None
    fps: int | None = None
    width: int | None = None
    height: int | None = None
    video_frames: int = 0
    audio_frames: int = 0
    skipped_bytes: int = 0


@dataclass
class Frame:
    """Um quadro de vídeo. Só o quadro I (key) traz hora, codec e tamanho."""

    key: bool
    data: bytes
    time: datetime | None = None
    codec: str | None = None
    fps: int | None = None
    width: int | None = None
    height: int | None = None


class Demuxer:
    """Recebe pedaços arbitrários e devolve o vídeo: em bytes (feed) ou em quadros (frames)."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.info = StreamInfo()

    def feed(self, chunk: bytes) -> bytes:
        return b"".join(f.data for f in self.frames(chunk))

    def frames(self, chunk: bytes) -> list[Frame]:
        self.buf.extend(chunk)
        out: list[Frame] = []
        buf = self.buf
        pos = 0
        while True:
            if len(buf) - pos < 8:
                break
            if buf[pos : pos + 3] != b"\x00\x00\x01" or buf[pos + 3] not in KINDS:
                nxt = self._resync(pos + 1)
                if nxt is None:
                    keep = max(pos, len(buf) - 3)
                    self.info.skipped_bytes += keep - pos
                    pos = keep
                    break
                self.info.skipped_bytes += nxt - pos
                pos = nxt
                continue
            kind = buf[pos + 3]
            if kind in (0xFC, 0xFE):
                if len(buf) - pos < 16:
                    break
                media, fps, w, h, dt, size = struct.unpack_from("<BBBBII", buf, pos + 4)
                hdr = 16
            elif kind == 0xFD:
                (size,) = struct.unpack_from("<I", buf, pos + 4)
                hdr = 8
            else:
                _m, _n, size = struct.unpack_from("<BBH", buf, pos + 4)
                hdr = 8
            if len(buf) - pos < hdr + size:
                break
            payload = bytes(buf[pos + hdr : pos + hdr + size])
            if kind == 0xFC:
                info = self.info
                info.codec = CODECS.get(media, info.codec)
                info.fps = fps or info.fps
                info.width, info.height = w * 8, h * 8
                out.append(Frame(True, payload, frame_time(dt), info.codec, info.fps, info.width, info.height))
                info.video_frames += 1
            elif kind == 0xFD:
                out.append(Frame(False, payload))
                self.info.video_frames += 1
            elif kind == 0xFA:
                self.info.audio_frames += 1
            pos += hdr + size
        del buf[:pos]
        return out

    def _resync(self, start: int) -> int | None:
        """Posição do próximo cabeçalho conhecido, ou None se ainda não chegou."""
        buf = self.buf
        while True:
            nxt = buf.find(b"\x00\x00\x01", start)
            if nxt == -1 or nxt + 3 >= len(buf):
                return None
            if buf[nxt + 3] in KINDS:
                return nxt
            start = nxt + 1
