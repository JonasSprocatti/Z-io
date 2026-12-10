"""Modo PC: o computador de casa faz a análise das buscas de pessoas no lugar do Pi.

O Pi 3 leva perto de um segundo por quadro analisado; um PC comum faz o mesmo em
poucos centésimos. Neste modo (`zoio pessoas pc`, de preferência no Windows):

1. o programa entra no Zóio pelo mesmo endereço do app (Tailscale) como um
   aparelho próprio, o "PC da análise", que alguém aprova uma vez pelo código.
   Esse aparelho só alcança os pedidos do modo PC: não vê câmeras nem gravações,
   não aprova ninguém e não abre o portão;
2. pergunta ao Pi, a cada poucos segundos, se há busca marcada para o PC;
3. baixa as gravações direto do DVR (o usuário e a senha do DVR ficam num
   arquivo no PC), analisa com a mesma lógica do Pi (analise.py), usando vários
   núcleos, e manda para o Pi cada pessoa achada (fotos, rostos e vídeo curto)
   e o andamento;
4. o resultado aparece no app como se o Pi tivesse feito.

A busca pode mudar de lugar no meio (Pi ↔ PC): quem está com ela para, e o outro
continua de onde parou. O andamento que o PC informa nunca passa à frente das
pessoas que ainda não chegaram ao Pi, para quem continuar não perder ninguém.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import platform
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import aiohttp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from . import __version__, disco, dvrip, erros
from .config import Config
from .devices import PC_ROLE, b64u, fingerprint, login_message
from .pessoas import CANCELLED, CANCELLING, DONE, FAILED, LEASE_HEADER, QUEUED, RUNNING, eta_text

log = logging.getLogger("zoio.pc")

SESSION_COOKIE = "zoio_sessao"
IDLE_POLL = 10.0  # sem busca: pergunta de novo depois de tantos segundos
APPROVAL_POLL = 5.0
OFFLINE_RETRY = 30.0
PROGRESS_EVERY = 2.0
REPORT_EVERY = 30.0  # uma linha de andamento na janela
UPLOAD_QUEUE = 20  # pessoas esperando para ir ao Pi; cheia, a análise espera
PI_FULL = 507  # o Pi responde isto quando o cartão dele está sem a folga livre
RETRY_FIRST = 2.0  # envio que falhou: espera isto, e dobra a cada vez até RETRY_MAX
RETRY_MAX = 60.0
STOP_DRAIN = 60.0  # mandaram parar (ou passar a vez): espera as pessoas da fila irem para o Pi no máximo isso
NET_ERRORS = (aiohttp.ClientError, OSError, asyncio.TimeoutError)
LOG_FILE = "zoio-pc.log"  # na pasta de dados: o detalhe técnico dos erros (a janela fica só com o recado)

SFACE_URL = "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx"
SFACE_SHA256 = "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"


window_log = logging.getLogger("zoio.pc.janela")


def say(text: str) -> None:
    """Uma linha na janela, com a hora (e no arquivo de log, para ver depois)."""
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)
    window_log.info("%s", text)


def answer_text(status: int, body) -> str:
    """Uma resposta de erro do Zóio do Pi, em palavras."""
    if status == PI_FULL:
        return "o cartão do Pi está cheio"
    if status in (502, 503, 504):
        return "o Zóio do Pi não está respondendo (pode estar reiniciando ou sendo atualizado)"
    if status >= 500:
        return f"o Zóio do Pi teve um erro ({status}). No Pi, veja: journalctl -u zoio -n 50"
    text = body.get("error") if isinstance(body, dict) else body
    return f"o Zóio respondeu {status}: {str(text or '')[:200]}"


class WindowFormatter(logging.Formatter):
    """Na janela: a hora e o recado. O rastro técnico do erro fica só no arquivo de log."""

    def format(self, record: logging.LogRecord) -> str:
        text = record.getMessage()
        if record.exc_info:
            text += f" (detalhes em {LOG_FILE})"
        return f"{time.strftime('%H:%M:%S', time.localtime(record.created))} {text}"


def setup_logging(cfg: Config, verbose: bool = False) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    window = logging.StreamHandler()
    window.setLevel(logging.DEBUG if verbose else logging.WARNING)
    window.setFormatter(WindowFormatter())
    window.addFilter(lambda record: record.name != window_log.name)  # (say() já escreveu na janela)
    root.addHandler(window)
    try:
        from logging.handlers import RotatingFileHandler

        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        file = RotatingFileHandler(cfg.data_dir / LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
    except OSError as exc:
        print(f"(sem o arquivo de log: {exc})", file=sys.stderr)
    else:
        file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(file)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


class Revoked(Exception):
    pass


class Refused(Exception):
    """O Zóio recusou o PC (usuário do Tailscale fora da lista, por exemplo)."""


class Outdated(Exception):
    """O Zóio do Pi ainda não tem o modo PC."""


# ---------------------------------------------------------------- identidade do PC


class Identity:
    """A chave deste PC no Zóio (ECDSA P-256, como a dos celulares), num arquivo na
    pasta de dados. Quem tiver o arquivo entra como o PC da análise, que só alcança
    o modo PC; se ele vazar, revogue o PC no app (Ajustes › Aparelhos)."""

    def __init__(self, path: Path):
        self.path = path
        self.id: str | None = None
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            self.key = serialization.load_pem_private_key(data["chave"].encode(), password=None)
            self.id = data.get("id")
        else:
            self.key = ec.generate_private_key(ec.SECP256R1())
            self.save()

    def save(self) -> None:
        pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"id": self.id, "chave": pem}), encoding="utf-8")
        if os.name != "nt":
            tmp.chmod(0o600)
        os.replace(tmp, self.path)

    def _point(self) -> tuple[bytes, bytes]:
        n = self.key.public_key().public_numbers()
        return n.x.to_bytes(32, "big"), n.y.to_bytes(32, "big")

    def jwk(self) -> dict:
        x, y = self._point()
        return {"kty": "EC", "crv": "P-256", "x": b64u(x), "y": b64u(y)}

    @property
    def code(self) -> str:
        x, y = self._point()
        return fingerprint(b"\x04" + x + y)

    def sign(self, message: bytes) -> str:
        r, s = decode_dss_signature(self.key.sign(message, ec.ECDSA(hashes.SHA256())))
        return b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


# ---------------------------------------------------------------- conversa com o Pi


class Server:
    """O Zóio do Pi, pelo endereço do app. Entra como aparelho aprovado (sessão em cookie)."""

    def __init__(self, base: str, identity: Identity, name: str):
        self.base = base.rstrip("/")
        self.identity = identity
        self.name = name
        self.token: str | None = None
        self.http: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "Server":
        self.http = aiohttp.ClientSession(
            # O resolvedor do sistema enxerga o DNS do Tailscale (MagicDNS) no Windows.
            connector=aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver()),
            cookie_jar=aiohttp.DummyCookieJar(),  # a sessão vai à mão, no cabeçalho
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=120),
            headers={"User-Agent": f"zoio-pc/{__version__} ({platform.system() or 'PC'})"},
        )
        return self

    async def __aexit__(self, *exc) -> None:
        await self.http.close()

    def _headers(self, lease: str | None) -> dict:
        headers = {}
        if self.token:
            headers["Cookie"] = f"{SESSION_COOKIE}={self.token}"
        if lease:
            headers[LEASE_HEADER] = lease
        return headers

    @staticmethod
    async def _body(resp: aiohttp.ClientResponse):
        if resp.content_type == "application/json":
            try:
                return await resp.json()
            except ValueError:
                return None
        return (await resp.text())[:300]

    async def request(self, method: str, path: str, *, json_body=None, form=None, lease: str | None = None) -> tuple[int, object]:
        """Faz o pedido, entrando de novo se a sessão caiu. `form` é uma função que monta
        o multipart (um FormData só pode ser mandado uma vez)."""
        for attempt in (1, 2):
            if self.token is None:
                await self.login()
            data = form() if form else None
            async with self.http.request(method, self.base + path, json=json_body, data=data, headers=self._headers(lease)) as resp:
                if resp.status == 401 and attempt == 1:
                    self.token = None
                    continue
                return resp.status, await self._body(resp)
        return 401, None

    async def _post(self, path: str, body: dict) -> tuple[int, object, aiohttp.ClientResponse]:
        async with self.http.post(self.base + path, json=body) as resp:
            return resp.status, await self._body(resp), resp

    async def check_server(self) -> None:
        """Confere se o Zóio do Pi já tem o modo PC (um Pi desatualizado cadastraria o PC
        como um aparelho comum, com acesso às câmeras)."""
        async with self.http.get(self.base + "/api/devices/me") as resp:
            body = await self._body(resp)
        if resp.status == 403:
            raise Refused(str(body))
        if resp.status != 200 or not isinstance(body, dict):
            raise RuntimeError(f"o endereço {self.base} não parece ser o Zóio ({resp.status}): {body}")
        if not body.get("pc_mode"):
            raise Outdated()

    async def login(self) -> None:
        """Entra no Zóio. Na primeira vez, cadastra o PC e espera alguém aprovar o código."""
        shown = False
        while True:
            if not self.identity.id:
                await self.check_server()
                status, body, _ = await self._post("/api/devices/register", {"public_key": self.identity.jwk(), "name": self.name, "role": PC_ROLE})
                if status == 403 and isinstance(body, dict) and body.get("status") == "revoked":
                    raise Revoked()
                if status == 403:
                    raise Refused(str(body))
                if status != 200 or not isinstance(body, dict) or "id" not in body:
                    raise RuntimeError(f"o Zóio recusou o cadastro ({status}): {body}")
                self.identity.id = body["id"]
                self.identity.save()
            status, body, _ = await self._post("/api/devices/challenge", {})
            if status == 403:
                raise Refused(str(body))
            if status != 200 or not isinstance(body, dict):
                raise RuntimeError(f"o Zóio não deu o desafio de entrada ({status}): {body}")
            nonce = body["nonce"]
            signature = self.identity.sign(login_message(nonce, self.identity.id))
            status, body, resp = await self._post("/api/devices/login", {"id": self.identity.id, "nonce": nonce, "signature": signature})
            if status == 404:  # o cadastro foi excluído no app: pede de novo
                self.identity.id = None
                self.identity.save()
                continue
            if status != 200 or not isinstance(body, dict):
                raise RuntimeError(f"o Zóio recusou a entrada ({status}): {body}")
            if body.get("status") == "approved":
                cookie = resp.cookies.get(SESSION_COOKIE)
                if cookie is None or not cookie.value:
                    raise RuntimeError("o Zóio aprovou, mas não mandou a sessão")
                self.token = cookie.value
                return
            if body.get("status") == "revoked":
                raise Revoked()
            if not shown:
                shown = True
                say(f"Este PC precisa ser aprovado no Zóio. No app de um aparelho administrador, abra Ajustes › Aparelhos e aprove o código {self.identity.code}")
                say("(o PC da análise só faz a busca de pessoas: não vê as câmeras e não abre o portão). Esperando…")
            await asyncio.sleep(APPROVAL_POLL)


# ---------------------------------------------------------------- o banco, visto do PC


class RemoteDB:
    """O pedaço do banco (pessoas.Pessoas) que a análise usa, mas no PC: cada passagem
    fica aqui só até ir para o Pi; o andamento vai a cada 2 s, e a resposta diz se é
    para continuar, parar ou passar a vez."""

    def __init__(self, server: Server, scan: dict, lease: str, data_dir: Path):
        self.server = server
        self.scan_id = int(scan["id"])
        self.lease = lease
        self.api = f"/api/pessoas/pc/buscas/{self.scan_id}"
        self.dir = data_dir / "pessoas"
        self.control: tuple[str | None, str | None] = (RUNNING, "pc")
        self.lost = False
        self.next_id = 0
        self.passages: dict[int, dict] = {}
        self.queue: asyncio.Queue[int] = asyncio.Queue(UPLOAD_QUEUE)
        self.enqueued = 0
        self.uploaded = 0  # mandadas ao Pi (ou que não tinha como mandar), na ordem
        self.snapshots: list[tuple[int, dict]] = []  # andamentos esperando as passagens de antes deles
        self.sent: dict = {}
        self.final: dict | None = None
        self.offline_since: float | None = None
        self.pi_full = False  # o cartão do Pi está cheio: as pessoas esperam aqui
        self.waiting = None  # função chamada enquanto espera o Pi (para o vigia não achar que travou)
        self.sent_bytes = 0
        self.lock = asyncio.Lock()  # um andamento por vez, na ordem

    # ---- o que a análise chama (mesmos nomes de pessoas.Pessoas)

    def scan_dir(self, scan_id: int) -> Path:
        return self.dir / "buscas" / str(int(scan_id))

    def scan_control(self, scan_id: int) -> tuple[str | None, str | None]:
        return self.control

    def update_scan(self, scan_id: int, guard: bool = False, **fields) -> None:
        # (guard é coisa do Pi: aqui quem garante que a busca ainda é do PC é o contrato)
        if "state" in fields:
            self.final = {"state": fields["state"], "error": fields.get("error")}
            return
        keep = {k: v for k, v in fields.items() if k in ("progress", "detail")}
        if keep:
            self.snapshots.append((self.enqueued, keep))

    def still_mine(self, scan_id: int) -> bool:
        return not self.lost

    def add_passage(self, scan_id: int, camera: int, **fields) -> int:
        self.next_id += 1
        self.passages[self.next_id] = {"camera": camera, "fields": dict(fields), "faces": []}
        return self.next_id

    def add_faces(self, faces: list[tuple[float, bytes]], passage_id: int | None = None, photo_id: int | None = None) -> None:
        self.passages[passage_id]["faces"] = list(faces)

    def update_passage(self, passage_id: int, **fields) -> None:
        self.passages[passage_id]["fields"].update(fields)

    def passage_path(self, passage_id: int, kind: str, scan_id: int | None = None) -> Path:
        name = f"{passage_id}.mp4" if kind == "video" else f"{passage_id}-{kind}.jpg"
        return self.scan_dir(self.scan_id) / name

    async def passage_ready(self, passage_id: int) -> None:
        if self.lost:
            self.discard(passage_id)
            return
        await self.queue.put(passage_id)
        self.enqueued += 1

    def prune_videos(self, max_bytes: int) -> int:
        return 0  # quem guarda os vídeos é o Pi

    # ---- envio

    def discard(self, passage_id: int) -> None:
        self.passages.pop(passage_id, None)
        for kind in ("recorte", "quadro", "rosto", "video"):
            self.passage_path(passage_id, kind).unlink(missing_ok=True)

    def lose(self) -> None:
        if not self.lost:
            say("A busca saiu deste PC (foi passada para o Pi ou parada no app). Parando aqui.")
        self.lost = True
        self.control = (CANCELLING, "pc")

    def _meta(self, passage_id: int) -> dict:
        p = self.passages[passage_id]
        f = dict(p["fields"])
        meta = {k: f.get(k) for k in ("begin", "end", "seconds", "sightings", "score", "stayed", "still", "night", "clip")}
        meta["clip"] = int(meta.get("clip") or 0)
        meta["camera"] = p["camera"]
        meta["box"] = json.loads(f["box"]) if f.get("box") else None
        meta["file"] = json.loads(f["file"]) if f.get("file") else None
        meta["appearance"] = base64.b64encode(f["appearance"]).decode() if f.get("appearance") else None
        meta["faces"] = [{"quality": float(q), "embedding": base64.b64encode(e).decode()} for q, e in p["faces"]]
        return meta

    async def upload(self, passage_id: int) -> None:
        meta = json.dumps(self._meta(passage_id))
        files = [(kind, self.passage_path(passage_id, kind)) for kind in ("recorte", "quadro", "rosto", "video")]
        files = [(kind, path) for kind, path in files if path.is_file()]

        def form() -> aiohttp.FormData:
            fd = aiohttp.FormData()
            fd.add_field("dados", meta, content_type="application/json")
            for kind, path in files:
                fd.add_field(kind, path.read_bytes(), filename=path.name, content_type="video/mp4" if kind == "video" else "image/jpeg")
            return fd

        delay = RETRY_FIRST
        while not self.lost:
            try:
                status, body = await self.server.request("POST", f"{self.api}/passagens", form=form, lease=self.lease)
            except NET_ERRORS as exc:
                self._offline(exc)
            else:
                if status == 200:
                    self._online()
                    self._pi_room()
                    self.sent_bytes += sum(path.stat().st_size for _, path in files) + len(meta)
                    return
                if status == 409:
                    self.lose()
                    return
                if status == PI_FULL:
                    self._pi_full()
                elif 400 <= status < 500:
                    raise RuntimeError(f"o Zóio recusou a passagem: {answer_text(status, body)}")
                else:
                    log.warning("ao receber uma pessoa, %s. Tento de novo.", answer_text(status, body))
            if self.waiting:
                self.waiting()
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_MAX)

    async def uploader(self) -> None:
        while True:
            passage_id = await self.queue.get()
            try:
                await self.upload(passage_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("uma pessoa não foi para o Pi: %s", exc)
            self.discard(passage_id)
            self.uploaded += 1
            self.queue.task_done()

    @property
    def left(self) -> int:
        """Pessoas achadas aqui que ainda não chegaram ao Pi."""
        return self.enqueued - self.uploaded

    def stopping(self) -> bool:
        """Mandaram parar ou passar a vez (a resposta do andamento traz a ordem)."""
        return self.control[0] == CANCELLING or self.control[1] != "pc"

    async def drain(self) -> tuple[int, str | None]:
        """Espera as pessoas da fila chegarem ao Pi. Se mandaram parar (ou passar a vez), espera
        no máximo STOP_DRAIN, e nada se o Pi está sem espaço ou fora do ar: senão a busca ficaria
        "Parando…" até liberar espaço no Pi. Devolve quantas ficaram sem ir e por quê."""
        deadline = None
        while self.left > 0 and not self.lost:
            if self.stopping():
                if self.pi_full:
                    return self.left, "o cartão do Pi estava cheio"
                if self.offline_since is not None:
                    return self.left, "sem contato com o Pi"
                deadline = deadline or time.monotonic() + STOP_DRAIN
                if time.monotonic() >= deadline:
                    return self.left, "o envio demorou demais"
            await asyncio.sleep(0.2)
        return 0, None

    def _offline(self, exc: BaseException) -> None:
        if self.offline_since is None:
            self.offline_since = time.monotonic()
            say(f"Sem contato com o Zóio: {erros.zoio(exc)} A análise continua; tento de novo sozinho.")
            log.info("sem contato com o Zóio: %r", exc)

    def _online(self) -> None:
        if self.offline_since is not None:
            say("Contato com o Zóio de volta.")
            self.offline_since = None

    def _pi_full(self) -> None:
        if not self.pi_full:
            say("O cartão do Pi está quase cheio: as pessoas achadas esperam aqui no PC até liberar espaço lá. "
                "Libere espaço no Pi (ou apague buscas antigas no app) que o envio continua sozinho.")
        self.pi_full = True

    def _pi_room(self) -> None:
        if self.pi_full:
            say("Espaço no Pi de volta: mandando as pessoas que estavam esperando.")
        self.pi_full = False

    def ready_snapshot(self) -> dict:
        """Junta os andamentos cujas passagens já chegaram ao Pi."""
        body: dict = {}
        keep = []
        for seq, fields in self.snapshots:
            if seq <= self.uploaded:
                body.update(fields)
            else:
                keep.append((seq, fields))
        self.snapshots = keep
        return body

    async def flush(self) -> None:
        async with self.lock:
            await self._flush()

    async def _flush(self) -> None:
        body = self.ready_snapshot()
        try:
            status, data = await self.server.request("POST", f"{self.api}/andamento", json_body=body, lease=self.lease)
        except NET_ERRORS as exc:
            if body:
                self.snapshots.insert(0, (0, body))
            self._offline(exc)
            return
        if status == 409:
            self.lose()
            return
        if status != 200 or not isinstance(data, dict):
            if body:
                self.snapshots.insert(0, (0, body))
            if status == PI_FULL:
                self._pi_full()
            else:
                log.warning("ao receber o andamento, %s", answer_text(status, data))
            return
        self._online()
        self.sent.update(body)
        self.control = (data.get("state") or RUNNING, data.get("runner") or "pc")

    async def finish(self, state: str, error: str | None) -> str | None:
        async with self.lock:
            # o último andamento que já pode ir (as pessoas de antes dele chegaram ao Pi)
            detail = self.ready_snapshot().get("detail") or self.sent.get("detail")
            return await self._finish({"state": state, "error": error, "detail": detail})

    async def _finish(self, body: dict) -> str | None:
        for attempt in range(10):
            try:
                status, data = await self.server.request("POST", f"{self.api}/fim", json_body=body, lease=self.lease)
            except NET_ERRORS as exc:
                self._offline(exc)
            else:
                if status == 200 and isinstance(data, dict):
                    return data.get("state")
                if status == 409:
                    self.lose()
                    return None
                if status == PI_FULL:
                    self._pi_full()
                else:
                    log.warning("ao receber o fim da busca, %s", answer_text(status, data))
            await asyncio.sleep(min(2 ** attempt, RETRY_MAX))
        return None


# ---------------------------------------------------------------- o trabalho


def progress_line(job, db: RemoteDB) -> str:
    from .analise import fmt

    total = sum(p.seconds for p in job.cams.values()) or 1.0
    done = sum(min(p.done, p.seconds) for p in job.cams.values())
    elapsed = max(time.monotonic() - job.started, 1.0)
    rate = done / elapsed if elapsed > 30 and done > 0 else None
    cams = []
    for cam, p in job.cams.items():
        if p.state == "analisando":
            until = fmt(p.until)[11:16] if p.until else "--:--"
            cams.append(f"câmera {cam} no vídeo das {until}")
    people = sum(p.people for p in job.cams.values())
    stayed = sum(p.stayed for p in job.cams.values())
    parts = [f"{done / total:.0%}", *cams, f"{people} pessoas ({stayed} pararam)"]
    if db.pi_full:  # a análise espera o Pi ter espaço: velocidade e previsão não querem dizer nada
        parts.append(f"esperando espaço no cartão do Pi ({db.left} pessoas aqui no PC)")
        return " · ".join(parts)
    parts.append(f"download {job.downloaded / 1e6 / elapsed:.1f} MB/s")
    if rate:
        parts.append(f"{rate:.0f}x o tempo real, faltam ~{eta_text((total - done) / rate)}")
    if db.queue.qsize():
        parts.append(f"{db.queue.qsize()} pessoas indo para o Pi")
    return " · ".join(parts)


def stop_line(job, db: RemoteDB) -> str:
    """Mandaram parar ou passar a vez: o que falta para soltar a busca."""
    what = "Passando a busca para o Pi" if job.handoff or (db.control[1] or "pc") != "pc" else "Parando a busca (pedido do app)"
    if not db.left:
        return f"{what}…"
    full = " (o cartão do Pi está cheio)" if db.pi_full else ""
    return f"{what}: {db.left} pessoas ainda indo para o Pi{full}…"


class PcWorker:
    """Pede busca ao Pi, analisa e devolve. Uma busca por vez."""

    def __init__(self, cfg: Config, server: Server, models=None):
        self.cfg = cfg
        self.server = server
        self.models = models
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="analise")
        self.current: RemoteDB | None = None

    def status(self) -> dict:
        return {
            "version": __version__,
            "threads": self.cfg.pessoas_threads,
            "cpus": os.cpu_count() or 0,
            "faces": bool(self.models is not None and self.models.face_ready),
            "system": platform.system() or "PC",
        }

    async def run(self, once: bool = False) -> None:
        # Restos de uma busca que não terminou (o PC desligou no meio): só ocupam espaço.
        shutil.rmtree(self.cfg.data_dir / "pessoas" / "rolo", ignore_errors=True)
        waiting = False
        offline = False
        while True:
            try:
                status, body = await self.server.request("POST", "/api/pessoas/pc/pegar", json_body=self.status())
            except NET_ERRORS as exc:
                if not offline:
                    say(f"Sem contato com o Zóio em {self.server.base}: {erros.zoio(exc)} Tento de novo a cada {OFFLINE_RETRY:.0f} s.")
                    log.info("sem contato com o Zóio: %r", exc)
                    offline = True
                if once:
                    raise
                await asyncio.sleep(OFFLINE_RETRY)
                continue
            if offline:
                say("Contato com o Zóio de volta.")
                offline = False
            if status != 200 or not isinstance(body, dict):
                say(f"Não consegui pedir uma busca: {answer_text(status, body)}. Tento de novo em {OFFLINE_RETRY:.0f} s.")
                if once:
                    return
                await asyncio.sleep(OFFLINE_RETRY)
                continue
            scan = body.get("scan")
            if not scan:
                if not waiting:
                    waiting = True
                    if body.get("busy"):
                        say("Outro PC está fazendo uma busca agora. Espero ele terminar.")
                    else:
                        say("Pronto. Esperando uma busca marcada para o PC (no app: aba Pessoas, \"Onde analisar: PC de casa\").")
                if once:
                    return
                await asyncio.sleep(IDLE_POLL)
                continue
            waiting = False
            await self.run_scan(scan, body["lease"], body.get("aspect", self.cfg.video_aspect))
            if once:
                return

    async def run_scan(self, scan: dict, lease: str, aspect: str | None) -> str | None:
        from .analise import Scan  # numpy, PyAV e ONNX só aqui

        db = RemoteDB(self.server, scan, lease, self.cfg.data_dir)
        self.current = db
        cfg = replace(self.cfg, video_aspect=aspect)  # o vídeo curto sai como o Pi faria
        job = Scan(SimpleNamespace(cfg=cfg, db=db, models=self.models, pool=self.pool), scan)
        # Esperando o Pi (fora do ar ou com o cartão cheio) com a fila de envio cheia, a análise
        # fica parada de propósito: o vigia não pode achar que travou e recomeçar o programa.
        db.waiting = lambda: setattr(job, "moved", time.monotonic())
        cams = ", ".join(str(c) for c in scan["cameras"])
        resumed = " (continuando de onde parou)" if any(p.until for p in job.cams.values()) else ""
        say(f"Busca {scan['id']}: câmeras {cams}, de {scan['begin'][:16]} a {scan['end'][:16]}{resumed}.")
        reporter = asyncio.create_task(self._report(job, db))
        tasks = [asyncio.create_task(db.uploader()), reporter]
        final = None
        note = None
        try:
            try:
                await job.run()
            except Exception as exc:
                if disco.is_full(exc):  # o disco do PC encheu: devolve para a fila e continua depois
                    say("O disco do PC encheu. A busca volta para a fila e continua de onde parou quando liberar espaço.")
                    db.final = {"state": QUEUED, "error": None}
                else:
                    reason = job.explain(exc)
                    log.error("busca %d falhou: %s", scan["id"], reason, exc_info=True)
                    db.final = {"state": FAILED, "error": reason}
            left, why = await db.drain()
            reporter.cancel()  # daqui em diante, só o fim (um andamento atrasado chegaria depois dele)
            await asyncio.gather(reporter, return_exceptions=True)
            state = (db.final or {}).get("state") or FAILED
            error = (db.final or {}).get("error")
            if left and state != QUEUED:  # (passando a vez, quem continuar acha essas pessoas de novo)
                note = f"{left} {'pessoa achada' if left == 1 else 'pessoas achadas'} no PC não {'chegou' if left == 1 else 'chegaram'} ao Pi ({why})"
                state = CANCELLED if state == DONE else state  # (pararam no fim da entrega)
                error = f"{error}; {note}" if error else note
            if not db.lost:
                final = await db.finish(state, error)
        except asyncio.CancelledError:
            # Fechou a janela (Ctrl+C): devolve para a fila do PC, com o andamento que o Pi já tem.
            if not db.lost:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(db.finish(QUEUED, None), 5)
            raise
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            shutil.rmtree(db.scan_dir(db.scan_id), ignore_errors=True)
            self.current = None
        people = sum(p.people for p in job.cams.values())
        stayed = sum(p.stayed for p in job.cams.values())
        if final == DONE:
            say(f"Busca {scan['id']} pronta: {people} pessoas, {stayed} pararam na frente. Veja no app, aba Pessoas.")
        elif final == QUEUED and job.handoff:
            say(f"Busca {scan['id']} passada para o Pi.")
        elif final == CANCELLED:
            say(f"Busca {scan['id']} parada: {people} pessoas achadas até ali." + (f" {note[0].upper()}{note[1:]}." if note else ""))
        elif final == FAILED:
            say(f"Busca {scan['id']} não deu certo: {(db.final or {}).get('error') or 'erro'}.")
        return final

    async def _report(self, job, db: RemoteDB) -> None:
        last = time.monotonic()
        stopping = False
        while True:
            await asyncio.sleep(PROGRESS_EVERY)
            await db.flush()
            if db.lost:
                continue
            if (job.cancelled or db.stopping()) and not stopping:  # avisa na hora que viu a ordem
                stopping, last = True, 0.0
            if time.monotonic() - last >= REPORT_EVERY:
                last = time.monotonic()
                say(stop_line(job, db) if stopping else progress_line(job, db))


# ---------------------------------------------------------------- preparação


async def ensure_face_model(cfg: Config) -> None:
    """O modelo de reconhecimento de rosto (SFace, 37 MB) não vem no pacote: baixa uma
    vez para a pasta de dados, conferindo o SHA-256 (o mesmo do instalador do Pi)."""
    from .visao import FACE_ID_MODEL, find_model

    folder = Path(os.environ.get("ZOIO_MODELOS") or cfg.data_dir / "modelos")
    os.environ["ZOIO_MODELOS"] = str(folder)
    if find_model(FACE_ID_MODEL):
        return
    folder.mkdir(parents=True, exist_ok=True)
    target, tmp = folder / FACE_ID_MODEL, folder / (FACE_ID_MODEL + ".part")
    say("Baixando o modelo de reconhecimento de rosto (37 MB, só desta vez)…")
    digest = hashlib.sha256()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600)) as http:
            async with http.get(SFACE_URL) as resp:
                resp.raise_for_status()
                with tmp.open("wb") as fh:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        digest.update(chunk)
                        fh.write(chunk)
        if digest.hexdigest() != SFACE_SHA256:
            raise RuntimeError("o arquivo baixado não confere (SHA-256 diferente)")
        tmp.replace(target)
        say("Modelo de rosto ok.")
    except Exception as exc:
        say(f"Não consegui baixar o modelo de rosto ({exc}). A busca acha as pessoas, mas sem reconhecer rostos.")
    finally:
        tmp.unlink(missing_ok=True)


async def check_dvr(cfg: Config) -> None:
    """Confere o DVR antes de pedir buscas. Fora do ar ou fora de alcance: espera e tenta de
    novo. Usuário ou senha errados: fecha, porque insistir faz o DVR bloquear o usuário."""
    shown = False
    while True:
        try:
            async with dvrip.Connection(cfg.dvr_host, cfg.dvr_port, cfg.dvr_user, cfg.dvr_pass, timeout=15) as conn:
                clock = await conn.clock()
        except Exception as exc:
            reason = erros.dvr(exc, cfg.dvr_host, cfg.dvr_port)
            log.info("DVR: %r", exc)
            if isinstance(exc, dvrip.DVRIPError) and "login" in str(exc):
                raise SystemExit(f"Não consegui entrar no DVR: {reason}.\nO IP, o usuário e a senha do DVR ficam no arquivo pc.env, na pasta do Zóio neste PC.")
            if not shown:
                say(f"Não consegui falar com o DVR: {reason}. Tento de novo a cada {OFFLINE_RETRY:.0f} s.")
                shown = True
            await asyncio.sleep(OFFLINE_RETRY)
            continue
        say(f"DVR ok em {cfg.dvr_host} (relógio do DVR: {clock}).")
        return


@contextlib.contextmanager
def single_instance(path: Path):
    """Um programa por PC: dois pegariam a mesma busca um do outro."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("O Zóio já está aberto neste PC (veja as outras janelas).")
        yield
    finally:
        fh.close()


