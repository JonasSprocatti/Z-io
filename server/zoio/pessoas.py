"""Pessoas nas gravações: banco das buscas, das passagens e das pessoas procuradas por foto.

Uma "busca" analisa um período de algumas câmeras (o trabalho pesado fica no
serviço zoio-pessoas, em analise.py). Cada pessoa vista vira uma "passagem":
de quando a quando ficou na imagem, a melhor foto e, se deu para ver o rosto,
os vetores do rosto (SFace). Quem ficou pelo menos `min_stay` segundos é uma
passagem em que a pessoa "ficou" (parou na frente), e ganha um vídeo curto.

As "procuradas" são pessoas que o administrador mandou por foto. A comparação
(rosto com rosto, roupa com roupa) é feita na hora da consulta, com o numpy
se ele estiver instalado.

Este módulo não carrega modelos: o servidor usa só ele.
"""

from __future__ import annotations

import json
import math
import secrets
import shutil
import time
from array import array
from datetime import datetime
from pathlib import Path

from . import erros
from .store import Store

DVR_TIME = "%Y-%m-%d %H:%M:%S"

QUEUED, RUNNING, CANCELLING, DONE, CANCELLED, FAILED = "na fila", "rodando", "cancelando", "pronta", "cancelada", "erro"
PHOTO_PENDING, PHOTO_READY, PHOTO_NO_FACE, PHOTO_FAILED = "pendente", "pronta", "sem rosto", "erro"

FACE_SURE = 0.45  # cosseno do SFace: daqui para cima, quase certeza
FACE_MATCH = 0.363  # limiar da OpenCV para "mesma pessoa"
FACE_MAYBE = 0.30  # abaixo do limiar, mas vale olhar (câmera de longe erra para menos)
CLOTHES_MATCH = 0.88  # roupa parecida (histograma de cores)
MAX_WINDOW_HOURS = 48
WORKER_KEY = "pessoas_worker"
PC_KEY = "pessoas_pc"
PC_STALE = 90  # sem notícia do PC por mais que isso (s): ele está desligado ou fechou o programa
STUCK_AFTER = 180  # segundos sem avançar: o app e o `zoio pessoas estado` avisam que parece parada
RUNNERS = ("pi", "pc")  # onde a busca é processada
PI_KEY = "pessoas_pi"  # "1": o Pi também analisa buscas; "0": todas vão para o PC de casa
PI_DEFAULT = False  # o Pi 3 leva horas por busca: por padrão, só o PC analisa (o Pi guarda o resultado)
ASK_LIMIT = 120  # mandou parar ou mudar de lugar e quem está com a busca não confirmou em tanto tempo (s): resolve sem ele
LEASE_HEADER = "X-Zoio-Lease"  # o "contrato" do PC com a busca que ele pegou (veja pc_take)
IMAGE_KINDS = ("recorte", "quadro", "rosto")

SCHEMA = """
CREATE TABLE IF NOT EXISTS buscas (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    cameras TEXT NOT NULL,
    begin TEXT NOT NULL,
    end TEXT NOT NULL,
    min_stay INTEGER NOT NULL,
    state TEXT NOT NULL,
    progress REAL NOT NULL DEFAULT 0,
    detail TEXT,
    error TEXT,
    started_at REAL,
    finished_at REAL,
    requested_by TEXT,
    runner TEXT NOT NULL DEFAULT 'pi',
    lease TEXT,
    moved_at REAL,
    asked_at REAL
);
CREATE TABLE IF NOT EXISTS passagens (
    id INTEGER PRIMARY KEY,
    busca_id INTEGER NOT NULL,
    camera INTEGER NOT NULL,
    begin TEXT NOT NULL,
    end TEXT NOT NULL,
    seconds REAL NOT NULL,
    sightings INTEGER NOT NULL,
    score REAL NOT NULL,
    stayed INTEGER NOT NULL,
    still INTEGER NOT NULL DEFAULT 0,
    night INTEGER NOT NULL DEFAULT 0,
    faces INTEGER NOT NULL DEFAULT 0,
    clip INTEGER NOT NULL DEFAULT 0,
    box TEXT,
    appearance BLOB,
    file TEXT
);
CREATE INDEX IF NOT EXISTS passagens_busca ON passagens(busca_id, begin);
CREATE TABLE IF NOT EXISTS rostos (
    id INTEGER PRIMARY KEY,
    passagem_id INTEGER,
    foto_id INTEGER,
    quality REAL NOT NULL,
    embedding BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS rostos_passagem ON rostos(passagem_id);
CREATE INDEX IF NOT EXISTS rostos_foto ON rostos(foto_id);
CREATE TABLE IF NOT EXISTS procuradas (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fotos (
    id INTEGER PRIMARY KEY,
    procurada_id INTEGER NOT NULL,
    created_at REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'foto',
    state TEXT NOT NULL,
    faces INTEGER NOT NULL DEFAULT 0,
    appearance BLOB,
    error TEXT
);
CREATE INDEX IF NOT EXISTS fotos_procurada ON fotos(procurada_id);
"""


class PessoasError(Exception):
    pass


