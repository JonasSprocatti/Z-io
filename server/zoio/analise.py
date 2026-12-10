"""Análise das gravações em busca de pessoas (roda no Pi, no serviço zoio-pessoas).

Para cada câmera de uma busca:

1. lista as gravações do DVR no período e baixa uma de cada vez, no ritmo da
   análise (fila limitada: o resto espera no DVR, não na memória do Pi);
2. guarda o vídeo baixado, sem recodificar, num "rolo" de pedaços de 30 s, só
   pelo tempo necessário para recortar os vídeos curtos;
3. decodifica só os quadros I (o DVR manda um a cada ~2 s) e procura pessoas
   quando a imagem muda, quando já tem alguém na cena ou a cada 20 s;
4. acompanha cada pessoa de um quadro para o outro (posição, tamanho e cor da
   roupa) e, quando ela some, grava a passagem: horário, quanto tempo ficou,
   a melhor foto, o rosto (se deu para ver) e, para quem ficou pelo menos o
   tempo mínimo, um vídeo do começo ao fim da visita.

O Pi 3 leva perto de um segundo por quadro analisado: 9 horas de gravação de
duas câmeras levam a noite toda. Por isso a mesma análise roda no PC de casa
(pc.py), que baixa direto do DVR e manda o resultado para o Pi. Por padrão só o
PC analisa: o serviço do Pi só lê as fotos de "Procurar por foto" e analisa
buscas se alguém ligar isso no app (Pessoas › "Deixar o Pi analisar também").
"""

from __future__ import annotations

import asyncio
import contextlib
import faulthandler
import gc
import json
import logging
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import av
import numpy as np
from PIL import Image, ImageDraw

from . import __version__, disco, dvrip, erros
from .clips import remux
from .config import Config
from .pessoas import (
    CANCELLED, CANCELLING, DONE, DVR_TIME, FAILED, PHOTO_FAILED, PHOTO_NO_FACE, PHOTO_READY, QUEUED, RUNNING, Pessoas, eta_text,
)
from .store import Store
from .visao import (
    FACE_ID_MODEL, FACE_MODEL, PERSON_MODEL, FaceShot, Models, align_face, appearance, benchmark, face_pose, find_model, is_night, resize,
)
from .xmstream import Demuxer, Frame

log = logging.getLogger(__name__)

ANALYSIS_W = 640  # largura da imagem analisada (a altura segue a proporção da câmera)
DET_MIN = 0.30  # confiança mínima de uma pessoa para continuar um acompanhamento
NEW_MIN = 0.45  # ... e para começar um novo
KEEP_MIN = 0.55  # passagem com um quadro só precisa disto
MOTION_DIFF = 10.0  # diferença média (0-255) num bloco de 10x10 da imagem 160x90
IDLE_EVERY = 20.0  # sem movimento, procura pessoas mesmo assim a cada tantos segundos
MAX_GAP = 10.0  # some por mais que isso: a passagem acabou
FACE_MIN_PERSON_H = 70  # altura mínima da pessoa (px na imagem de análise) para tentar o rosto
FACE_TRIES = 30  # tentativas de rosto por passagem
STILL_SECONDS = 600  # parada no mesmo lugar por 10 min: provavelmente não é gente
PREROLL, POSTROLL = 5.0, 4.0  # segundos antes e depois da visita no vídeo
CLIP_HEAD, CLIP_TAIL = 120.0, 60.0  # visita longa: começo e fim
SEGMENT_SECONDS = 30.0
KEYFRAME_QUEUE = 6
DOWNLOAD_CHUNKS = 32
PROGRESS_EVERY = 2.0
HEARTBEAT_EVERY = 15.0
# Vigia: sem baixar nem analisar nada nesse tempo, a análise travou num ponto de onde
# não volta sozinha (um decodificador, a rede). Só recomeçar o programa solta isso: no
# Pi o systemd abre de novo, no PC o atalho. A busca continua de onde parou.
STALL_LIMIT = 15 * 60.0
STALL_CHECK = 30.0
STALL_EXIT = 75
STALL_SKIP = 60.0  # travou duas vezes no mesmo ponto: pula esse tanto de vídeo
STALL_FILE = "travou.json"
# Espaço livre (disco.py): abaixo da folga, a busca espera em vez de encher o cartão.
SPACE_EVERY = 5.0  # confere o espaço livre no máximo a cada tantos segundos
SPACE_WAIT = 30.0  # sem espaço: espera tanto e confere de novo
# Modelos no Pi: só carregam quando precisa (uma foto para ler, ou uma busca com a análise
# no Pi ligada). Sem uso por MODEL_IDLE e com a análise no Pi desligada, saem da memória.
MODEL_IDLE = 600.0
LOAD_RETRY = 60.0  # não carregaram: tenta de novo depois de tanto tempo
_exit = os._exit  # os testes trocam

EPOCH = datetime(1970, 1, 1)


def to_ts(when: datetime) -> float:
    """Segundos de um horário do DVR (hora local, sem fuso), só para fazer conta."""
    return (when - EPOCH).total_seconds()


def fmt(ts: float) -> str:
    return (EPOCH + timedelta(seconds=round(ts))).strftime(DVR_TIME)


def parse(text: str) -> float:
    return to_ts(datetime.strptime(text, DVR_TIME))


def iou(a, b) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


def analysis_size(aspect: str | None, width: int, height: int) -> tuple[int, int]:
    if aspect:
        w, h = (int(x) for x in aspect.split(":"))
        ratio = w / h
    else:
        ratio = width / max(height, 1)
    return ANALYSIS_W, int(round(ANALYSIS_W / ratio / 2) * 2)


def clip_ranges(first: float, last: float) -> list[tuple[float, float]]:
    a, b = first - PREROLL, last + POSTROLL
    if b - a <= CLIP_HEAD + CLIP_TAIL + 2 * PREROLL:
        return [(a, b)]
    return [(a, first + CLIP_HEAD), (last - CLIP_TAIL, b)]


# ---------------------------------------------------------------- rolo de vídeo


@dataclass
class Gop:
    time: float
    segment: int
    offset: int
    length: int = 0
    end: float | None = None  # hora do próximo quadro I (o GOP vai até lá)


@dataclass
class Segment:
    id: int
    path: Path
    first: float
    last: float
    size: int = 0