async def main(cfg: Config) -> None:
    say(f"Zóio {__version__} no PC: análise com {cfg.pessoas_threads} núcleos, dados em {cfg.data_dir}")
    await ensure_face_model(cfg)
    from .visao import Models

    models = Models(cfg.pessoas_threads)
    if not models.face_ready:
        say("Sem o modelo de rostos: as buscas acham as pessoas, mas não reconhecem rostos.")
    await check_dvr(cfg)
    identity = Identity(cfg.data_dir / "aparelho.json")
    name = f"PC da análise ({platform.node() or platform.system() or 'PC'})"[:60]
    async with Server(cfg.pessoas_server, identity, name) as server:
        while True:
            try:
                await server.login()
                break
            except NET_ERRORS as exc:
                say(f"Não consegui falar com o Zóio em {server.base}: {erros.zoio(exc)} Tento de novo em {OFFLINE_RETRY:.0f} s.")
                log.info("entrada no Zóio: %r", exc)
                await asyncio.sleep(OFFLINE_RETRY)
        say(f"Conectado ao Zóio em {server.base}.")
        await PcWorker(cfg, server, models).run()


def run_pc(cfg: Config, verbose: bool = False) -> int:
    """`zoio pessoas pc`: deixa o PC de casa fazendo as buscas marcadas para ele."""
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(errors="replace")  # console antigo do Windows sem algum acento
    if not cfg.pessoas_server:
        print("Falta ZOIO_SERVIDOR no arquivo de configuração: o endereço do app, ex.: https://seu-pi.tailXXXX.ts.net", file=sys.stderr)
        return 2
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(cfg, verbose)
    with single_instance(cfg.data_dir / "pc.lock"):
        try:
            asyncio.run(main(cfg))
        except KeyboardInterrupt:
            say("Parado. Uma busca pela metade continua de onde parou quando você abrir de novo (ou passe para o Pi no app).")
        except Revoked:
            print("Este PC foi revogado no app. Exclua o cadastro dele em Ajustes › Aparelhos e apague o arquivo aparelho.json da pasta de dados para pedir de novo.", file=sys.stderr)
            return 1
        except Refused as exc:
            print(f"O Zóio recusou este PC: {exc}\nO usuário do Tailscale deste PC precisa estar em ZOIO_ALLOWED_USERS no Pi.", file=sys.stderr)
            return 1
        except Outdated:
            print("O Zóio do Pi ainda não tem o modo PC. Atualize o Pi (cd ~/zoio && git pull && sudo ./deploy/install.sh) e abra de novo.", file=sys.stderr)
            return 1
    return 0
