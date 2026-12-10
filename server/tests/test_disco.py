"""Espaço livre no cartão: o Zóio guarda uma folga e não deixa o cartão encher."""

import asyncio
import errno
import os
import sqlite3
import time
from collections import namedtuple
from pathlib import Path

from fake_dvr import FakeDVR, wrap_annexb

from zoio import disco
from zoio.clips import Clips

Usage = namedtuple("Usage", "total used free")
GB = 10**9


def fake_disk(monkeypatch, root: Path, free_without_files: int, total: int = 16 * GB):
    """Disco de mentira: o espaço livre é um valor fixo menos o que existe em `root` (apagar libera)."""

    def usage(path):
        used = sum(p.stat().st_size for p in Path(root).rglob("*") if p.is_file())
        free = free_without_files - used
        return Usage(total, total - free, free)

    monkeypatch.setattr(disco.shutil, "disk_usage", usage)


def put(path: Path, size: int, age: float = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    when = time.time() - age
    os.utime(path, (when, when))
    return path


def test_make_room_deletes_the_oldest_copies_of_recordings_first(tmp_path, monkeypatch):
    clips = tmp_path / "clips"
    old = put(clips / "a.mp4", 100, age=300)
    new = put(clips / "b.mp4", 100, age=100)
    converting = put(clips / "c.part.mp4", 100, age=500)  # sendo convertida agora: não sai
    raw = put(clips / "d.es", 100, age=500)
    result = put(tmp_path / "pessoas" / "buscas" / "1" / "5.mp4", 100, age=900)  # resultado de busca: nunca sai
    fake_disk(monkeypatch, tmp_path, 1000)  # 500 em uso: 500 livres
    assert disco.make_room(tmp_path, 400) == 0  # já tem
    assert old.exists()
    assert disco.make_room(tmp_path, 650) == 0  # a mais antiga não bastou: foi a seguinte também
    assert not old.exists() and not new.exists()
    assert converting.exists() and raw.exists() and result.exists()
    assert disco.make_room(tmp_path, 900) == 200  # nada mais para apagar: diz quanto falta


def test_make_room_keeps_the_recording_just_opened(tmp_path, monkeypatch):
    keep = put(tmp_path / "clips" / "a.mp4", 100, age=300)
    other = put(tmp_path / "clips" / "b.mp4", 100, age=100)
    fake_disk(monkeypatch, tmp_path, 250)  # 50 livres
    assert disco.make_room(tmp_path, 200, keep={"a.mp4"}) == 50
    assert keep.exists() and not other.exists()


def test_disk_status_and_texts(tmp_path, monkeypatch):
    fake_disk(monkeypatch, tmp_path, 640 * 10**6)
    reserve = 1000 * disco.MB
    assert disco.status(tmp_path, reserve) == {"free": 640 * 10**6, "total": 16 * GB, "reserve": reserve, "low": True}
    assert disco.free_bytes(tmp_path / "ainda" / "nao" / "existe") == 640 * 10**6  # mede no que já existe
    assert [disco.size_text(n) for n in (640e6, reserve, 1.3e9, 15.4e9)] == ["640 MB", "1 GB", "1,3 GB", "15 GB"]
    assert disco.low_text(640 * 10**6, reserve) == "pouco espaço no cartão do Pi: 640 MB livres, e o Zóio deixa pelo menos 1 GB sobrando"


def test_what_counts_as_disk_full():
    assert disco.is_full(OSError(errno.ENOSPC, "No space left on device"))
    assert disco.is_full(sqlite3.OperationalError("database or disk is full"))
    assert not disco.is_full(OSError(errno.EACCES, "Permission denied"))
    assert not disco.is_full(sqlite3.OperationalError("database is locked"))
    assert not disco.is_full(ValueError("full"))


async def finished(job):
    for _ in range(200):
        if job.state in ("pronto", "erro"):
            return job
        await asyncio.sleep(0.05)
    raise AssertionError(f"o download não terminou: {job}")


async def test_opening_a_recording_keeps_the_free_space(make_cfg, hevc_es, monkeypatch):
    rec = wrap_annexb(hevc_es)
    size = len(hevc_es)
    args = ("/idea0/x.h264", "2026-10-26 12:00:00", "2026-10-26 12:00:02", size)
    dvr = await FakeDVR(recording=rec).start()
    try:
        cfg = make_cfg(dvr.port, min_free_mb=1)
        clips = Clips(cfg)
        reserve = cfg.min_free

        # Pouco espaço e nada no cache para apagar: não baixa (o cartão encheria) e explica.
        fake_disk(monkeypatch, cfg.data_dir, reserve + size)
        job = await finished(clips.request(1, *args))
        assert job.state == "erro"
        assert "pouco espaço no cartão do Pi" in job.error and "esta gravação precisa" in job.error
        assert not list(clips.dir.iterdir())

        # Com cópias antigas no cache, as antigas saem para a nova caber.
        old = put(clips.dir / f"{'0' * 16}.mp4", 300_000, age=600)
        fake_disk(monkeypatch, cfg.data_dir, reserve + 2 * size + 100_000)
        job = await finished(clips.request(1, *args))
        assert job.state == "pronto", job.error
        assert clips.path(job.id).stat().st_size > 0 and not old.exists()

        # A cópia saiu do cache (para abrir espaço) depois de pronta: pedir de novo baixa de novo.
        clips.path(job.id).unlink()
        again = clips.request(1, *args)
        assert again is not job
        assert (await finished(again)).state == "pronto"
    finally:
        await dvr.stop()


def test_leftovers_of_an_interrupted_download_are_removed(make_cfg):
    cfg = make_cfg(1)
    folder = cfg.data_dir / "clips"
    ready = put(folder / f"{'a' * 16}.mp4", 10)
    raw = put(folder / f"{'b' * 16}.es", 10)
    half = put(folder / f"{'c' * 16}.part.mp4", 10)
    Clips(cfg)
    assert ready.exists() and not raw.exists() and not half.exists()