class Spool:
    """Vídeo baixado (Annex B, sem recodificar) em pedaços de ~30 s, para recortar os clipes."""

    def __init__(self, directory: Path):
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True, exist_ok=True)
        self.dir = directory
        self.segments: dict[int, Segment] = {}
        self.gops: list[Gop] = []
        self.current: Segment | None = None
        self.fh = None
        self.next_id = 0
        self.skipping = True
        self.resume: float | None = None  # baixando o mesmo arquivo de novo: o que vem antes disto já está no rolo
        self.keep: list[tuple[float, float]] = []  # trechos que a análise ainda vai querer (atualizado por ela)

    def restart(self) -> None:
        """O download do arquivo recomeça do início (caiu no meio): o que já está no rolo não
        entra de novo, e o último GOP, que pode ter ficado pela metade, entra de novo inteiro."""
        self.skipping = True
        if self.gops:
            self.resume = self.gops.pop().time

    def add(self, frame: Frame, ts: float | None) -> None:
        if frame.key:
            # Sem hora, ou repetido (o download recomeçou do início do arquivo): fica de fora.
            if ts is None or (self.gops and ts < self.gops[-1].time) or (self.resume is not None and ts < self.resume):
                self.skipping = True
                return
            self.skipping = False
            self.resume = None
            if self.gops and self.gops[-1].end is None:  # um buraco na gravação não estica o GOP anterior
                prev = self.gops[-1]
                prev.end = ts if ts - prev.time <= 10 else prev.time + 2.0
            if self.current is None or ts - self.current.first >= SEGMENT_SECONDS:
                self._rotate(ts)
            self.gops.append(Gop(ts, self.current.id, self.current.size))
        elif self.skipping or not self.gops:
            return  # quadro P sem o quadro I dele: não serve para o vídeo
        self.fh.write(frame.data)
        self.current.size += len(frame.data)
        self.gops[-1].length += len(frame.data)
        if ts is not None:
            self.current.last = max(self.current.last, ts)

    def _rotate(self, ts: float) -> None:
        if self.fh:
            self.fh.close()
        seg = Segment(self.next_id, self.dir / f"{self.next_id:06d}.es", ts, ts)
        self.next_id += 1
        self.segments[seg.id] = seg
        self.current = seg
        self.fh = seg.path.open("wb")

    def extract(self, ranges: list[tuple[float, float]], dst: Path) -> bool:
        """Junta num arquivo os GOPs que cobrem os intervalos. False se não tinha nada."""
        if self.fh:
            self.fh.flush()
        chosen: list[Gop] = []
        for g in self.gops:
            end = g.end if g.end is not None else g.time + 2.0
            if any(g.time <= b and end > a for a, b in ranges) and g.segment in self.segments:
                chosen.append(g)
        if not chosen:
            return False
        with dst.open("wb") as out:
            handles: dict[int, object] = {}
            try:
                for g in chosen:
                    fh = handles.get(g.segment)
                    if fh is None:
                        fh = handles[g.segment] = self.segments[g.segment].path.open("rb")
                    fh.seek(g.offset)
                    out.write(fh.read(g.length))
            finally:
                for fh in handles.values():
                    fh.close()
        return True

    def trim(self, keep: list[tuple[float, float]], before: float) -> None:
        """Apaga os pedaços antigos que nenhum vídeo ainda vai precisar."""
        for seg in list(self.segments.values()):
            if seg is self.current or seg.last >= before:
                continue
            if any(seg.first <= b and seg.last + 2.0 >= a for a, b in keep):
                continue
            seg.path.unlink(missing_ok=True)
            del self.segments[seg.id]
        self.gops = [g for g in self.gops if g.segment in self.segments]

    def close(self) -> None:
        if self.fh:
            self.fh.close()
            self.fh = None
        shutil.rmtree(self.dir, ignore_errors=True)

    @property
    def bytes(self) -> int:
        return sum(s.size for s in self.segments.values())


# ---------------------------------------------------------------- acompanhamento


@dataclass
class Sighting:
    time: float
    box: np.ndarray  # x1, y1, x2, y2 na imagem de análise
    score: float


@dataclass
class Detection:
    box: np.ndarray
    score: float
    look: np.ndarray | None  # cor da roupa


class Track:
    def __init__(self, track_id: int, t: float, det: Detection):
        self.id = track_id
        self.sightings: list[Sighting] = [Sighting(t, det.box, det.score)]
        self.look_sum = det.look.copy() if det.look is not None else None
        self.look_n = 1 if det.look is not None else 0
        self.faces: list = []  # FaceShot, os 3 melhores
        self.face_tries = 0
        self.best_q = -1.0
        self.best_frame: np.ndarray | None = None
        self.best_box: np.ndarray | None = None
        self.best_crop: np.ndarray | None = None
        self.night = 0
        self.day = 0
        self.file: dict | None = None

    @property
    def first(self) -> float:
        return self.sightings[0].time

    @property
    def last(self) -> float:
        return self.sightings[-1].time

    @property
    def seconds(self) -> float:
        return self.last - self.first

    @property
    def score(self) -> float:
        return max(s.score for s in self.sightings)

    def look(self) -> np.ndarray | None:
        if not self.look_n:
            return None
        v = self.look_sum / self.look_n
        n = float(np.linalg.norm(v))
        return (v / n).astype(np.float32) if n else v.astype(np.float32)

    def add(self, t: float, det: Detection) -> None:
        self.sightings.append(Sighting(t, det.box, det.score))
        if det.look is not None:
            if self.look_sum is None:
                self.look_sum, self.look_n = det.look.copy(), 1
            else:
                self.look_sum += det.look
                self.look_n += 1

    def add_face(self, shot) -> None:
        self.faces.append(shot)
        self.faces.sort(key=lambda f: f.quality, reverse=True)
        del self.faces[3:]

    def worst_face(self) -> float:
        return self.faces[-1].quality if len(self.faces) >= 3 else 0.0

    def is_still(self) -> bool:
        """Mesmo lugar o tempo todo, por muito tempo: estátua, roupa no varal, reflexo."""
        if self.seconds < STILL_SECONDS or len(self.sightings) < 5:
            return False
        ref = np.median(np.stack([s.box for s in self.sightings]), axis=0)
        return all(iou(s.box, ref) >= 0.7 for s in self.sightings)

    def keep(self) -> bool:
        return len(self.sightings) >= 2 or self.score >= KEEP_MIN


class Tracker:
    def __init__(self) -> None:
        self.active: list[Track] = []
        self.next_id = 1

    def expire(self, t: float) -> list[Track]:
        done = [tr for tr in self.active if t - tr.last > MAX_GAP or t < tr.last - 1]
        if done:
            self.active = [tr for tr in self.active if tr not in done]
        return done

    def update(self, t: float, dets: list[Detection]) -> list[tuple[Track, Detection]]:
        """Liga cada pessoa do quadro a quem já estava na cena (ou começa uma nova)."""
        pairs = []
        for i, tr in enumerate(self.active):
            for j, d in enumerate(dets):
                s = self._match(tr, d, t)
                if s is not None:
                    pairs.append((s, i, j))
        pairs.sort(key=lambda p: p[0], reverse=True)
        used_t: set[int] = set()
        used_d: set[int] = set()
        out = []
        for _, i, j in pairs:
            if i in used_t or j in used_d:
                continue
            used_t.add(i)
            used_d.add(j)
            self.active[i].add(t, dets[j])
            out.append((self.active[i], dets[j]))
        for j, d in enumerate(dets):
            if j not in used_d and d.score >= NEW_MIN:
                tr = Track(self.next_id, t, d)
                self.next_id += 1
                self.active.append(tr)
                out.append((tr, d))
        return out

    @staticmethod
    def _match(tr: Track, d: Detection, t: float) -> float | None:
        last = tr.sightings[-1].box
        box = d.box
        h_last, h_new = last[3] - last[1], box[3] - box[1]
        ratio = h_new / max(h_last, 1.0)
        if not 0.5 <= ratio <= 2.0:
            return None
        overlap = iou(last, box)
        dt = max(t - tr.last, 0.5)
        dist = float(np.hypot((last[0] + last[2] - box[0] - box[2]) / 2, (last[1] + last[3] - box[1] - box[3]) / 2)) / max(h_last, h_new, 1.0)
        reach = 0.5 + 0.8 * dt  # uma pessoa andando cobre perto de 0,8 da própria altura por segundo
        if overlap < 0.1 and dist > reach:
            return None
        look = tr.look()
        sim = float(look @ d.look) if look is not None and d.look is not None else 0.75
        if overlap < 0.3 and sim < 0.6:
            return None
        return overlap + 0.5 * max(0.0, 1.0 - dist / reach) + 0.5 * sim