def parse_time(value) -> datetime:
    """Aceita 'AAAA-MM-DD HH:MM[:SS]' ou o formato do <input type=datetime-local>."""
    raw = str(value or "").strip().replace("T", " ")
    for fmt in (DVR_TIME, "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            pass
    raise PessoasError(f"horário inválido: {value!r} (use AAAA-MM-DD HH:MM)")


def vector(blob: bytes | None) -> array | None:
    if not blob:
        return None
    v = array("f")
    v.frombytes(blob)
    return v


def _scores(queries: list[array], rows: list[tuple[int, bytes]]) -> dict[int, float]:
    """Maior produto escalar de cada linha com qualquer uma das consultas (vetores já normalizados)."""
    if not queries or not rows:
        return {}
    try:
        import numpy as np
    except ImportError:  # sem numpy (testes mínimos): mais lento, mesmo resultado
        best: dict[int, float] = {}
        for key, blob in rows:
            v = vector(blob)
            s = max(sum(a * b for a, b in zip(q, v)) for q in queries)
            best[key] = max(best.get(key, -1.0), s)
        return best
    q = np.stack([np.frombuffer(bytes(x), np.float32) for x in queries])
    keys = np.array([k for k, _ in rows])
    m = np.frombuffer(b"".join(b for _, b in rows), np.float32).reshape(len(rows), -1)
    if m.shape[1] != q.shape[1]:
        return {}
    s = (m @ q.T).max(axis=1)
    best = {}
    for k, v in zip(keys.tolist(), s.tolist()):
        if v > best.get(k, -1.0):
            best[k] = v
    return best


def face_label(score: float) -> str:
    if score >= FACE_SURE:
        return "muito parecido"
    if score >= FACE_MATCH:
        return "parecido"
    return "talvez"


class Pessoas:
    def __init__(self, store: Store, data_dir: Path):
        self.store = store
        self.db = store.db
        self.db.executescript(SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(buscas)")}
        if "runner" not in cols:  # banco da 0.7.0
            self.db.execute("ALTER TABLE buscas ADD COLUMN runner TEXT NOT NULL DEFAULT 'pi'")
        if "lease" not in cols:
            self.db.execute("ALTER TABLE buscas ADD COLUMN lease TEXT")
        if "moved_at" not in cols:  # banco da 0.8.0
            self.db.execute("ALTER TABLE buscas ADD COLUMN moved_at REAL")
        if "asked_at" not in cols:  # banco da 0.8.2: hora em que mandaram parar ou mudar de lugar
            self.db.execute("ALTER TABLE buscas ADD COLUMN asked_at REAL")
            # uma busca que já estava "parando" conta daqui: se ninguém confirmar, para sozinha
            self.db.execute("UPDATE buscas SET asked_at = ? WHERE state = ?", (time.time(), CANCELLING))
        self.db.commit()
        self.dir = Path(data_dir) / "pessoas"

    # ---------------------------------------------------------------- buscas

    def create_scan(self, cameras: list[int], begin, end, min_stay: int = 15, by: str | None = None, runner: str | None = None) -> dict:
        b, e = parse_time(begin), parse_time(end)
        if e <= b:
            raise PessoasError("o fim precisa ser depois do começo")
        if (e - b).total_seconds() > MAX_WINDOW_HOURS * 3600:
            raise PessoasError(f"período longo demais (máximo {MAX_WINDOW_HOURS} horas por busca)")
        cams = sorted({int(c) for c in cameras})
        if not cams:
            raise PessoasError("escolha pelo menos uma câmera")
        min_stay = int(min_stay)
        if not 3 <= min_stay <= 3600:
            raise PessoasError("tempo mínimo entre 3 s e 1 h")
        runner = runner or self.default_runner()
        if runner not in RUNNERS:
            raise PessoasError("escolha onde processar: pi ou pc")
        if runner == "pi" and not self.pi_enabled():
            runner = "pc"  # a análise no Pi está desligada: quem pediu "pi" (um app antigo) vai para o PC
        cur = self.db.execute(
            "INSERT INTO buscas(created_at, cameras, begin, end, min_stay, state, requested_by, runner) VALUES (?,?,?,?,?,?,?,?)",
            (time.time(), ",".join(map(str, cams)), b.strftime(DVR_TIME), e.strftime(DVR_TIME), min_stay, QUEUED, by, runner),
        )
        self.db.commit()
        return self.scan(cur.lastrowid)

    def _scan_row(self, row) -> dict:
        d = dict(row)
        d.pop("lease", None)  # só o PC que está com a busca conhece
        d["cameras"] = [int(c) for c in d["cameras"].split(",") if c]
        d["detail"] = json.loads(d["detail"]) if d.get("detail") else {}
        d["error"] = erros.readable(d.get("error"))  # (buscas de versões antigas: texto cru do Python)
        # Há quantos segundos a busca não avança (relógio do Pi): o app mostra, para saber se travou.
        moved = d.get("moved_at")
        d["idle"] = round(max(0.0, time.time() - moved)) if moved and d["state"] in (RUNNING, CANCELLING) else None
        return d

    def scan(self, scan_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM buscas WHERE id = ?", (scan_id,)).fetchone()
        if row is None:
            return None
        d = self._scan_row(row)
        d.update(self.scan_counts(scan_id))
        return d

    def scans(self, limit: int = 30) -> list[dict]:
        rows = self.db.execute("SELECT * FROM buscas ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = self._scan_row(r)
            d.update(self.scan_counts(d["id"]))
            out.append(d)
        return out

    def scan_counts(self, scan_id: int) -> dict:
        row = self.db.execute(
            "SELECT COUNT(*) AS total, SUM(stayed AND NOT still) AS stayed, SUM(faces > 0) AS with_face FROM passagens WHERE busca_id = ?",
            (scan_id,),
        ).fetchone()
        return {"total": row["total"] or 0, "stayed": row["stayed"] or 0, "with_face": row["with_face"] or 0}

    def next_scan(self, runner: str = "pi") -> dict | None:
        if runner == "pi":
            self.release_stale()
            if not self.pi_enabled():
                return None
        row = self.db.execute("SELECT id FROM buscas WHERE state = ? AND runner = ? ORDER BY id LIMIT 1", (QUEUED, runner)).fetchone()
        return self.scan(row["id"]) if row else None

    def claim_scan(self, scan_id: int, runner: str = "pi") -> bool:
        """Quem processa pega a busca da fila. Falha se ela foi cancelada ou mudou de lugar nesse meio-tempo."""
        cur = self.db.execute(
            "UPDATE buscas SET state = ?, moved_at = ?, asked_at = NULL WHERE id = ? AND state = ? AND runner = ?",
            (RUNNING, time.time(), scan_id, QUEUED, runner),
        )
        self.db.commit()
        return cur.rowcount == 1

    def scan_control(self, scan_id: int) -> tuple[str | None, str | None]:
        """Estado e lugar da busca: quem processa confere isto para parar ou passar a vez."""
        row = self.db.execute("SELECT state, runner FROM buscas WHERE id = ?", (scan_id,)).fetchone()
        return (row["state"], row["runner"]) if row else (None, None)

    def move_scan(self, scan_id: int, runner: str) -> dict:
        """Muda onde a busca é processada. Rodando, quem está com ela termina o trecho
        atual e devolve para a fila; o outro continua de onde parou."""
        if runner not in RUNNERS:
            raise PessoasError("escolha onde processar: pi ou pc")
        if runner == "pi" and not self.pi_enabled():
            raise PessoasError("a análise no Pi está desligada. Para usar o Pi, ligue em Pessoas › Onde analisar.")
        scan = self.scan(scan_id)
        if scan is None:
            raise PessoasError("busca não encontrada")
        if scan["state"] not in (QUEUED, RUNNING):
            raise PessoasError("essa busca já terminou")
        if scan["state"] == QUEUED:
            self.db.execute("UPDATE buscas SET runner = ? WHERE id = ? AND state = ?", (runner, scan_id, QUEUED))
        else:
            holder = self.holder(scan_id)
            if runner == holder:  # voltou para quem está com ela antes de ele devolver: nada a esperar
                self.db.execute("UPDATE buscas SET runner = ?, asked_at = NULL WHERE id = ? AND state = ?", (runner, scan_id, RUNNING))
            elif not self.holder_online(holder):
                # quem estava com ela sumiu: ninguém vai devolver a busca, então ela volta direto para a fila
                self.db.execute("UPDATE buscas SET runner = ?, state = ?, lease = NULL, asked_at = NULL WHERE id = ? AND state = ?", (runner, QUEUED, scan_id, RUNNING))
            else:  # quem está com ela para no quadro seguinte e devolve (ou o Pi resolve em ASK_LIMIT)
                self.db.execute("UPDATE buscas SET runner = ?, asked_at = ? WHERE id = ? AND state = ?", (runner, time.time(), scan_id, RUNNING))
        self.db.commit()
        return self.scan(scan_id)

    def holder(self, scan_id: int) -> str:
        """Quem está com a busca rodando agora: o PC (tem contrato) ou o Pi (sem contrato)."""
        return "pc" if self.scan_lease(scan_id) else "pi"

    def holder_online(self, holder: str) -> bool:
        return (self.pc_status() if holder == "pc" else self.worker_status())["online"]

    def update_scan(self, scan_id: int, guard: bool = False, **fields) -> bool:
        """Grava campos da busca. `guard`: só se ela ainda está com o Pi (rodando ou parando,
        sem contrato do PC). É o que o serviço do Pi usa: se a busca foi tirada dele (o app
        parou por ele, ou ela foi para o PC), ele não escreve mais nada nela. Devolve se gravou."""
        if "detail" in fields and not isinstance(fields["detail"], (str, type(None))):
            fields["detail"] = json.dumps(fields["detail"], ensure_ascii=False)
        if "progress" in fields or "detail" in fields:
            fields["moved_at"] = time.time()  # quem analisa só escreve o andamento quando algo mudou
        if "state" in fields:
            fields["asked_at"] = None  # parou, terminou ou voltou para a fila: o pedido foi atendido
        allowed = {"state", "progress", "detail", "error", "started_at", "finished_at", "moved_at", "asked_at"}
        if set(fields) - allowed:
            raise ValueError(f"campos inválidos: {set(fields) - allowed}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        where, extra = ("id = ? AND state IN (?, ?) AND lease IS NULL", (RUNNING, CANCELLING)) if guard else ("id = ?", ())
        cur = self.db.execute(f"UPDATE buscas SET {sets} WHERE {where}", (*fields.values(), scan_id, *extra))
        self.db.commit()
        return cur.rowcount > 0

    def still_mine(self, scan_id: int) -> bool:
        """(Para o serviço do Pi.) A busca ainda está com ele: rodando ou parando, sem contrato do PC."""
        row = self.db.execute("SELECT 1 FROM buscas WHERE id = ? AND state IN (?, ?) AND lease IS NULL", (scan_id, RUNNING, CANCELLING)).fetchone()
        return row is not None

    def scan_state(self, scan_id: int) -> str | None:
        row = self.db.execute("SELECT state FROM buscas WHERE id = ?", (scan_id,)).fetchone()
        return row["state"] if row else None

    def cancel_scan(self, scan_id: int) -> dict:
        scan = self.scan(scan_id)
        if scan is None:
            raise PessoasError("busca não encontrada")
        # Condicional no próprio UPDATE: o serviço pode pegar a busca da fila ao mesmo tempo.
        now = time.time()
        cur = self.db.execute("UPDATE buscas SET state = ?, finished_at = ? WHERE id = ? AND state = ?", (CANCELLED, now, scan_id, QUEUED))
        if not cur.rowcount:
            if not self.holder_online(self.holder(scan_id)):  # quem está com ela não está lá para parar
                self.db.execute("UPDATE buscas SET state = ?, finished_at = ?, lease = NULL, asked_at = NULL WHERE id = ? AND state IN (?, ?)", (CANCELLED, now, scan_id, RUNNING, CANCELLING))
            else:  # para no quadro seguinte; se não confirmar em ASK_LIMIT, para sem ele (release_stale)
                self.db.execute("UPDATE buscas SET state = ?, asked_at = ? WHERE id = ? AND state = ?", (CANCELLING, now, scan_id, RUNNING))
        self.db.commit()
        return self.scan(scan_id)

    def delete_scan(self, scan_id: int) -> None:
        state = self.scan_state(scan_id)
        if state is None:
            raise PessoasError("busca não encontrada")
        if state in (RUNNING, CANCELLING):
            raise PessoasError("pare a busca antes de apagar")
        # (uma busca do PC com o PC desligado já vira "cancelada" ao parar: veja cancel_scan)
        # Os arquivos saem antes: com o cartão cheio, é isso que libera espaço para o banco gravar.
        shutil.rmtree(self.scan_dir(scan_id), ignore_errors=True)
        self.db.execute("DELETE FROM rostos WHERE passagem_id IN (SELECT id FROM passagens WHERE busca_id = ?)", (scan_id,))
        self.db.execute("DELETE FROM passagens WHERE busca_id = ?", (scan_id,))
        self.db.execute("DELETE FROM buscas WHERE id = ?", (scan_id,))
        self.db.commit()

    def recover(self) -> None:
        """Na volta do serviço do Pi: a busca que ele rodava volta para a fila (continua de onde
        parou, no Pi ou no PC, se tinha sido passada para ele). As que estão com o PC (com
        contrato) ficam como estão: o PC continua com elas."""
        self.db.execute("UPDATE buscas SET state = ?, asked_at = NULL WHERE state = ? AND lease IS NULL", (QUEUED, RUNNING))
        self.db.execute("UPDATE buscas SET state = ?, finished_at = ?, asked_at = NULL WHERE state = ? AND lease IS NULL", (CANCELLED, time.time(), CANCELLING))
        self.db.commit()

    def scan_dir(self, scan_id: int) -> Path:
        return self.dir / "buscas" / str(int(scan_id))

    # ---------------------------------------------------------------- passagens

    def add_passage(self, scan_id: int, camera: int, **fields) -> int:
        fields = {"busca_id": scan_id, "camera": camera, **fields}
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = self.db.execute(f"INSERT INTO passagens({cols}) VALUES ({marks})", tuple(fields.values()))
        self.db.commit()
        return cur.lastrowid

    async def passage_ready(self, passage_id: int) -> None:
        """Passagem completa (imagens, rostos e vídeo já no lugar). Aqui não há nada a fazer;
        no PC (pc.py) é a hora de mandar tudo para o Pi."""

    def update_passage(self, passage_id: int, **fields) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE passagens SET {sets} WHERE id = ?", (*fields.values(), passage_id))
        self.db.commit()

    def passage_path(self, passage_id: int, kind: str, scan_id: int | None = None) -> Path:
        if scan_id is None:
            row = self.db.execute("SELECT busca_id FROM passagens WHERE id = ?", (passage_id,)).fetchone()
            scan_id = row["busca_id"] if row else 0
        name = f"{passage_id}.mp4" if kind == "video" else f"{passage_id}-{kind}.jpg"
        return self.scan_dir(scan_id) / name

    def _public_passage(self, row) -> dict:
        d = dict(row)
        d.pop("appearance", None)
        d["box"] = json.loads(d["box"]) if d.get("box") else None
        d["file"] = json.loads(d["file"]) if d.get("file") else None
        base = f"/api/pessoas/passagens/{d['id']}"
        d["thumb"] = f"{base}/recorte.jpg"
        d["frame"] = f"{base}/quadro.jpg"
        d["face"] = f"{base}/rosto.jpg" if d["faces"] else None
        d["video"] = f"{base}/video.mp4" if d["clip"] else None
        for k in ("stayed", "still", "night"):
            d[k] = bool(d[k])
        return d

    def passage(self, passage_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM passagens WHERE id = ?", (passage_id,)).fetchone()
        return self._public_passage(row) if row else None

    def passages(self, scan_id: int, which: str = "paradas", camera: int | None = None, order: str = "hora", limit: int = 300, offset: int = 0) -> list[dict]:
        sql = "SELECT * FROM passagens WHERE busca_id = ?"
        args: list = [scan_id]
        if which == "paradas":
            sql += " AND stayed = 1 AND still = 0"
        elif which == "rostos":
            sql += " AND faces > 0"
        if camera:
            sql += " AND camera = ?"
            args.append(camera)
        sql += " ORDER BY seconds DESC, begin" if order == "tempo" else " ORDER BY begin, camera"
        sql += " LIMIT ? OFFSET ?"
        args += [max(1, min(limit, 1000)), max(offset, 0)]
        return [self._public_passage(r) for r in self.db.execute(sql, args)]

    def timeline(self, scan_id: int) -> list[dict]:
        """Todas as passagens, só o essencial, para a linha do tempo."""
        rows = self.db.execute(
            "SELECT id, camera, begin, seconds, stayed, still FROM passagens WHERE busca_id = ? ORDER BY begin", (scan_id,)
        )
        return [{"id": r["id"], "camera": r["camera"], "begin": r["begin"], "seconds": r["seconds"], "stayed": bool(r["stayed"] and not r["still"])} for r in rows]

    # ---------------------------------------------------------------- rostos

    def add_faces(self, faces: list[tuple[float, bytes]], passage_id: int | None = None, photo_id: int | None = None) -> None:
        self.db.executemany(
            "INSERT INTO rostos(passagem_id, foto_id, quality, embedding) VALUES (?,?,?,?)",
            [(passage_id, photo_id, q, emb) for q, emb in faces],
        )
        self.db.commit()

    # ---------------------------------------------------------------- procuradas e fotos

    def create_person(self, name: str) -> dict:
        name = " ".join(str(name or "").split())[:60]
        if not name:
            raise PessoasError("dê um nome para a pessoa")
        cur = self.db.execute("INSERT INTO procuradas(name, created_at) VALUES (?,?)", (name, time.time()))
        self.db.commit()
        return self.person(cur.lastrowid)

    def rename_person(self, person_id: int, name: str) -> dict:
        name = " ".join(str(name or "").split())[:60]
        if not name:
            raise PessoasError("dê um nome para a pessoa")
        if self.person(person_id) is None:
            raise PessoasError("pessoa não encontrada")
        self.db.execute("UPDATE procuradas SET name = ? WHERE id = ?", (name, person_id))
        self.db.commit()
        return self.person(person_id)

    def person(self, person_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM procuradas WHERE id = ?", (person_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["photos"] = [self._public_photo(r) for r in self.db.execute("SELECT * FROM fotos WHERE procurada_id = ? ORDER BY id", (person_id,))]
        return d

    def people(self) -> list[dict]:
        ids = [r["id"] for r in self.db.execute("SELECT id FROM procuradas ORDER BY name COLLATE NOCASE")]
        return [self.person(i) for i in ids]

    def delete_person(self, person_id: int) -> None:
        for p in self.db.execute("SELECT id FROM fotos WHERE procurada_id = ?", (person_id,)).fetchall():
            self.delete_photo(p["id"])
        self.db.execute("DELETE FROM procuradas WHERE id = ?", (person_id,))
        self.db.commit()

    def _public_photo(self, row) -> dict:
        d = dict(row)
        d["has_appearance"] = bool(d.pop("appearance", None))
        d["url"] = f"/api/pessoas/fotos/{d['id']}.jpg"
        return d

    def photo_path(self, photo_id: int) -> Path:
        return self.dir / "fotos" / f"{int(photo_id)}.jpg"

    def add_photo(self, person_id: int, data: bytes, source: str = "foto", state: str = PHOTO_PENDING) -> dict:
        if self.person(person_id) is None:
            raise PessoasError("pessoa não encontrada")
        cur = self.db.execute(
            "INSERT INTO fotos(procurada_id, created_at, source, state) VALUES (?,?,?,?)", (person_id, time.time(), source, state)
        )
        photo_id = cur.lastrowid
        path = self.photo_path(photo_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.db.commit()
        return self.photo(photo_id)

    def photo(self, photo_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM fotos WHERE id = ?", (photo_id,)).fetchone()
        return self._public_photo(row) if row else None

    def pending_photos(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM fotos WHERE state = ? ORDER BY id", (PHOTO_PENDING,))]

    def set_photo_result(self, photo_id: int, state: str, faces: list[tuple[float, bytes]] | None = None, appearance: bytes | None = None, count: int = 0, error: str | None = None) -> None:
        self.db.execute("DELETE FROM rostos WHERE foto_id = ?", (photo_id,))
        self.db.execute(
            "UPDATE fotos SET state = ?, faces = ?, appearance = ?, error = ? WHERE id = ?", (state, count, appearance, error, photo_id)
        )
        self.db.commit()
        if faces:
            self.add_faces(faces, photo_id=photo_id)

    def delete_photo(self, photo_id: int) -> None:
        self.db.execute("DELETE FROM rostos WHERE foto_id = ?", (photo_id,))
        self.db.execute("DELETE FROM fotos WHERE id = ?", (photo_id,))
        self.db.commit()
        self.photo_path(photo_id).unlink(missing_ok=True)

    def person_from_passage(self, person_id: int, passage_id: int) -> dict:
        """'É a fulana': os rostos e a roupa da passagem passam a valer como foto dela."""
        p = self.db.execute("SELECT * FROM passagens WHERE id = ?", (passage_id,)).fetchone()
        if p is None:
            raise PessoasError("passagem não encontrada")
        face_img = self.passage_path(passage_id, "rosto", p["busca_id"])
        img = face_img if face_img.exists() else self.passage_path(passage_id, "recorte", p["busca_id"])
        if not img.exists():
            raise PessoasError("a passagem não tem foto")
        faces = [(r["quality"], r["embedding"]) for r in self.db.execute("SELECT quality, embedding FROM rostos WHERE passagem_id = ?", (passage_id,))]
        photo = self.add_photo(person_id, img.read_bytes(), source=f"passagem:{passage_id}", state=PHOTO_READY if faces else PHOTO_NO_FACE)
        self.set_photo_result(photo["id"], PHOTO_READY if faces else PHOTO_NO_FACE, faces, p["appearance"], len(faces))
        return self.person(person_id)

    # ---------------------------------------------------------------- comparações

    def _passage_rows(self, ids: list[int]) -> dict[int, dict]:
        out: dict[int, dict] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for r in self.db.execute(f"SELECT * FROM passagens WHERE id IN ({marks})", chunk):
                out[r["id"]] = self._public_passage(r)
        return out

    def _rank(self, face_scores: dict[int, float], clothes_scores: dict[int, float], limit: int) -> list[dict]:
        faces = sorted(((s, i) for i, s in face_scores.items() if s >= FACE_MAYBE), reverse=True)[:limit]
        seen = {i for _, i in faces}
        clothes = sorted(((s, i) for i, s in clothes_scores.items() if s >= CLOTHES_MATCH and i not in seen), reverse=True)[: max(0, limit - len(faces))]
        rows = self._passage_rows([i for _, i in faces] + [i for _, i in clothes])
        out = []
        for s, i in faces:
            if i in rows:
                out.append({**rows[i], "match": {"by": "rosto", "score": round(s, 3), "label": face_label(s)}})
        for s, i in clothes:
            if i in rows:
                out.append({**rows[i], "match": {"by": "roupa", "score": round(s, 3), "label": "roupa parecida"}})
        return out

    def matches(self, person_id: int, limit: int = 200) -> list[dict]:
        """Momentos em que a pessoa procurada aparece, em todas as buscas já feitas."""
        photos = self.db.execute("SELECT id, appearance FROM fotos WHERE procurada_id = ?", (person_id,)).fetchall()
        ids = [p["id"] for p in photos]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        queries = [vector(r["embedding"]) for r in self.db.execute(f"SELECT embedding FROM rostos WHERE foto_id IN ({marks})", ids)]
        face_rows = [(r["passagem_id"], r["embedding"]) for r in self.db.execute("SELECT passagem_id, embedding FROM rostos WHERE passagem_id IS NOT NULL")]
        clothes_q = [vector(p["appearance"]) for p in photos if p["appearance"]]
        clothes_rows = [(r["id"], r["appearance"]) for r in self.db.execute("SELECT id, appearance FROM passagens WHERE appearance IS NOT NULL AND night = 0")] if clothes_q else []
        return self._rank(_scores(queries, face_rows), _scores(clothes_q, clothes_rows), limit)

    def similar(self, passage_id: int, limit: int = 60) -> list[dict]:
        """Passagens parecidas com esta: mesmo rosto ou mesma roupa (de dia com dia, de noite com noite)."""
        p = self.db.execute("SELECT id, appearance, night FROM passagens WHERE id = ?", (passage_id,)).fetchone()
        if p is None:
            raise PessoasError("passagem não encontrada")
        queries = [vector(r["embedding"]) for r in self.db.execute("SELECT embedding FROM rostos WHERE passagem_id = ?", (passage_id,))]
        face_rows = [(r["passagem_id"], r["embedding"]) for r in self.db.execute("SELECT passagem_id, embedding FROM rostos WHERE passagem_id IS NOT NULL AND passagem_id != ?", (passage_id,))] if queries else []
        clothes_q = [vector(p["appearance"])] if p["appearance"] else []
        clothes_rows = [(r["id"], r["appearance"]) for r in self.db.execute("SELECT id, appearance FROM passagens WHERE appearance IS NOT NULL AND id != ? AND night = ?", (passage_id, p["night"]))] if clothes_q else []
        return self._rank(_scores(queries, face_rows), _scores(clothes_q, clothes_rows), limit)

    # ---------------------------------------------------------------- PC de casa

    def pc_status(self) -> dict:
        raw = self.store.get(PC_KEY)
        status = json.loads(raw) if raw else {}
        status["online"] = bool(status.get("at")) and time.time() - status["at"] < PC_STALE
        return status

    def set_pc_status(self, **fields) -> None:
        old = self.pc_status()
        old.pop("online", None)
        now = time.time()
        if all(old.get(k) == v for k, v in fields.items()) and now - old.get("at", 0) < 15:
            return  # nada mudou: poupa o cartão do Pi (o PC avisa a cada 2 s)
        self.store.set(PC_KEY, json.dumps({**old, **fields, "at": now}, ensure_ascii=False))

    def pc_busy_elsewhere(self, device_id: str) -> bool:
        """Outro PC (outro cadastro) está no meio de uma busca: um PC por vez."""
        status = self.pc_status()
        return bool(status["online"] and status.get("scan") and status.get("device") not in (None, device_id))

    def pc_take(self) -> tuple[dict, str] | None:
        """O PC pede trabalho. Primeiro a busca que ele já estava fazendo (o programa foi
        fechado e aberto de novo), depois a mais antiga da fila marcada para o PC.
        Devolve a busca e um "contrato" (lease) que o PC manda em cada pedido sobre ela:
        se a busca for tirada dele enquanto ele estava fora, os pedidos velhos são recusados."""
        self.release_stale()  # (com o serviço do Pi fora do ar, uma busca que ele devolveria vem para cá)
        self.db.execute("UPDATE buscas SET state = ?, finished_at = ?, lease = NULL, asked_at = NULL WHERE state = ? AND lease IS NOT NULL", (CANCELLED, time.time(), CANCELLING))
        self.db.commit()
        # Só a que o PC já tinha pegado (com contrato): uma que acabou de vir do Pi ainda
        # está com ele até o Pi devolver para a fila.
        row = self.db.execute("SELECT id FROM buscas WHERE state = ? AND runner = 'pc' AND lease IS NOT NULL ORDER BY id LIMIT 1", (RUNNING,)).fetchone()
        scan_id = row["id"] if row else None
        while scan_id is None:
            scan = self.next_scan("pc")
            if scan is None:
                return None
            if self.claim_scan(scan["id"], "pc"):
                scan_id = scan["id"]
        lease = secrets.token_hex(16)
        now = time.time()
        self.db.execute("UPDATE buscas SET lease = ?, started_at = COALESCE(started_at, ?), moved_at = ?, error = NULL WHERE id = ?", (lease, now, now, scan_id))
        self.db.commit()
        return self.scan(scan_id), lease

    def release_stale(self) -> None:
        """Resolve o que ficou esperando alguém que não responde (o app e o serviço chamam isto
        sempre que olham as buscas). Mandaram parar ou mudar de lugar e:
        - quem está com a busca sumiu (o PC desligou ou fechou o programa; o serviço do Pi caiu):
          para na hora, ou volta para a fila de quem vai continuar;
        - quem está com ela não confirmou em ASK_LIMIT (travado, ou esperando o Pi ter espaço
          para entregar as pessoas): resolve sem ele. Se ele voltar, o PC recebe 409 e o Pi vê
          que a busca não é mais dele (update_scan com guard): param sem escrever nada."""
        self.apply_pi_setting()
        rows = self.db.execute("SELECT id, state, runner, lease, asked_at FROM buscas WHERE state IN (?, ?)", (RUNNING, CANCELLING)).fetchall()
        now = time.time()
        online: dict[str, bool] = {}
        wrote = False
        for r in rows:
            holder = "pc" if r["lease"] else "pi"
            if r["asked_at"] is None or now - r["asked_at"] < ASK_LIMIT:
                if holder not in online:
                    online[holder] = self.holder_online(holder)
                if online[holder]:
                    continue  # quem está com ela ainda pode responder
                if r["state"] == RUNNING and r["runner"] == holder:
                    continue  # sumiu no meio, mas a busca ainda é dele: continua quando ele voltar
            # Condicional: quem está com ela pode ter respondido entre o SELECT e aqui.
            if r["state"] == CANCELLING:  # mandaram parar: para
                self.db.execute(
                    "UPDATE buscas SET state = ?, finished_at = ?, lease = NULL, asked_at = NULL WHERE id = ? AND state = ? AND COALESCE(lease, '') = ?",
                    (CANCELLED, now, r["id"], CANCELLING, r["lease"] or ""),
                )
            else:  # mudou de lugar: volta para a fila de quem vai continuar
                self.db.execute(
                    "UPDATE buscas SET state = ?, lease = NULL, asked_at = NULL WHERE id = ? AND state = ? AND COALESCE(lease, '') = ?",
                    (QUEUED, r["id"], RUNNING, r["lease"] or ""),
                )
            wrote = True
        if wrote:  # (todo UPDATE abre uma transação que segura o banco até o commit, mesmo sem mudar nada)
            self.db.commit()

    # ---------------------------------------------------------------- onde analisar

    def pi_enabled(self) -> bool:
        """O Pi também analisa buscas? Desligado (o padrão), todas vão para o PC de casa; o Pi
        só guarda o resultado e lê os rostos das fotos de "Procurar por foto"."""
        raw = self.store.get(PI_KEY)
        return PI_DEFAULT if raw is None else raw == "1"

    def set_pi_enabled(self, on: bool) -> None:
        self.store.set(PI_KEY, "1" if on else "0")
        self.apply_pi_setting()

    def default_runner(self) -> str:
        return "pi" if self.pi_enabled() else "pc"

    def apply_pi_setting(self) -> int:
        """Com a análise no Pi desligada, nenhuma busca fica com o Pi: as da fila do Pi vão para
        a fila do PC, e a que o Pi está fazendo passa para o PC (o Pi para no quadro seguinte e
        devolve; com o serviço do Pi fora do ar, release_stale põe direto na fila do PC)."""
        if self.pi_enabled():
            return 0
        if self.db.execute("SELECT 1 FROM buscas WHERE runner = 'pi' AND state IN (?, ?) LIMIT 1", (QUEUED, RUNNING)).fetchone() is None:
            return 0  # (o comum: nada a mudar, nada a escrever)
        moved = self.db.execute("UPDATE buscas SET runner = 'pc' WHERE runner = 'pi' AND state = ?", (QUEUED,)).rowcount
        # rodando: com o Pi (sem contrato), ele precisa devolver; com o PC (que ia passar para o Pi), continua no PC
        moved += self.db.execute(
            "UPDATE buscas SET runner = 'pc', asked_at = CASE WHEN lease IS NULL THEN ? ELSE NULL END WHERE runner = 'pi' AND state = ?",
            (time.time(), RUNNING),
        ).rowcount
        self.db.commit()
        return moved

    def scan_lease(self, scan_id: int) -> str | None:
        row = self.db.execute("SELECT lease FROM buscas WHERE id = ?", (scan_id,)).fetchone()
        return row["lease"] if row else None

    def store_passage(self, scan_id: int, camera: int, fields: dict, faces: list[tuple[float, bytes]]) -> int:
        """Grava uma passagem que veio pronta do PC (as fotos e o vídeo chegam logo depois)."""
        pid = self.add_passage(scan_id, camera, **fields)
        if faces:
            self.add_faces(faces, passage_id=pid)
        return pid

    def find_passage(self, scan_id: int, camera: int, begin: str, end: str, sightings: int) -> int | None:
        """A mesma passagem já gravada (o PC mandou de novo porque a resposta se perdeu)."""
        row = self.db.execute(
            "SELECT id FROM passagens WHERE busca_id = ? AND camera = ? AND begin = ? AND end = ? AND sightings = ?",
            (scan_id, camera, begin, end, sightings),
        ).fetchone()
        return row["id"] if row else None

    def delete_passage(self, passage_id: int) -> None:
        row = self.db.execute("SELECT busca_id FROM passagens WHERE id = ?", (passage_id,)).fetchone()
        self.db.execute("DELETE FROM rostos WHERE passagem_id = ?", (passage_id,))
        self.db.execute("DELETE FROM passagens WHERE id = ?", (passage_id,))
        self.db.commit()
        if row:
            for kind in (*IMAGE_KINDS, "video"):
                self.passage_path(passage_id, kind, row["busca_id"]).unlink(missing_ok=True)

    def finish_scan(self, scan_id: int, state: str, error: str | None = None, detail: dict | None = None) -> None:
        """Fim de uma busca do PC: pronta, com erro, cancelada ou devolvida para a fila."""
        self.db.execute("UPDATE buscas SET lease = NULL WHERE id = ?", (scan_id,))
        fields: dict = {"state": state, "error": error}
        if detail is not None:
            fields["detail"] = detail
        if state == DONE:
            fields.update(progress=1.0, finished_at=time.time())
        elif state == QUEUED:  # passou a vez (para o Pi, ou o PC vai continuar depois)
            fields.update(finished_at=None)
        else:
            fields.update(finished_at=time.time())
        self.update_scan(scan_id, **fields)

    # ---------------------------------------------------------------- serviço de análise

    def worker_status(self) -> dict:
        raw = self.store.get(WORKER_KEY)
        status = json.loads(raw) if raw else {}
        status["online"] = bool(status.get("at")) and time.time() - status["at"] < 60
        return status

    def set_worker_status(self, **fields) -> None:
        self.store.set(WORKER_KEY, json.dumps({**fields, "at": time.time()}, ensure_ascii=False))

    def disk_usage(self) -> int:
        total = 0
        for p in (self.dir / "buscas").rglob("*"):
            if p.is_file():
                total += p.stat().st_size
        return total

    def prune_videos(self, max_bytes: int) -> int:
        """Apaga os vídeos das buscas mais antigas até caber no limite. Devolve quantos apagou."""
        videos = sorted((self.dir / "buscas").glob("*/*.mp4"), key=lambda p: (int(p.parent.name), p.stat().st_mtime))
        total = self.disk_usage()
        removed = 0
        for v in videos:
            if total <= max_bytes:
                break
            total -= v.stat().st_size
            v.unlink(missing_ok=True)
            if v.stem.isdigit():
                self.db.execute("UPDATE passagens SET clip = 0 WHERE id = ?", (int(v.stem),))
            removed += 1
        self.db.commit()
        return removed


def eta_text(seconds: float | None) -> str:
    if seconds is None or math.isinf(seconds) or seconds < 0:
        return "?"
    minutes = int(seconds // 60)
    if minutes < 1:
        return "menos de 1 min"
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60}h{minutes % 60:02d}"
