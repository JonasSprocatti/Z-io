"""Gravações: busca no DVR, download e conversão para MP4 (sem recodificar).

Downloads são lentos (a rede do DVR entrega perto de 1 MB/s), então cada
pedido vira uma tarefa com progresso, e o resultado fica num cache em disco.
O cache tem limite (ZOIO_CACHE_MAX_MB) e é o primeiro a sair quando falta espaço
no cartão (disco.py): cópias antigas são apagadas para manter a folga livre.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
import time
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path

from . import disco, dvrip
from .config import Config
from .xmstream import Demuxer

log = logging.getLogger(__name__)

CLIP_GUESS = 256 * 1024 * 1024  # tamanho suposto de uma gravação quando o DVR não diz
SPACE_EVERY = 5.0  # baixando: confere o espaço livre a cada tantos segundos


class NoRoom(Exception):
    """Sem a folga livre no cartão: a gravação não é baixada (o cartão encheria)."""


def file_size_bytes(entry: dict) -> int | None:
    """FileLength vem em hexadecimal, em KB."""
    try:
        return int(str(entry.get("FileLength", "")), 16) * 1024
    except ValueError:
        return None


@dataclass
class Job:
    id: str
    camera: int
    filename: str
    begin: str
    end: str
    total: int | None = None
    received: int = 0
    state: str = "na fila"  # na fila, baixando, convertendo, pronto, erro
    error: str | None = None
    created_at: float = field(default_factory=time.time)

    def public(self) -> dict:
        d = asdict(self)
        d["url"] = f"/api/clips/{self.id}/video.mp4" if self.state == "pronto" else None
        return d


class Clips:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.dir = cfg.data_dir / "clips"
        self.dir.mkdir(parents=True, exist_ok=True)
        # Restos de um download que não terminou (o Pi desligou no meio): só ocupam espaço.
        for pattern in ("*.es", "*.part.mp4"):
            for leftover in self.dir.glob(pattern):
                leftover.unlink(missing_ok=True)
        self.jobs: dict[str, Job] = {}
        self._download_slot = asyncio.Semaphore(1)  # um download por vez poupa o DVR e o Wi-Fi
        self._query_slot = asyncio.Semaphore(2)
        self._tasks: set[asyncio.Task] = set()

    def _connection(self) -> dvrip.Connection:
        return dvrip.Connection(self.cfg.dvr_host, self.cfg.dvr_port, self.cfg.dvr_user, self.cfg.dvr_pass)

    async def search(self, camera: int, begin: str, end: str) -> list[dict]:
        async with self._query_slot, self._connection() as conn:
            files = await conn.query_files(camera - 1, begin, end)
        return [
            {
                "camera": camera,
                "file": f["FileName"],
                "begin": f["BeginTime"],
                "end": f["EndTime"],
                "size": file_size_bytes(f),
                # arquivos de alarme/movimento costumam ter [M] ou _M no nome
                "motion": any(tag in f["FileName"] for tag in ("[M]", "_M", "[A]")),
            }
            for f in files
        ]

    def path(self, job_id: str) -> Path:
        return self.dir / f"{job_id}.mp4"

    def request(self, camera: int, filename: str, begin: str, end: str, size: int | None) -> Job:
        job_id = hashlib.sha1(f"{camera}|{filename}|{begin}|{end}".encode()).hexdigest()[:16]
        job = self.jobs.get(job_id)
        # (pronto, mas o arquivo saiu do cache para abrir espaço: baixa de novo)
        if job and job.state != "erro" and (job.state != "pronto" or self.path(job_id).exists()):
            return job
        job = Job(job_id, camera, filename, begin, end, total=size)
        self.jobs[job_id] = job
        if self.path(job_id).exists():
            job.state = "pronto"
            self.path(job_id).touch()
        else:
            task = asyncio.create_task(self._run(job))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return job

    async def _run(self, job: Job) -> None:
        raw = self.dir / f"{job.id}.es"
        out = self.path(job.id)
        try:
            async with self._download_slot:
                # O vídeo cru e o MP4 chegam a existir juntos: precisa do dobro, além da folga.
                self.room(2 * (job.total or CLIP_GUESS))
                job.state = "baixando"
                demux = Demuxer()
                checked = time.monotonic()
                with raw.open("wb") as f:
                    async with self._connection() as conn:
                        async for chunk in conn.download(job.filename, job.begin, job.end):
                            job.received += len(chunk)
                            f.write(demux.feed(chunk))
                            if time.monotonic() - checked >= SPACE_EVERY:  # outra coisa pode estar enchendo o cartão
                                checked = time.monotonic()
                                self.room(0)
                info = demux.info
                if info.video_frames == 0:
                    raise RuntimeError("o DVR não enviou vídeo para esse trecho")
                job.state = "convertendo"
                self.room(raw.stat().st_size)  # o MP4 tem o tamanho do vídeo cru
                await remux(raw, out, info.codec or "hevc", info.fps or 15, self.cfg.video_aspect)
                job.state = "pronto"
                self.prune(keep=job.id)
        except Exception as exc:
            text = str(exc) or exc.__class__.__name__
            if disco.is_full(exc):
                text = f"o cartão do Pi encheu ({disco.size_text(disco.free_bytes(self.dir) or 0)} livres). Libere espaço no Pi e tente de novo."
            log.warning("falha no clipe %s: %s", job.filename, text)
            job.state, job.error = "erro", text
            out.unlink(missing_ok=True)
        finally:
            raw.unlink(missing_ok=True)

    def room(self, need: int) -> None:
        """Garante a folga livre mais `need` bytes, apagando cópias antigas; se não der, NoRoom."""
        reserve = self.cfg.min_free
        missing = disco.make_room(self.cfg.data_dir, reserve + need)
        self.forget_missing()
        if missing:
            free = disco.free_bytes(self.dir) or 0
            text = f"pouco espaço no cartão do Pi: {disco.size_text(free)} livres"
            if need:
                text += f", esta gravação precisa de uns {disco.size_text(need)}"
            raise NoRoom(f"{text} e o Zóio deixa pelo menos {disco.size_text(reserve)} sobrando. Libere espaço no Pi e tente de novo.")

    def prune(self, keep: str | None = None) -> None:
        """Mantém o cache no limite (ZOIO_CACHE_MAX_MB) e a folga livre no cartão, apagando as
        cópias mais antigas. `keep`: a que acabou de ficar pronta (alguém vai assistir)."""
        files = disco.cached_clips(self.cfg.data_dir)
        total = sum(size for _, size, _ in files)
        limit = self.cfg.cache_max_mb * 1024 * 1024
        for _, size, victim in files:
            if total <= limit:
                break
            if victim.stem == keep:
                continue
            victim.unlink(missing_ok=True)
            total -= size
        disco.make_room(self.cfg.data_dir, self.cfg.min_free, keep={f"{keep}.mp4"} if keep else frozenset())
        self.forget_missing()

    def forget_missing(self) -> None:
        """Esquece as cópias prontas que saíram do cache (aqui ou pelo serviço de pessoas)."""
        for job_id, job in list(self.jobs.items()):
            if job.state == "pronto" and not self.path(job_id).exists():
                del self.jobs[job_id]


async def remux(src: Path, dst: Path, codec: str, fps: int, aspect: str | None = None) -> None:
    if shutil.which("ffmpeg") is None:  # PC com Windows, em geral: o PyAV faz o mesmo
        await asyncio.get_running_loop().run_in_executor(None, remux_av, src, dst, codec, fps, aspect)
        return
    fmt = "hevc" if codec == "hevc" else "h264"
    tmp = dst.with_suffix(".part.mp4")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-fflags", "+genpts", "-r", str(fps), "-f", fmt, "-i", str(src), "-c", "copy"]
    if fmt == "hevc":
        cmd += ["-tag:v", "hvc1"]  # exigido pelo Safari/iOS para tocar H.265
    if aspect:
        cmd += ["-aspect", aspect]  # só marca no MP4 como mostrar; o VLC e o celular respeitam
    cmd += ["-movflags", "+faststart", str(tmp)]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg falhou: {err.decode(errors='replace')[-300:]}")
    tmp.replace(dst)


def remux_av(src: Path, dst: Path, codec: str, fps: int, aspect: str | None = None) -> None:
    """O mesmo que o `ffmpeg -c copy` acima, com o PyAV (já instalado para a busca de pessoas).

    O vídeo cru do DVR não tem horário nos quadros: cada um vale 1/fps, como o
    `-r` faz no ffmpeg (o DVR não usa quadros B, então a ordem já é a de exibir)."""
    import av  # só a busca de pessoas instala o PyAV

    fmt = "hevc" if codec == "hevc" else "h264"
    tmp = dst.with_suffix(".part.mp4")
    tb = Fraction(1, max(int(fps), 1))
    n = 0
    try:
        with av.open(str(src), format=fmt) as inp:
            ins = inp.streams.video[0]
            with av.open(str(tmp), "w", format="mp4", options={"movflags": "+faststart"}) as out:
                outs = out.add_stream_from_template(ins)
                outs.time_base = tb
                if fmt == "hevc":
                    outs.codec_tag = "hvc1"  # exigido pelo Safari/iOS para tocar H.265
                width, height = ins.codec_context.width, ins.codec_context.height
                if aspect and width and height:
                    w, h = (int(x) for x in aspect.split(":"))
                    sar = Fraction(w * height, h * width)
                    outs.sample_aspect_ratio = sar
                    outs.codec_context.sample_aspect_ratio = sar
                for packet in inp.demux(ins):
                    if not packet.size:
                        continue
                    packet.stream = outs
                    packet.time_base = tb
                    packet.pts = packet.dts = n
                    packet.duration = 1
                    out.mux(packet)
                    n += 1
        if not n:
            raise RuntimeError("nenhum quadro de vídeo para gravar")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