# ---------------------------------------------------------------- análise de uma câmera


@dataclass
class Keyframe:
    time: float
    data: bytes
    codec: str
    fps: int
    width: int
    height: int
    file: dict


@dataclass
class Stats:
    keyframes: int = 0
    detections: int = 0
    detect_seconds: float = 0.0
    faces: int = 0
    decode_errors: int = 0


class Analyzer:
    """Estado da análise de uma câmera. Roda numa thread só (o ONNX usa as outras)."""

    def __init__(self, models: Models, aspect: str | None):
        self.models = models
        self.aspect = aspect
        self.tracker = Tracker()
        self.decoder = None
        self.codec: str | None = None
        self.pending: dict[int, Keyframe] = {}
        self.n = 0
        self.prev_blocks: np.ndarray | None = None
        self.last_t: float | None = None
        self.last_detect = -1e18
        self.saw_people = False
        self.stats = Stats()
        self.size: tuple[int, int] | None = None

    def process(self, kf: Keyframe) -> list[Track]:
        done: list[Track] = []
        if kf.codec != self.codec or self.decoder is None:
            done += self._flush()
            self.decoder = av.CodecContext.create(kf.codec, "r")
            self.decoder.thread_count = 1
            self.codec = kf.codec
        packet = av.Packet(kf.data)
        packet.pts = self.n
        self.pending[self.n] = kf
        self.n += 1
        try:
            frames = self.decoder.decode(packet)
        except av.error.FFmpegError as exc:
            self.stats.decode_errors += 1
            log.debug("quadro com defeito em %s: %s", fmt(kf.time), exc)
            self.pending.pop(packet.pts, None)
            return done
        for frame in frames:
            meta = self.pending.pop(frame.pts, None)
            if meta is not None:
                done += self._analyze(meta, frame)
        if len(self.pending) > 8:  # o decodificador engoliu quadros sem devolver: esquece
            for k in sorted(self.pending)[:-8]:
                self.pending.pop(k)
        return done

    def _flush(self) -> list[Track]:
        done: list[Track] = []
        if self.decoder is not None:
            try:
                for frame in self.decoder.decode(None):
                    meta = self.pending.pop(frame.pts, None)
                    if meta is not None:
                        done += self._analyze(meta, frame)
            except av.error.FFmpegError:
                pass
        self.pending.clear()
        return done

    def finish(self) -> list[Track]:
        done = self._flush()
        done += self.tracker.active
        self.tracker.active = []
        return done

    def _analyze(self, kf: Keyframe, frame) -> list[Track]:
        t = kf.time
        self.stats.keyframes += 1
        gray = frame.to_ndarray(format="gray", width=160, height=90).astype(np.float32)
        blocks = gray.reshape(9, 10, 16, 10).mean(axis=(1, 3))
        moved = self.prev_blocks is None or float(np.abs(blocks - self.prev_blocks).max()) > MOTION_DIFF
        jump = self.last_t is None or t - self.last_t > MAX_GAP or t < self.last_t
        self.prev_blocks, self.last_t = blocks, t
        done = self.tracker.expire(t)
        if not (moved or jump or self.tracker.active or self.saw_people or t - self.last_detect >= IDLE_EVERY):
            return done
        self.last_detect = t
        if self.size is None:
            self.size = analysis_size(self.aspect, frame.width, frame.height)
        w, h = self.size
        rgb = frame.to_ndarray(format="rgb24", width=w, height=h)
        started = time.perf_counter()
        found = self.models.people.detect(rgb, DET_MIN)
        self.stats.detect_seconds += time.perf_counter() - started
        self.stats.detections += 1
        self.saw_people = len(found) > 0
        if not len(found):
            return done
        dets = [Detection(b[:4].copy(), float(b[4]), appearance(rgb, b)) for b in found]
        night = is_night(rgb)
        full = None
        for tr, d in self.tracker.update(t, dets):
            tr.file = tr.file or kf.file
            if night:
                tr.night += 1
            else:
                tr.day += 1
            box_h = float(d.box[3] - d.box[1])
            q = d.score * min(1.0, box_h / 180.0)
            if q > tr.best_q:
                if full is None:
                    full = frame.to_ndarray(format="rgb24")
                tr.best_q, tr.best_frame, tr.best_box = q, rgb, d.box
                tr.best_crop = self._crop(full, d.box, (0.08, 0.06, 0.08, 0.04), 320)[0]
            if self.models.face_ready and box_h >= FACE_MIN_PERSON_H and tr.face_tries < FACE_TRIES:
                tr.face_tries += 1
                if full is None:
                    full = frame.to_ndarray(format="rgb24")
                shot = self._face(full, d.box, tr.worst_face())
                if shot is not None:
                    tr.add_face(shot)
                    self.stats.faces += 1
        return done

    def _crop(self, full: np.ndarray, box, margin, max_h: int, min_h: int = 0) -> tuple[np.ndarray, int]:
        """Recorte da imagem inteira da câmera, já na proporção certa (o DVR manda espremido),
        e a altura original do recorte em pixels da câmera."""
        w, h = self.size
        fh, fw = full.shape[:2]
        x1, y1, x2, y2 = (float(v) for v in box[:4])
        bw, bh = x2 - x1, y2 - y1
        x1, x2 = max(0.0, x1 - margin[0] * bw), min(float(w), x2 + margin[2] * bw)
        y1, y2 = max(0.0, y1 - margin[1] * bh), min(float(h), y2 + margin[3] * bh)
        sx, sy = fw / w, fh / h
        a, b = int(y1 * sy), max(int(y2 * sy), int(y1 * sy) + 1)
        c, d = int(x1 * sx), max(int(x2 * sx), int(x1 * sx) + 1)
        crop = full[a:b, c:d]
        out_h = int(min(max(crop.shape[0], min_h), max_h))
        out_w = max(1, int(round(out_h * (x2 - x1) / max(y2 - y1, 1.0))))
        return resize(np.ascontiguousarray(crop), out_w, out_h), crop.shape[0]

    def _face(self, full: np.ndarray, box, worst: float):
        """Procura o rosto na cabeça da pessoa (o recorte é ampliado para o detector achar)."""
        bh = float(box[3] - box[1])
        head = np.array([box[0], box[1], box[2], box[1] + 0.38 * bh], np.float32)
        crop, native_h = self._crop(full, head, (0.15, 0.08, 0.15, 0.0), 320, 192)
        scale = crop.shape[0] / max(native_h, 1)
        faces = self.models.faces.detect(crop)
        if not len(faces):
            return None
        best = None
        for f in faces:
            shot_q = self._face_quality(f, scale)
            if shot_q > worst and (best is None or shot_q > best[0]):
                best = (shot_q, f)
        if best is None:
            return None
        aligned = align_face(crop, best[1][4:14])
        return FaceShot(self.models.encoder.embed(aligned), aligned, best[0], float(best[1][2]) / scale)

    @staticmethod
    def _face_quality(face, scale: float) -> float:
        real_w = float(face[2]) / scale
        if real_w < 20:
            return 0.0
        pose = face_pose(face)
        if pose < 0.3:
            return 0.0
        return float(face[14]) * min(1.0, real_w / 64.0) * (0.5 + 0.5 * pose)

    def keep_ranges(self) -> list[tuple[float, float]]:
        return [(tr.first - PREROLL, tr.first + CLIP_HEAD) for tr in self.tracker.active]

    def keep_before(self, now: float) -> float:
        lasts = [tr.last for tr in self.tracker.active]
        return min([now - PREROLL - 2.0] + [x - CLIP_TAIL - PREROLL for x in lasts])


