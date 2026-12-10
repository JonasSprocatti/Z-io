"""Espaço livre no cartão do Pi (no modo PC, no disco do PC).

Com o cartão cheio nada funciona direito: o banco não grava, a busca de pessoas para
no meio e nem a atualização (`git pull`) consegue rodar. Por isso o Zóio deixa sempre
uma folga livre (ZOIO_MIN_FREE_MB, 1000 MB por padrão):

- antes de baixar ou gravar vídeo, confere o espaço livre;
- se faltar, apaga as cópias de gravações abertas no app, das mais antigas para as
  mais novas (são só um cache: o app baixa de novo do DVR se alguém abrir outra vez);
- se ainda faltar, a busca de pessoas espera (e o app avisa) e o app não abre
  gravação nova. O resultado das buscas o Zóio não apaga por falta de espaço: isso
  fica para quem usa (apagar buscas antigas na aba Pessoas).
"""

from __future__ import annotations

import errno
import logging
import shutil
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)

MB = 1024 * 1024
FULL_ERRNOS = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
CLIPS_DIR = "clips"  # cópias das gravações abertas no app (clips.py)


def _existing(path: Path) -> Path:
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def free_bytes(path: Path) -> int | None:
    """Espaço livre no disco de `path` (o que um usuário comum pode usar). None: não deu para ver."""
    try:
        return shutil.disk_usage(_existing(path)).free
    except OSError:
        return None


def status(path: Path, reserve: int) -> dict:
    """Para o app: livre, total, a folga que o Zóio deixa e se está abaixo dela."""
    try:
        usage = shutil.disk_usage(_existing(path))
    except OSError:
        return {"free": None, "total": None, "reserve": reserve, "low": False}
    return {"free": usage.free, "total": usage.total, "reserve": reserve, "low": usage.free < reserve}


def rollback(conn) -> None:
    """Depois de um erro de disco cheio no banco, fecha a transação que pode ter ficado
    aberta: senão os próximos pedidos continuam dentro dela (e veem dados velhos)."""
    if conn is None:
        return
    try:
        conn.rollback()
    except Exception:
        pass


def is_full(exc: BaseException) -> bool:
    """Erro de disco cheio, ao gravar um arquivo ou no banco."""
    if isinstance(exc, OSError):
        return exc.errno in FULL_ERRNOS
    if isinstance(exc, sqlite3.OperationalError):
        return "full" in str(exc).lower()  # "database or disk is full"
    return False


def size_text(n: float) -> str:
    """Como o app mostra: 640 MB, 1,2 GB, 15 GB."""
    if n >= 1e9:
        text = f"{n / 1e9:.0f}" if n >= 1e10 else f"{n / 1e9:.1f}".removesuffix(".0")
        return f"{text.replace('.', ',')} GB"
    return f"{max(0, round(n / 1e6))} MB"


def low_text(free: int | None, reserve: int, where: str = "no cartão do Pi") -> str:
    left = f"{size_text(free)} livres" if free is not None else "quase nada livre"
    return f"pouco espaço {where}: {left}, e o Zóio deixa pelo menos {size_text(reserve)} sobrando"


def cached_clips(data_dir: Path) -> list[tuple[float, int, Path]]:
    """Cópias prontas das gravações abertas no app, da mais antiga para a mais nova
    (a que está sendo baixada ou convertida agora não entra)."""
    out = []
    try:
        found = list((Path(data_dir) / CLIPS_DIR).glob("*.mp4"))
    except OSError:
        return []
    for p in found:
        if p.name.endswith(".part.mp4"):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        out.append((st.st_mtime, st.st_size, p))
    out.sort()
    return out


def make_room(data_dir: Path, want: int, keep: frozenset[str] | set[str] = frozenset()) -> int:
    """Apaga cópias de gravações do app, das mais antigas para as mais novas, até ficarem
    `want` bytes livres. Devolve quanto ainda falta (0: tem espaço). `keep`: nomes de
    arquivo que ficam (a gravação que alguém acabou de abrir)."""
    free = free_bytes(data_dir)
    if free is None or free >= want:
        return 0
    removed = 0
    for _, _, path in cached_clips(data_dir):
        if path.name in keep:
            continue
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.warning("não consegui apagar %s: %s", path.name, exc)
            continue
        removed += 1
        free = free_bytes(data_dir)
        if free is None or free >= want:
            break
    if removed:
        log.info("pouco espaço livre: apaguei %d cópia(s) de gravações do app (o app baixa de novo se precisar)", removed)
    return 0 if free is None else max(0, want - free)