def _kb(entry: dict) -> int:
    try:
        return int(str(entry.get("FileLength", "0")), 16) * 1024
    except ValueError:
        return 0


def save_images(track: Track, scan_dir: Path, passage_id: int) -> None:
    scan_dir.mkdir(parents=True, exist_ok=True)
    if track.best_crop is not None:
        Image.fromarray(track.best_crop).save(scan_dir / f"{passage_id}-recorte.jpg", quality=85)
    if track.best_frame is not None:
        img = Image.fromarray(track.best_frame)
        x1, y1, x2, y2 = (float(v) for v in track.best_box[:4])
        ImageDraw.Draw(img).rectangle([x1, y1, x2, y2], outline=(255, 200, 0), width=3)
        img.save(scan_dir / f"{passage_id}-quadro.jpg", quality=80)
    if track.faces:
        Image.fromarray(track.faces[0].crop).save(scan_dir / f"{passage_id}-rosto.jpg", quality=90)


# ---------------------------------------------------------------- uma busca


class CameraProgress:
    def __init__(self, camera: int, window: float):
        self.camera = camera
        self.state = "na fila"
        self.files = 0
        self.bytes = 0
        self.received = 0
        self.ranges: list[tuple[float, float]] = []  # trechos com gravação, dentro do período
        self.window = window
        self.until: float | None = None  # até onde já analisou
        self.people = 0
        self.stayed = 0
        self.errors: list[str] = []
        self.fixed: float | None = None  # câmera que ficou pronta antes de a busca ser retomada
        self.base = 0.0  # vídeo já analisado antes desta vez (busca retomada): fica fora do ritmo
        self.listed = False  # já listou as gravações desta vez (a câmera pode recomeçar, sem espaço)

    @property
    def seconds(self) -> float:
        """Vídeo a analisar. Antes de listar as gravações, o período inteiro."""
        if self.fixed is not None:
            return self.fixed
        return sum(b - a for a, b in self.ranges) if self.ranges or self.state not in ("na fila", "listando") else self.window

    @property
    def done(self) -> float:
        if self.state in ("pronta", "erro"):
            return self.seconds
        if self.until is None:
            return 0.0
        return sum(max(0.0, min(b, self.until) - a) for a, b in self.ranges)

    def public(self) -> dict:
        return {
            "state": self.state, "files": self.files, "bytes": self.bytes, "received": self.received,
            "seconds": round(self.seconds), "done": round(self.done), "until": fmt(self.until) if self.until else None,
            "people": self.people, "stayed": self.stayed, "errors": self.errors[-5:],
        }


class NoSpace(Exception):
    """Abaixo da folga livre (disco.py): a busca para de baixar e espera liberar espaço."""


class Scan:
    def __init__(self, worker: "Worker", scan: dict):
        self.worker = worker
        self.cfg = worker.cfg
        self.db = worker.db
        self.scan = scan
        self.id = scan["id"]
        self.begin = parse(scan["begin"])
        self.end = parse(scan["end"])
        self.min_stay = scan["min_stay"]
        old = (scan.get("detail") or {}).get("cameras", {})
        self.cams: dict[int, CameraProgress] = {}
        for c in scan["cameras"]:
            p = CameraProgress(c, self.end - self.begin)
            prev = old.get(str(c))
            if prev:  # busca retomada depois de o serviço reiniciar
                p.state = prev.get("state") if prev.get("state") in ("pronta", "erro") else "na fila"
                p.until = parse(prev["until"]) if prev.get("until") else None
                p.people, p.stayed = prev.get("people", 0), prev.get("stayed", 0)
                p.errors = prev.get("errors", [])
                if p.state in ("pronta", "erro"):
                    p.fixed = p.base = float(prev.get("seconds") or 0)
            self.cams[c] = p
        self.runner = scan.get("runner") or "pi"
        self.cancelled = False
        self.lost = False  # a busca foi tirada daqui (resolvida no app sem esperar): não grava mais nada
        self.handoff = False  # a busca mudou de lugar (Pi ↔ PC): para aqui e volta para a fila
        self.started = time.monotonic()
        self.moved = self.started  # última vez que baixou ou analisou algo (para o vigia)
        self.current: int | None = None  # câmera em andamento
        self.downloaded = 0
        self.last_write = 0.0
        self.space: dict | None = None  # esperando liberar espaço (vai no andamento: o app avisa)
        self.space_at: float | None = None
        self.space_ok = True
        self.db_full = False
        self.stats = Stats()
        self.dir = self.db.scan_dir(self.id)
        self._skip_stall()

    def connection(self) -> dvrip.Connection:
        return dvrip.Connection(self.cfg.dvr_host, self.cfg.dvr_port, self.cfg.dvr_user, self.cfg.dvr_pass, timeout=15)

    def explain(self, exc: BaseException) -> str:
        """O erro em português claro, com o que fazer (o original vai para o log)."""
        return erros.dvr(exc, self.cfg.dvr_host, self.cfg.dvr_port)

    def lose(self) -> None:
        """A busca não está mais aqui: mandaram parar ou mudar de lugar e quem estava com ela
        não confirmou a tempo, então o app resolveu sem esperar (Pessoas.release_stale). Para
        sem gravar mais nada nela, para não misturar com quem continuar."""
        if self.lost:
            return
        self.lost = self.cancelled = True
        if hasattr(self.db, "lose"):  # no PC: o programa avisa na janela e para de mandar
            self.db.lose()
        else:
            log.warning("busca %d saiu deste serviço (parada ou passada para outro lugar no app): parando sem gravar mais nada", self.id)

    async def run(self) -> None:
        stop = threading.Event()
        threading.Thread(target=self._watch, args=(stop,), name="vigia", daemon=True).start()
        try:
            await self._run()
        finally:
            stop.set()
        _forget_stall(self.cfg.data_dir / STALL_FILE, self.id)

    def _watch(self, stop: threading.Event) -> None:
        """Linha de execução à parte: percebe a busca parada mesmo se o resto travar."""
        while not stop.wait(STALL_CHECK):
            idle = time.monotonic() - self.moved
            if idle >= STALL_LIMIT:
                self.stalled(idle)
                return

    def stalled(self, idle: float) -> None:
        cam = self.current
        prog = self.cams.get(cam) if cam is not None else None
        until = prog.until if prog else None
        where = "antes de começar" if cam is None else f"câmera {cam}" + (f", vídeo das {fmt(until)[11:19]}" if until else "")
        log.error("busca %d travou: nada mudou em %d min (%s). Recomeçando o programa para continuar de onde parou.", self.id, idle // 60, where)
        try:
            _remember_stall(self.cfg.data_dir / STALL_FILE, self.id, cam, until)
        except Exception as exc:
            log.warning("não consegui anotar onde travou: %s", exc)
        try:  # onde cada linha de execução estava: é isso que mostra a causa
            if self.cfg.pessoas_server:  # no PC, num arquivo: a janela fica só com o recado
                with open(self.cfg.data_dir / "travou.txt", "w", encoding="utf-8") as fh:
                    faulthandler.dump_traceback(fh, all_threads=True)
            else:  # no Pi, no log do serviço (journalctl -u zoio-pessoas)
                faulthandler.dump_traceback(all_threads=True)
        except Exception:
            pass
        _exit(STALL_EXIT)

    def _skip_stall(self) -> None:
        """Travou duas vezes no mesmo ponto do vídeo: pula um minuto dali para a busca andar."""
        mark = _read_json(self.cfg.data_dir / STALL_FILE)
        cam, until, count = mark.get("camera"), mark.get("until"), mark.get("count")
        if mark.get("scan") != self.id or not isinstance(cam, int) or not isinstance(until, (int, float)) or not isinstance(count, int) or count < 2:
            return
        prog = self.cams.get(cam)
        if prog is None or prog.state in ("pronta", "erro") or (prog.until is not None and prog.until > until + 30):
            return  # já passou desse ponto
        prog.until = until + STALL_SKIP
        prog.errors.append(f"a análise travou duas vezes no vídeo das {fmt(until)[11:19]}: pulei 1 minuto")
        log.warning("busca %d, câmera %d: travou duas vezes no vídeo das %s; pulando 1 minuto", self.id, prog.camera, fmt(until)[11:19])

    async def _run(self) -> None:
        if self.db.update_scan(self.id, guard=True, started_at=self.scan.get("started_at") or time.time(), error=None) is False:
            self.lose()  # (no Pi: tirada dele entre pegar da fila e começar)
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        failed = []
        for cam, prog in self.cams.items():
            if self.cancelled:
                break
            if prog.state in ("pronta", "erro"):
                if prog.state == "erro":
                    failed.append(cam)
                continue
            while True:
                try:
                    await self.camera(cam, prog)
                    # parada no meio: "pronta" faria quem continuar pular o resto desta câmera
                    prog.state = "na fila" if self.handoff else ("cancelada" if self.cancelled else "pronta")
                except Exception as exc:  # uma câmera com problema não derruba a busca
                    if disco.is_full(exc) and not self.cancelled:
                        # o disco encheu no meio: espera liberar e a câmera continua de onde a análise estava
                        log.warning("busca %d, câmera %d: disco cheio (%s)", self.id, cam, exc)
                        disco.rollback(getattr(self.db, "db", None))
                        await self.wait_for_room(full=True)
                        if not self.cancelled:
                            continue
                    reason = self.explain(exc)
                    log.error("busca %d, câmera %d: %s", self.id, cam, reason, exc_info=True)
                    prog.state = "erro"
                    prog.errors.append(reason)
                    failed.append(cam)
                break
            self.write_progress(force=True)
        if self.lost:
            return
        if self.handoff and self.db.scan_control(self.id)[0] == CANCELLING:
            self.handoff = False  # mandaram parar enquanto ela mudava de lugar: para de vez
        if self.handoff:
            state = QUEUED
        else:
            state = CANCELLED if self.cancelled else (FAILED if failed and len(failed) == len(self.cams) else DONE)
        error = erros.by_camera({c: self.cams[c].errors[-1] for c in failed if self.cams[c].errors})
        self.write_progress(force=True)
        if self.lost:
            return
        fields = {"state": state, "finished_at": None if state == QUEUED else time.time(), "error": None if state == QUEUED else error}
        if state == DONE:
            fields["progress"] = 1.0
        if self.db.update_scan(self.id, guard=True, **fields) is False:
            self.lose()
            return
        removed = self.db.prune_videos(self.cfg.pessoas_max_mb * 1024 * 1024)
        if removed:
            log.info("apaguei %d vídeos antigos de buscas para caber no limite", removed)

    async def camera(self, cam: int, prog: CameraProgress) -> None:
        self.current = cam
        prog.state = "listando"
        self.write_progress(force=True)
        start = max(self.begin, prog.until - 10) if prog.until else self.begin
        async with self.connection() as conn:
            # O período inteiro, mesmo retomando: a porcentagem conta todas as gravações.
            # Começa uma hora antes: um arquivo que começou antes do período também conta.
            files = await conn.query_files(cam - 1, fmt(self.begin - 3600), fmt(self.end))
        chosen = []
        for f in files:
            try:
                fb, fe = parse(f["BeginTime"]), parse(f["EndTime"])
            except (KeyError, ValueError):
                continue
            if fe > self.begin and fb < self.end:
                chosen.append((fb, fe, f))
        chosen.sort(key=lambda x: x[0])
        prog.ranges = [(max(fb, self.begin), min(fe, self.end)) for fb, fe, _ in chosen]
        chosen = [c for c in chosen if c[1] > start]
        prog.files = len(chosen)
        prog.bytes = sum(_kb(f) for _, _, f in chosen)
        prog.state = "analisando"
        if not prog.listed:
            prog.base = prog.done  # o que já tinha sido analisado antes de retomar
            prog.listed = True
        if not chosen:
            if not prog.ranges:
                prog.errors.append("nenhuma gravação nesse período")
            return
        analyzer = Analyzer(self.worker.models, self.cfg.video_aspect)
        spool = Spool(self.db.dir / "rolo" / f"{self.id}-{cam}")
        queue: asyncio.Queue[Keyframe | None] = asyncio.Queue(KEYFRAME_QUEUE)
        state = {"cursor": start, "sent": False, "codec": None, "fps": 15}

        async def produce() -> None:
            try:
                await self.download(cam, prog, chosen, spool, queue, state)
            finally:
                await queue.put(None)

        consumer = asyncio.create_task(self.consume(cam, prog, analyzer, spool, queue, state))
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait({consumer, producer}, return_when=asyncio.FIRST_EXCEPTION)
            if consumer.done() and not consumer.cancelled() and consumer.exception() is not None:
                producer.cancel()  # a análise caiu: o download ficaria esperando vaga na fila para sempre
            await asyncio.gather(producer, consumer)
        finally:
            for task in (producer, consumer):
                task.cancel()
            await asyncio.gather(producer, consumer, return_exceptions=True)
            spool.close()
            for k in ("keyframes", "detections", "detect_seconds", "faces", "decode_errors"):
                setattr(self.stats, k, getattr(self.stats, k) + getattr(analyzer.stats, k))

    async def download(self, cam: int, prog: CameraProgress, files, spool: Spool, queue: asyncio.Queue, state: dict) -> None:
        for fb, fe, entry in files:
            if self.cancelled or fb > self.end:
                break
            finished = False
            attempt = 1
            again = False
            while True:
                self.write_progress()  # tentando: não está parado
                if not self.has_room():
                    await self.wait_for_room()
                if self.cancelled:
                    return
                if again:
                    spool.restart()  # o mesmo arquivo de novo, desde o começo
                try:
                    finished = await self.download_file(prog, entry, spool, queue, state)
                    break
                except (dvrip.DVRIPError, OSError, asyncio.TimeoutError, NoSpace) as exc:
                    again = True
                    if isinstance(exc, NoSpace) or disco.is_full(exc):
                        # Sem espaço no meio do arquivo: espera liberar e baixa o mesmo de novo
                        # (o que já foi analisado fica de fora). Não conta como tentativa.
                        await self.wait_for_room(full=not isinstance(exc, NoSpace))
                        continue
                    when = str(entry.get("BeginTime", "?"))[11:16]
                    reason = self.explain(exc)
                    log.warning("busca %d, câmera %d, gravação das %s, tentativa %d: %s (%s: %s)", self.id, cam, when, attempt, reason, exc.__class__.__name__, exc)
                    if attempt == 3:
                        prog.errors.append(f"a gravação das {when} não veio depois de 3 tentativas: {reason}")
                        break
                    await asyncio.sleep(5 * attempt)
                    attempt += 1
            if finished:
                break

    async def download_file(self, prog: CameraProgress, entry: dict, spool: Spool, queue: asyncio.Queue, state: dict) -> bool:
        """Baixa uma gravação. True quando já passou do fim do período (não precisa das próximas)."""
        demux = Demuxer()
        last_key: float | None = None
        since_key = 0
        file_begin, file_end = parse(entry["BeginTime"]), parse(entry["EndTime"])
        async with self.connection() as conn:
            chunks = conn.download(entry["FileName"], entry["BeginTime"], entry["EndTime"], max_chunks=DOWNLOAD_CHUNKS)
            async with contextlib.aclosing(chunks):
                async for chunk in chunks:
                    prog.received += len(chunk)
                    self.downloaded += len(chunk)
                    self.write_progress()  # baixando (de 2 em 2 s): o app vê que não parou
                    if not self.has_room():  # (de 5 em 5 s) o rolo e os vídeos não podem encher o disco
                        raise NoSpace()
                    for fr in demux.frames(chunk):
                        if not fr.key:
                            since_key += 1
                            spool.add(fr, None)
                            continue
                        ts = to_ts(fr.time) if fr.time is not None else None
                        if ts is not None and not file_begin - 3600 <= ts <= file_end + 3600:
                            ts = None  # hora sem sentido para este arquivo: melhor estimar
                        if ts is None:  # quadro I sem hora: conta os quadros desde o último (ou o começo do arquivo)
                            ts = file_begin if last_key is None else last_key + (since_key + 1) / max(fr.fps or state["fps"], 1)
                        last_key, since_key = ts, 0
                        state["fps"] = fr.fps or state["fps"]
                        if fr.codec in ("h264", "hevc"):
                            state["codec"] = fr.codec
                        if ts > self.end + POSTROLL + 2:
                            return True
                        spool.add(fr, ts)
                        fresh = ts > state["cursor"] or (not state["sent"] and ts == state["cursor"])
                        if fresh and self.begin <= ts <= self.end and fr.codec in ("h264", "hevc"):
                            state["cursor"], state["sent"] = ts, True
                            await queue.put(Keyframe(ts, fr.data, fr.codec, fr.fps or state["fps"], fr.width or 0, fr.height or 0, entry))
                        else:  # antes do período (ou já analisado): só o rolo, sem acumular
                            spool.trim(spool.keep, ts - PREROLL - 2)
                    if self.cancelled:
                        return True
        return False

    async def consume(self, cam: int, prog: CameraProgress, analyzer: Analyzer, spool: Spool, queue: asyncio.Queue, state: dict) -> None:
        loop = asyncio.get_running_loop()
        while True:
            kf = await queue.get()
            if kf is None:
                break
            if self.cancelled:
                continue  # esvazia a fila; o download para sozinho
            done = await loop.run_in_executor(self.worker.pool, analyzer.process, kf)
            for tr in done:
                await self.save(cam, prog, tr, spool, state, kf.time)
            prog.until = max(prog.until or kf.time, kf.time)
            spool.keep = analyzer.keep_ranges()
            spool.trim(spool.keep, analyzer.keep_before(kf.time))
            self.write_progress()
        for tr in await loop.run_in_executor(self.worker.pool, analyzer.finish):
            await self.save(cam, prog, tr, spool, state, prog.until or self.end)

    async def save(self, cam: int, prog: CameraProgress, tr: Track, spool: Spool, state: dict, now: float) -> None:
        if not tr.keep():
            return
        if not self.has_room():
            await self.wait_for_room()
        if self.lost or not self.db.still_mine(self.id):
            self.lose()  # (quem continuar acha esta pessoa de novo: não duplica)
            return
        still = tr.is_still()
        stayed = tr.seconds >= self.min_stay and not still
        look = tr.look()
        passage_id = self.db.add_passage(
            self.id, cam,
            begin=fmt(tr.first), end=fmt(tr.last), seconds=round(tr.seconds, 1), sightings=len(tr.sightings),
            score=round(tr.score, 3), stayed=int(tr.seconds >= self.min_stay), still=int(still),
            night=int(tr.night > tr.day), faces=len(tr.faces),
            box=json.dumps([round(float(v), 1) for v in tr.best_box[:4]]) if tr.best_box is not None else None,
            appearance=look.tobytes() if look is not None else None,
            file=json.dumps({k: tr.file.get(k) for k in ("FileName", "BeginTime", "EndTime", "FileLength")}) if tr.file else None,
        )
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self.worker.pool, save_images, tr, self.dir, passage_id)
        if tr.faces:
            self.db.add_faces([(round(f.quality, 3), f.embedding.astype(np.float32).tobytes()) for f in tr.faces], passage_id=passage_id)
        prog.people += 1
        if stayed:
            prog.stayed += 1
            ranges = clip_ranges(tr.first, min(tr.last, now))
            es = self.dir / f"{passage_id}.es"
            try:
                if state["codec"] and spool.extract(ranges, es):
                    await remux(es, self.db.passage_path(passage_id, "video", self.id), state["codec"], state["fps"], self.cfg.video_aspect)
                    self.db.update_passage(passage_id, clip=len(ranges))
            except Exception as exc:
                log.warning("vídeo da passagem %d falhou: %s", passage_id, exc)
            finally:
                es.unlink(missing_ok=True)
        await self.db.passage_ready(passage_id)

    def write_progress(self, force: bool = False) -> None:
        now = time.monotonic()
        self.moved = now
        if self.lost or (not force and now - self.last_write < PROGRESS_EVERY):
            return
        self.last_write = now
        state, runner = self.db.scan_control(self.id)
        if state not in (RUNNING, CANCELLING):  # resolvida no app sem esperar por quem está aqui
            self.lose()
            return
        if state == CANCELLING:
            self.cancelled = True
        elif runner and runner != self.runner and not self.cancelled:
            log.info("busca %d passou para o %s: parando aqui", self.id, runner.upper())
            self.cancelled = self.handoff = True
        total = sum(p.seconds for p in self.cams.values()) or 1.0
        done = sum(min(p.done, p.seconds) for p in self.cams.values())
        elapsed = now - self.started
        progress = max(0.0, min(1.0, done / total))
        # Ritmo só com o que foi analisado desta vez: retomada, a parte de antes não custou nada agora.
        ran = sum(max(0.0, min(p.done, p.seconds) - p.base) for p in self.cams.values())
        rate = ran / elapsed if elapsed > 30 and ran > 0 else None
        detail = {
            "cameras": {str(c): p.public() for c, p in self.cams.items()},
            "speed_mbs": round(self.downloaded / 1e6 / max(elapsed, 1), 2),
            "eta": round((total - done) / rate) if rate else None,
            "eta_text": eta_text((total - done) / rate) if rate else "calculando…",
            "pace": round(rate, 1) if rate else None,  # segundos de vídeo analisados por segundo
            "detect_ms": round(self.stats.detect_seconds / self.stats.detections * 1000) if self.stats.detections else None,
            "space": self.space,
        }
        try:
            wrote = self.db.update_scan(self.id, guard=True, progress=round(progress, 4), detail=detail)
        except Exception as exc:
            if not disco.is_full(exc):
                raise
            disco.rollback(getattr(self.db, "db", None))
            if not self.db_full:  # o banco não grava com o disco cheio: a busca espera, sem cair
                log.warning("busca %d: não consegui gravar o andamento (%s)", self.id, exc)
            self.db_full = True
        else:
            self.db_full = False
            if wrote is False:  # (no Pi) tirada dele entre conferir e gravar
                self.lose()

    @property
    def where(self) -> str:
        return "no disco do PC" if self.cfg.pessoas_server else "no cartão do Pi"

    def has_room(self, force: bool = False) -> bool:
        """A folga livre está lá? Se não, apaga as cópias de gravações do app (cache) para abrir espaço."""
        now = time.monotonic()
        if force or self.space_at is None or now - self.space_at >= SPACE_EVERY:
            self.space_at = now
            self.space_ok = disco.make_room(self.cfg.data_dir, self.cfg.min_free) == 0
        return self.space_ok

    async def wait_for_room(self, full: bool = False) -> None:
        """Abaixo da folga livre: espera liberar espaço (o app avisa), ou até mandarem parar ou
        passar a vez. `full`: uma gravação já falhou por disco cheio (espera pelo menos uma vez)."""
        while not self.cancelled and (full or not self.has_room(force=True)):
            free = disco.free_bytes(self.cfg.data_dir)
            if full:  # (agora pode até parecer que tem espaço: outro programa encheu e liberou)
                log.warning("busca %d: faltou espaço %s ao gravar (agora: %s livres). Esperando para tentar de novo.", self.id, self.where, disco.size_text(free or 0))
            elif self.space is None:
                log.warning("busca %d: %s. Esperando liberar espaço para continuar.", self.id, disco.low_text(free, self.cfg.min_free, self.where))
            full = False
            self.space = {"free": free, "reserve": self.cfg.min_free, "where": "pc" if self.cfg.pessoas_server else "pi"}
            self.write_progress(force=True)  # o app mostra, e o vigia vê que a busca não travou
            await asyncio.sleep(SPACE_WAIT)
        if self.space is not None:
            if not self.cancelled:
                log.info("busca %d: espaço livre de volta, continuando", self.id)
            self.space = None
            self.write_progress(force=True)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _remember_stall(path: Path, scan_id: int, cam: int | None, until: float | None) -> None:
    """Anota onde travou. Duas vezes seguidas no mesmo ponto, quem retomar pula esse trecho."""
    old = _read_json(path)
    same = (
        old.get("scan") == scan_id and old.get("camera") == cam and until is not None
        and isinstance(old.get("until"), (int, float)) and abs(old["until"] - until) <= 30
    )
    count = old["count"] + 1 if same and isinstance(old.get("count"), int) else 1
    path.write_text(json.dumps({"scan": scan_id, "camera": cam, "until": until, "count": count}), encoding="utf-8")


def _forget_stall(path: Path, scan_id: int) -> None:
    if _read_json(path).get("scan") == scan_id:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------- serviço


def missing_models() -> list[str]:
    """Os modelos que não estão instalados (sem carregar nenhum)."""
    return [name for name in (PERSON_MODEL, FACE_MODEL, FACE_ID_MODEL) if find_model(name) is None]


class Worker:
    """Serviço zoio-pessoas: lê as fotos de "Procurar por foto" e, com a análise no Pi
    ligada no app, pega as buscas da fila do Pi (uma por vez). Com ela desligada (o
    padrão), o Pi não analisa vídeo: as buscas vão para o PC de casa."""

    def __init__(self, cfg: Config, models: Models | None = None):
        self.cfg = cfg
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(cfg.data_dir / "zoio.db")
        self.db = Pessoas(self.store, cfg.data_dir)
        self.models = models
        self.own_models = models is None  # carregados aqui: saem da memória quando não servem
        self.used = time.monotonic()  # última vez que os modelos foram usados
        self.load_failed: float | None = None
        self.loading: asyncio.Lock | None = None
        self.error: str | None = None
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="analise")
        self.photo_pool = ThreadPoolExecutor(1, thread_name_prefix="fotos")
        self.current: Scan | None = None
        self.bench: dict = {}

    async def ensure_models(self) -> bool:
        """Carrega os modelos na primeira vez que precisa (uma busca no Pi ou uma foto)."""
        self.used = time.monotonic()
        if self.models is not None:
            return True
        if self.load_failed is not None and time.monotonic() - self.load_failed < LOAD_RETRY:
            return False
        self.loading = self.loading or asyncio.Lock()
        async with self.loading:  # (as fotos e a busca podem pedir ao mesmo tempo)
            if self.models is None:
                try:
                    self.models = await asyncio.get_running_loop().run_in_executor(self.photo_pool, Models, self.cfg.pessoas_threads)
                except Exception as exc:
                    self.load_failed = time.monotonic()
                    self.error = f"não consegui carregar os modelos: {erros.plain(exc)}"
                    log.exception("%s", self.error)
                    return False
                self.load_failed = self.error = None
                log.info("modelos carregados")
        return True

    def maybe_unload(self) -> None:
        """Com a análise no Pi desligada, os modelos só servem para ler fotos: depois de
        MODEL_IDLE sem uso, saem da memória (o Pi 3 tem 1 GB). Voltam na próxima foto."""
        if self.models is None or not self.own_models or self.current is not None:
            return
        if time.monotonic() - self.used < MODEL_IDLE or self.db.pi_enabled():
            return
        self.models = None
        gc.collect()
        log.info("modelos fora da memória (a análise no Pi está desligada)")

    def heartbeat(self) -> None:
        cur = self.current
        missing = list(self.models.missing) if self.models is not None else missing_models()
        self.db.set_worker_status(
            version=__version__,
            ok=self.error is None,
            error=self.error,
            faces=FACE_MODEL not in missing and FACE_ID_MODEL not in missing,
            missing=missing,
            loaded=self.models is not None,
            scan=cur.id if cur else None,
            benchmark=self.bench,
        )

    async def run(self) -> None:
        self.clean_leftovers()
        beat = asyncio.create_task(self._beat())
        photos = asyncio.create_task(self._photos())
        recover = True
        try:
            while True:
                try:
                    if recover:
                        self.db.recover()
                        recover = False
                    scan = self.db.next_scan("pi")  # nenhuma com a análise no Pi desligada (o padrão)
                    if scan is None:
                        self.maybe_unload()
                        await asyncio.sleep(3)
                        continue
                    if not await self.ensure_models():
                        await asyncio.sleep(3)  # (o heartbeat mostra o erro no app; tenta de novo em LOAD_RETRY)
                        continue
                    await self.run_scan(scan)
                except Exception as exc:
                    if not disco.is_full(exc):
                        raise
                    disco.rollback(self.db.db)
                    # Disco cheio até para o banco: em vez de cair e voltar sem parar, espera.
                    log.error("o cartão do Pi encheu (%s). Esperando liberar espaço para continuar.", exc)
                    recover = True  # a busca que estava rodando volta para a fila e continua de onde parou
                    await asyncio.sleep(SPACE_WAIT)
        finally:
            beat.cancel()
            photos.cancel()

    def clean_leftovers(self) -> None:
        """Restos de uma busca que não terminou (o serviço caiu ou o Pi desligou no meio):
        o rolo de vídeo e os recortes pela metade só ocupam espaço."""
        shutil.rmtree(self.db.dir / "rolo", ignore_errors=True)
        for leftover in (self.db.dir / "buscas").glob("*/*.es"):
            leftover.unlink(missing_ok=True)

    async def run_scan(self, scan: dict) -> None:
        if not self.db.claim_scan(scan["id"], "pi"):
            return  # cancelada (ou passada para o PC) entre a fila e aqui
        self.current = Scan(self, scan)
        self.heartbeat()
        log.info("busca %d: câmeras %s, %s a %s", scan["id"], scan["cameras"], scan["begin"], scan["end"])
        try:
            await self.current.run()
        except Exception as exc:
            if disco.is_full(exc):
                raise  # disco cheio: run() espera liberar espaço e a busca continua depois
            reason = self.current.explain(exc)
            log.error("busca %d falhou: %s", scan["id"], reason, exc_info=True)
            self.db.update_scan(scan["id"], guard=True, state=FAILED, error=reason, finished_at=time.time())
        finally:
            self.current = None
            self.heartbeat()

    async def _beat(self) -> None:
        while True:
            try:
                self.heartbeat()
            except Exception as exc:
                log.warning("não consegui marcar o serviço como vivo: %s", exc)
            await asyncio.sleep(HEARTBEAT_EVERY)

    async def _photos(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            pause = 2.0
            try:
                pending = self.db.pending_photos()
                if pending and await self.ensure_models():
                    for photo in pending:
                        await self.process_photo(loop, photo)
            except Exception as exc:
                if disco.is_full(exc):  # não grava o resultado: tenta de novo com calma
                    disco.rollback(self.db.db)
                    log.warning("fotos: disco cheio (%s)", exc)
                    pause = SPACE_WAIT
                else:
                    log.exception("falha ao analisar fotos")
            await asyncio.sleep(pause)

    async def process_photo(self, loop, photo: dict) -> None:
        models = self.models
        if models is None:
            return
        self.used = time.monotonic()
        path = self.db.photo_path(photo["id"])
        try:
            result = await loop.run_in_executor(self.photo_pool, models.photo, path)
        except Exception as exc:
            self.db.set_photo_result(photo["id"], PHOTO_FAILED, error=f"não consegui abrir a foto ({exc.__class__.__name__})")
            return
        look = result["appearance"]
        if result["face"] is not None:
            f = result["face"]
            self.db.set_photo_result(photo["id"], PHOTO_READY, [(round(f.quality, 3), f.embedding.astype(np.float32).tobytes())], look.tobytes() if look is not None else None, result["faces"])
        else:
            msg = None if models.face_ready else "sem o modelo de rostos (sface.onnx); rode o instalador de novo"
            self.db.set_photo_result(photo["id"], PHOTO_NO_FACE, None, look.tobytes() if look is not None else None, 0, msg)


def run_worker(cfg: Config) -> None:
    import fcntl  # só no Pi (Linux); o modo PC (pc.py) não passa por aqui

    # Um serviço só: um segundo devolveria para a fila a busca que o primeiro está fazendo.
    lock_path = cfg.data_dir / "pessoas" / "servico.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Outro serviço de análise já está rodando (veja: systemctl status zoio-pessoas).")

        async def main() -> None:
            worker = Worker(cfg)
            await worker.run()

        asyncio.run(main())


def self_test(cfg: Config) -> int:
    """`zoio pessoas testar`: carrega os modelos e mede a velocidade de cada um neste aparelho."""
    try:
        models = Models(cfg.pessoas_threads)
    except Exception as exc:
        print(f"Modelos: FALHOU ({exc})")
        return 1
    print(f"Modelos ok ({cfg.pessoas_threads} threads). Rostos: {'sim' if models.face_ready else 'não, falta ' + ', '.join(models.missing)}")
    b = benchmark(models)
    print(f"  pessoas: {b['pessoas_ms']:.0f} ms por quadro")
    if "rostos_ms" in b:
        print(f"  rostos: {b['rostos_ms']:.0f} ms para achar, {b['reconhecer_ms']:.0f} ms para reconhecer")
    per_hour = 1800 * 0.4 * b["pessoas_ms"] / 1000 / 60  # ~1800 quadros I por hora, ~40% com movimento
    print(f"  estimativa: ~{per_hour:.0f} min de processamento por hora de gravação movimentada (o download soma)")
    return 0
