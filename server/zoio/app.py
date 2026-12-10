"""Servidor HTTP do Zóio: app web, API e passagem do vídeo ao vivo do go2rtc."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import __version__, disco
from .alarms import AlarmListener, EventBus
from .clips import Clips
from .config import Config
from .devices import APPROVED, PC_ROLE, PENDING, REVOKED, DeviceError, Devices, normalize_code, portaria_message
from .devices import public as public_device
from .esphome import EspHomeError
from .pessoas import (
    CANCELLED, CANCELLING, DONE, DVR_TIME as PESSOAS_TIME, FAILED as SCAN_FAILED, IMAGE_KINDS, LEASE_HEADER, MAX_WINDOW_HOURS,
    QUEUED, RUNNERS, RUNNING, Pessoas, PessoasError,
)
from .porteiro import FAILED, GATE_ID, GateBusy, GateError, Porteiro
from .push import Notifier
from .store import PORTARIA_KINDS, Store

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
DVR_TIME = "%Y-%m-%d %H:%M:%S"

CFG = "zoio_cfg"
STORE = "zoio_store"
BUS = "zoio_bus"
CLIPS = "zoio_clips"
ALARMS = "zoio_alarms"
NOTIFIER = "zoio_notifier"
HTTP = "zoio_http"
DEVICES = "zoio_devices"
PORTEIRO = "zoio_porteiro"
PESSOAS = "zoio_pessoas"
BG_TASKS = "zoio_bg_tasks"

SESSION_COOKIE = "zoio_sessao"

# Caminhos do go2rtc liberados pelo Zóio. A interface de administração
# dele (que permite criar fontes novas) nunca é exposta.
LIVE_PATHS = {
    "video-rtc.js": "/video-rtc.js",
    "video-stream.js": "/video-stream.js",
    "ws": "/api/ws",
    "stream.m3u8": "/api/stream.m3u8",
}
LIVE_HLS = re.compile(r"^hls/[\w.-]+$")

TALK_PATH = "/api/portaria/conversa"
PC_API = "/api/pessoas/pc/"
TALK_QUEUE = 25  # pedaços de áudio da placa esperando o app (~0,5 s); passou disso, sai o mais velho
WEBSOCKETS = {"/live/ws", TALK_PATH}


# ---------------------------------------------------------------- segurança


def current_user(request: web.Request) -> str | None:
    """Usuário do Tailscale, informado pelo `tailscale serve` em cada pedido."""
    login = request.headers.get("Tailscale-User-Login")
    return login.lower() if login else None


# Liberados sem sessão: a "casca" do app e o necessário para um aparelho se cadastrar e entrar.
PUBLIC_PATHS = {"/", "/sw.js", "/manifest.webmanifest", "/api/devices/me", "/api/devices/register", "/api/devices/challenge", "/api/devices/login"}
HLS_ID = re.compile(r"^[0-9A-Za-z]{8}$")


def is_public(request: web.Request) -> bool:
    path = request.path
    if path in PUBLIC_PATHS or path.startswith("/web/"):
        return True
    # No iPhone antigo (sem MSE), o player nativo busca a lista e os segmentos HLS
    # sozinho, a partir de uma lista em data: URL, e nem sempre manda o cookie. Esses
    # endereços só existem depois que um aparelho aprovado abriu o WebSocket, e
    # carregam um id aleatório de ~47 bits gerado pelo go2rtc para aquela sessão.
    if path.startswith("/live/hls/") and HLS_ID.match(request.query.get("id", "")):
        return True
    return False


def pc_allowed(request: web.Request) -> bool:
    """O aparelho do PC da análise só alcança o modo PC (e entrar e sair)."""
    return request.path.startswith(PC_API) or request.path == "/api/devices/logout" or is_public(request)


SAFE_HOST = re.compile(r"^[A-Za-z0-9.\-]+(:\d+)?$")


def content_security_policy(request: web.Request) -> str:
    host = request.host if SAFE_HOST.match(request.host or "") else None
    connect = f"connect-src 'self' wss://{host} ws://{host}" if host else "connect-src 'self'"
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",  # o player do go2rtc injeta um <style>
            "img-src 'self' data: blob:",
            "media-src 'self' data: blob:",  # MSE usa blob:, o HLS do iPhone usa data:
            connect,
            "worker-src 'self'",
            "manifest-src 'self'",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


DISK_FULL_TEXT = "O cartão do Pi está cheio: libere espaço no Pi e tente de novo (veja Ajustes › Servidor)."


@web.middleware
async def disk_full(request: web.Request, handler):
    """Cartão cheio: o banco e os arquivos não gravam. Responde 507 com um recado claro
    (o app mostra; o PC da análise espera), em vez de um erro 500 sem explicação."""
    try:
        return await handler(request)
    except Exception as exc:
        if not disco.is_full(exc):
            raise
        disco.rollback(request.app[STORE].db)
        log.error("cartão cheio ao atender %s: %s", request.path, exc)
        raise web.HTTPInsufficientStorage(text=DISK_FULL_TEXT)


@web.middleware
async def security(request: web.Request, handler):
    cfg = request.app[CFG]
    if cfg.allowed_users and current_user(request) not in cfg.allowed_users:
        raise web.HTTPForbidden(text="Aparelho ou usuário não autorizado no Zóio.")
    # Bloqueia pedidos vindos de outros sites (CSRF e WebSocket entre origens).
    origin = request.headers.get("Origin")
    if origin and (request.method not in ("GET", "HEAD") or request.path in WEBSOCKETS):
        if urlsplit(origin).netloc != request.host:
            raise web.HTTPForbidden(text="Origem não permitida.")
    request["session"] = None
    if cfg.device_approval:
        session = request.app[DEVICES].session(request.cookies.get(SESSION_COOKIE))
        request["session"] = session
        if session is None and not is_public(request):
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "aparelho_nao_autorizado"}),
                content_type="application/json",
            )
        if session is not None and session.device.get("role") == PC_ROLE and not pc_allowed(request):
            raise web.HTTPForbidden(text="O PC da análise só usa os pedidos do modo PC.")
    resp = await handler(request)
    if request.path.startswith("/web/"):
        resp.headers.setdefault("Cache-Control", "no-cache")  # confere com o Pi antes de usar a cópia guardada
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Content-Security-Policy", content_security_policy(request))
    return resp


def current_device(request: web.Request) -> dict | None:
    session = request.get("session")
    return session.device if session else None


def require_admin(request: web.Request) -> dict:
    device = current_device(request)
    if not request.app[CFG].device_approval:
        raise web.HTTPNotFound(text="aprovação de aparelhos desligada")
    if device is None or not device["admin"]:
        raise web.HTTPForbidden(text="só um aparelho administrador pode fazer isso")
    return device


async def json_body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="JSON inválido")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="JSON inválido")
    return body


# ---------------------------------------------------------------- páginas


async def index(request: web.Request) -> web.Response:
    # A versão no endereço do CSS e do JS faz o navegador largar a cópia antiga
    # depois de uma atualização (sem isso a página nova vinha com o estilo velho).
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    for asset in ("/web/app.css", "/web/app.js"):
        html = html.replace(f'"{asset}"', f'"{asset}?v={__version__}"')
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})


async def service_worker(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB_DIR / "sw.js", headers={"Cache-Control": "no-cache", "Content-Type": "text/javascript"})


async def manifest(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB_DIR / "manifest.webmanifest", headers={"Content-Type": "application/manifest+json"})


# ---------------------------------------------------------------- API

CAMERA_NAME_MAX = 40


def public_camera(c) -> dict:
    return {"number": c.number, "name": c.name, "default_name": c.default_name, "hidden": c.hidden, "main": c.main, "sub": c.sub}


def apply_camera_settings(cfg: Config, store: Store) -> None:
    """Nome e "ocultar" escolhidos no app valem por cima do zoio.env."""
    settings = store.camera_settings()
    for c in cfg.cameras:
        s = settings.get(c.number) or {}
        c.name = s.get("name") or c.default_name
        c.hidden = bool(s.get("hidden"))


async def api_config(request: web.Request) -> web.Response:
    cfg = request.app[CFG]
    notifier = request.app.get(NOTIFIER)
    return web.json_response(
        {
            "version": __version__,
            "user": current_user(request),
            "cameras": [public_camera(c) for c in cfg.cameras],
            "aspect": cfg.video_aspect,
            "push_key": notifier.vapid.public_key if notifier else None,
            "device_approval": cfg.device_approval,
            "device": public_device(current_device(request), current_device(request)["id"]) if current_device(request) else None,
            "portaria": request.app[PORTEIRO].public(allowed=bool((current_device(request) or {}).get("gate"))),
        }
    )


async def api_status(request: web.Request) -> web.Response:
    alarms = request.app.get(ALARMS)
    go2rtc_ok = False
    try:
        async with request.app[HTTP].get(request.app[CFG].go2rtc_url + "/api", timeout=aiohttp.ClientTimeout(total=3)) as r:
            go2rtc_ok = r.status == 200
    except (aiohttp.ClientError, asyncio.TimeoutError):
        pass
    return web.json_response(
        {
            "live": go2rtc_ok,
            "alerts": bool(alarms and alarms.connected),
            "alerts_error": alarms.last_error if alarms else "alertas desligados",
            "last_event_at": alarms.last_event_at if alarms else None,
            "portaria": request.app[PORTEIRO].enabled,
            "portaria_online": request.app[PORTEIRO].online,
            "portaria_error": request.app[PORTEIRO].last_error,
            "portaria_wifi": request.app[PORTEIRO].wifi_dbm,
            "disk": disco.status(request.app[CFG].data_dir, request.app[CFG].min_free),
            "time": time.time(),
        }
    )


def _int(request: web.Request, name: str, default: int | None = None) -> int | None:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise web.HTTPBadRequest(text=f"{name} inválido")


async def api_events(request: web.Request) -> web.Response:
    cfg = request.app[CFG]
    rows = request.app[STORE].events(
        limit=_int(request, "limit", 100),
        before_id=_int(request, "before"),
        camera=_int(request, "camera"),
        status=None if request.query.get("all") else "Start",
    )
    names = {c.number: c.name for c in cfg.cameras}
    hidden = {c.number for c in cfg.cameras if c.hidden}
    rows = [r for r in rows if r["camera"] not in hidden or r["kind"] in PORTARIA_KINDS]
    for r in rows:
        r["name"] = names.get(r["camera"], f"Câmera {r['camera']}")
    return web.json_response(rows)


async def api_event_stream(request: web.Request) -> web.StreamResponse:
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    await resp.prepare(request)
    bus = request.app[BUS]
    q = bus.subscribe()
    try:
        await resp.write(b"retry: 5000\n\n")
        while True:
            try:
                item = await asyncio.wait_for(q.get(), 25)
                if item.get("type") == "device" and not (current_device(request) or {}).get("admin"):
                    continue
                await resp.write(f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode())
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        bus.unsubscribe(q)
    return resp


def _camera_or_404(request: web.Request, number: int | None):
    cam = request.app[CFG].camera(number or 0)
    if cam is None:
        raise web.HTTPNotFound(text="câmera não encontrada")
    return cam


async def api_camera_update(request: web.Request) -> web.Response:
    """Só o administrador troca o nome ou esconde uma câmera; vale para todos os aparelhos."""
    require_admin(request)
    cam = _camera_or_404(request, int(request.match_info["number"]))
    body = await json_body(request)
    name = body.get("name", cam.name if cam.name != cam.default_name else "")
    hidden = body.get("hidden", cam.hidden)
    if not isinstance(name, str) or not isinstance(hidden, bool):
        raise web.HTTPBadRequest(text="nome ou ocultar inválido")
    name = " ".join(name.split())
    if len(name) > CAMERA_NAME_MAX:
        raise web.HTTPBadRequest(text=f"nome com mais de {CAMERA_NAME_MAX} letras")
    store = request.app[STORE]
    store.set_camera_settings(cam.number, name if name and name != cam.default_name else None, hidden)
    apply_camera_settings(request.app[CFG], store)
    request.app[BUS].publish({"type": "cameras"})
    return web.json_response(public_camera(cam))


async def api_recordings(request: web.Request) -> web.Response:
    cam = _camera_or_404(request, _int(request, "camera"))
    try:
        day = date.fromisoformat(request.query.get("date", date.today().isoformat()))
    except ValueError:
        raise web.HTTPBadRequest(text="data inválida (use AAAA-MM-DD)")
    begin = datetime.combine(day, datetime.min.time())
    end = begin + timedelta(days=1) - timedelta(seconds=1)
    try:
        items = await request.app[CLIPS].search(cam.number, begin.strftime(DVR_TIME), end.strftime(DVR_TIME))
    except Exception as exc:
        log.warning("busca de gravações falhou: %s", exc)
        raise web.HTTPBadGateway(text=f"Não consegui falar com o DVR: {exc}")
    items.sort(key=lambda x: x["begin"], reverse=True)
    return web.json_response(items)


def _dvr_time(value) -> str:
    try:
        return datetime.strptime(str(value), DVR_TIME).strftime(DVR_TIME)
    except ValueError:
        raise web.HTTPBadRequest(text="horário inválido")


async def api_clip_create(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="JSON inválido")
    cam = _camera_or_404(request, int(body.get("camera") or 0))
    filename = str(body.get("file", ""))
    # Nomes do DVR são caminhos como /idea0/2026-10-26/001/12.00.00-13.00.00[R][@1a2][0].h264
    if not filename.startswith("/") or ".." in filename or len(filename) > 256:
        raise web.HTTPBadRequest(text="arquivo inválido")
    size = body.get("size")
    job = request.app[CLIPS].request(cam.number, filename, _dvr_time(body.get("begin")), _dvr_time(body.get("end")), int(size) if size else None)
    return web.json_response(job.public())


async def api_clip_get(request: web.Request) -> web.Response:
    job = request.app[CLIPS].jobs.get(request.match_info["id"])
    if job is None:
        raise web.HTTPNotFound(text="clipe não encontrado")
    return web.json_response(job.public())


async def api_clip_video(request: web.Request) -> web.FileResponse:
    job_id = request.match_info["id"]
    if not re.fullmatch(r"[0-9a-f]{16}", job_id):
        raise web.HTTPNotFound()
    path = request.app[CLIPS].path(job_id)
    if not path.exists():
        raise web.HTTPNotFound(text="clipe não encontrado")
    disposition = "attachment" if request.query.get("download") else "inline"
    return web.FileResponse(path, headers={"Content-Disposition": f'{disposition}; filename="zoio-{job_id}.mp4"', "Cache-Control": "private, max-age=86400"})


async def api_push_subscribe(request: web.Request) -> web.Response:
    if NOTIFIER not in request.app:
        raise web.HTTPServiceUnavailable(text="notificações desligadas")
    body = await json_body(request)
    sub = body.get("subscription") or {}
    endpoint = str(sub.get("endpoint", ""))
    keys = sub.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise web.HTTPBadRequest(text="inscrição inválida")
    try:
        cameras = [int(c) for c in body.get("cameras") or []] or None
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="câmeras inválidas")
    device = current_device(request)
    request.app[STORE].save_subscription(
        {"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}},
        current_user(request),
        cameras,
        device["id"] if device else None,
    )
    return web.json_response({"ok": True})


async def api_push_unsubscribe(request: web.Request) -> web.Response:
    body = await json_body(request)
    request.app[STORE].delete_subscription(str(body.get("endpoint", "")))
    return web.json_response({"ok": True})


async def api_push_test(request: web.Request) -> web.Response:
    notifier = request.app.get(NOTIFIER)
    if notifier is None:
        raise web.HTTPServiceUnavailable(text="notificações desligadas")
    body = await json_body(request)
    endpoint = (body.get("subscription") or {}).get("endpoint")
    sub = next((s["sub"] for s in request.app[STORE].subscriptions() if s["sub"]["endpoint"] == endpoint), None)
    if sub is None:
        raise web.HTTPNotFound(text="este aparelho não está inscrito")
    payload = json.dumps({"title": "Zóio", "body": "Notificações funcionando neste aparelho.", "tag": "teste"}).encode()
    ok = await notifier.send(sub, payload)
    return web.json_response({"ok": ok})


# ---------------------------------------------------------------- aparelhos


def _devices(request: web.Request) -> Devices:
    if not request.app[CFG].device_approval:
        raise web.HTTPNotFound(text="aprovação de aparelhos desligada")
    return request.app[DEVICES]


async def api_device_me(request: web.Request) -> web.Response:
    device = current_device(request)
    return web.json_response(
        {
            "required": request.app[CFG].device_approval,
            "device": public_device(device, device["id"]) if device else None,
            "has_admin": request.app[DEVICES].admin_count() > 0 if request.app[CFG].device_approval else None,
            "pc_mode": True,  # o programa do PC confere isto antes de se cadastrar (veja pc.py)
        }
    )


async def api_device_register(request: web.Request) -> web.Response:
    devices = _devices(request)
    body = await json_body(request)
    try:
        role = PC_ROLE if body.get("role") == PC_ROLE else None  # o programa do PC se apresenta assim
        device, created = devices.register(body.get("public_key"), str(body.get("name", "")), current_user(request), request.headers.get("User-Agent"), role)
    except DeviceError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    if device["status"] == REVOKED:
        return web.json_response({"status": REVOKED}, status=403)
    if created:
        log.info("aparelho novo pedindo acesso: %s (%s)", device["name"], device["code"])
        request.app[BUS].publish({"type": "device", "status": PENDING, "id": device["id"], "name": device["name"], "code": device["code"]})
        notifier = request.app.get(NOTIFIER)
        if notifier:
            task = asyncio.create_task(notifier.device_request(device["name"], device["code"]))
            request.app[BG_TASKS].add(task)
            task.add_done_callback(request.app[BG_TASKS].discard)
    return web.json_response({"id": device["id"], "code": device["code"], "status": device["status"]})


async def api_device_challenge(request: web.Request) -> web.Response:
    try:
        return web.json_response({"nonce": _devices(request).challenge()})
    except DeviceError as exc:
        raise web.HTTPTooManyRequests(text=str(exc))


async def api_device_login(request: web.Request) -> web.Response:
    devices = _devices(request)
    body = await json_body(request)
    try:
        device = devices.verify(str(body.get("id", "")), str(body.get("nonce", "")), str(body.get("signature", "")))
    except LookupError:
        return web.json_response({"status": "unknown"}, status=404)
    except DeviceError as exc:
        return web.json_response({"status": "invalid", "error": str(exc)}, status=401)
    if device["status"] != APPROVED:
        # Assinatura válida, mas sem acesso ainda: responde 200 sem sessão (o app consulta em loop).
        return web.json_response({"status": device["status"], "code": device["code"]})
    token = devices.open_session(device["id"])
    resp = web.json_response({"status": APPROVED, "device": public_device(device, device["id"])})
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=devices.session_seconds,
        path="/",
        secure=True,
        httponly=True,
        samesite="Strict",
    )
    return resp


async def api_device_logout(request: web.Request) -> web.Response:
    session = request.get("session")
    if session:
        request.app[DEVICES].close_session(session.token_hash)
    resp = web.json_response({"ok": True})
    resp.del_cookie(SESSION_COOKIE, path="/")
    return resp


async def api_device_rename(request: web.Request) -> web.Response:
    device = current_device(request)
    if device is None:
        raise web.HTTPNotFound(text="aprovação de aparelhos desligada")
    body = await json_body(request)
    name = " ".join(str(body.get("name", "")).split())[:60]
    if not name:
        raise web.HTTPBadRequest(text="nome vazio")
    request.app[STORE].update_device(device["id"], name=name)
    return web.json_response({"ok": True, "name": name})


async def api_device_list(request: web.Request) -> web.Response:
    me = require_admin(request)
    order = {PENDING: 0, APPROVED: 1, REVOKED: 2}
    items = sorted(request.app[STORE].devices(), key=lambda d: (order.get(d["status"], 3), -d["created_at"]))
    return web.json_response([public_device(d, me["id"]) for d in items])


def _target_device(request: web.Request) -> dict:
    device = request.app[STORE].device(request.match_info["id"])
    if device is None:
        raise web.HTTPNotFound(text="aparelho não encontrado")
    return device


async def api_device_approve(request: web.Request) -> web.Response:
    """Aprova pelo código que aparece na tela do aparelho novo.

    Aprovar pelo código (e não por um item da lista) garante que quem aprova
    está olhando para o aparelho certo: um intruso que se cadastrar com o
    mesmo nome terá outro código.
    """
    me = require_admin(request)
    body = await json_body(request)
    code = normalize_code(str(body.get("code", "")))
    target = next((d for d in request.app[STORE].devices(status=PENDING) if normalize_code(d["code"]) == code), None) if code else None
    if target is None:
        raise web.HTTPNotFound(text="nenhum aparelho aguardando com esse código")
    device = request.app[DEVICES].approve(target["id"], admin=bool(body.get("admin")), by=me["id"], gate=bool(body["gate"]) if "gate" in body else None)
    request.app[BUS].publish({"type": "device", "status": APPROVED, "id": device["id"], "name": device["name"], "code": device["code"]})
    return web.json_response(public_device(device, me["id"]))


async def api_device_revoke(request: web.Request) -> web.Response:
    me = require_admin(request)
    target = _target_device(request)
    devices = request.app[DEVICES]
    if target["admin"] and target["status"] == APPROVED and devices.admin_count() <= 1:
        raise web.HTTPConflict(text="este é o único administrador; aprove outro antes (ou use o Pi)")
    device = devices.revoke(target["id"])
    request.app[BUS].publish({"type": "device", "status": REVOKED, "id": device["id"], "name": device["name"], "code": device["code"]})
    return web.json_response(public_device(device, me["id"]))


async def api_device_delete(request: web.Request) -> web.Response:
    require_admin(request)
    target = _target_device(request)
    if target["status"] == APPROVED:
        raise web.HTTPConflict(text="revogue o aparelho antes de excluir")
    request.app[DEVICES].delete(target["id"])
    return web.json_response({"ok": True})


async def api_device_gate(request: web.Request) -> web.Response:
    me = require_admin(request)
    target = _target_device(request)
    body = await json_body(request)
    try:
        device = request.app[DEVICES].set_gate(target["id"], bool(body.get("allow")))
    except DeviceError as exc:
        raise web.HTTPConflict(text=str(exc))
    return web.json_response(public_device(device, me["id"]))


async def api_device_house(request: web.Request) -> web.Response:
    """Casa do aparelho, para a campainha: `{"house": 2}`, ou `null` para receber todas."""
    me = require_admin(request)
    target = _target_device(request)
    body = await json_body(request)
    house = body.get("house")
    if house is not None and (isinstance(house, bool) or not isinstance(house, int)):
        raise web.HTTPBadRequest(text="casa inválida")
    try:
        device = request.app[DEVICES].set_house(target["id"], house)
    except DeviceError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    return web.json_response(public_device(device, me["id"]))


# ---------------------------------------------------------------- pessoas nas gravações
# Tudo só para aparelho administrador: são fotos e rostos de quem passou na frente de casa.

PHOTO_MAX = 8 * 1024 * 1024
PHOTO_TYPES = (b"\xff\xd8\xff", b"\x89PNG")


def _pessoas(request: web.Request) -> Pessoas:
    require_admin(request)
    return request.app[PESSOAS]


def _path_id(request: web.Request, name: str = "id") -> int:
    raw = request.match_info[name]
    if not raw.isdigit():
        raise web.HTTPNotFound()
    return int(raw)


def _pessoas_error(exc: PessoasError) -> web.HTTPException:
    text = str(exc)
    return web.HTTPNotFound(text=text) if "não encontrad" in text else web.HTTPBadRequest(text=text)


PC_PUBLIC = ("online", "name", "version", "threads", "cpus", "faces", "system", "scan", "at")


async def api_pessoas(request: web.Request) -> web.Response:
    db = _pessoas(request)
    db.release_stale()
    # pi: o Pi também analisa buscas (desligado por padrão: só o PC de casa analisa)
    return web.json_response({"worker": db.worker_status(), "pc": _pc_public(db), "pi": db.pi_enabled(), "buscas": db.scans(), "procuradas": db.people()})


async def api_pessoas_settings(request: web.Request) -> web.Response:
    """Onde analisar: `{"pi": true}` deixa o Pi analisar também; `false` (o padrão) manda
    todas as buscas para o PC de casa, inclusive as da fila do Pi e a que ele está fazendo."""
    db = _pessoas(request)
    body = await json_body(request)
    if not isinstance(body.get("pi"), bool):
        raise web.HTTPBadRequest(text="informe pi: true ou false")
    db.set_pi_enabled(body["pi"])
    log.info("análise no Pi %s", "ligada" if body["pi"] else "desligada")
    return web.json_response({"pi": db.pi_enabled()})


async def api_pessoas_scan_create(request: web.Request) -> web.Response:
    db = _pessoas(request)
    me = current_device(request)
    body = await json_body(request)
    cameras = body.get("cameras")
    if not isinstance(cameras, list) or not all(isinstance(c, int) and not isinstance(c, bool) for c in cameras):
        raise web.HTTPBadRequest(text="câmeras inválidas")
    for c in cameras:
        _camera_or_404(request, c)
    min_stay = body.get("min_stay", 15)
    if isinstance(min_stay, bool) or not isinstance(min_stay, int):
        raise web.HTTPBadRequest(text="tempo mínimo inválido")
    runner = body.get("runner") or None  # sem dizer: o PC de casa (ou o Pi, se a análise no Pi estiver ligada)
    if runner is not None and runner not in RUNNERS:
        raise web.HTTPBadRequest(text="escolha onde processar: pi ou pc")
    try:
        scan = db.create_scan(cameras, body.get("begin"), body.get("end"), min_stay, by=me["name"] if me else None, runner=runner)
    except PessoasError as exc:
        raise _pessoas_error(exc)
    return web.json_response(scan)


async def api_pessoas_scan_move(request: web.Request) -> web.Response:
    """Passa a busca para o PC ou para o Pi (`{"runner": "pc"}`). Rodando, continua de onde parou."""
    db = _pessoas(request)
    body = await json_body(request)
    try:
        return web.json_response(db.move_scan(_path_id(request), str(body.get("runner") or "")))
    except PessoasError as exc:
        raise _pessoas_error(exc)


def _pc_public(db: Pessoas) -> dict:
    pc = db.pc_status()
    return {k: pc.get(k) for k in PC_PUBLIC}


async def api_pessoas_scan(request: web.Request) -> web.Response:
    db = _pessoas(request)
    db.release_stale()
    scan = db.scan(_path_id(request))
    if scan is None:
        raise web.HTTPNotFound(text="busca não encontrada")
    # worker_online: com o serviço do Pi fora do ar, a busca do Pi não anda (o app avisa na própria busca)
    # disk: com o cartão do Pi cheio, a busca espera (no Pi) ou as pessoas achadas esperam no PC
    cfg = request.app[CFG]
    return web.json_response({
        **scan, "pc": _pc_public(db), "pi": db.pi_enabled(), "worker_online": db.worker_status()["online"], "disk": disco.status(cfg.data_dir, cfg.min_free),
    })


async def api_pessoas_scan_timeline(request: web.Request) -> web.Response:
    db = _pessoas(request)
    scan_id = _path_id(request)
    if db.scan(scan_id) is None:
        raise web.HTTPNotFound(text="busca não encontrada")
    return web.json_response(db.timeline(scan_id))


async def api_pessoas_scan_stop(request: web.Request) -> web.Response:
    try:
        return web.json_response(_pessoas(request).cancel_scan(_path_id(request)))
    except PessoasError as exc:
        raise _pessoas_error(exc)


async def api_pessoas_scan_delete(request: web.Request) -> web.Response:
    try:
        _pessoas(request).delete_scan(_path_id(request))
    except PessoasError as exc:
        raise _pessoas_error(exc)
    return web.json_response({"ok": True})


async def api_pessoas_passages(request: web.Request) -> web.Response:
    db = _pessoas(request)
    scan_id = _path_id(request)
    if db.scan(scan_id) is None:
        raise web.HTTPNotFound(text="busca não encontrada")
    which = request.query.get("filtro", "paradas")
    if which not in ("paradas", "todas", "rostos"):
        raise web.HTTPBadRequest(text="filtro inválido")
    order = request.query.get("ordem", "hora")
    items = db.passages(scan_id, which, _int(request, "camera"), order, _int(request, "limit", 300), _int(request, "offset", 0))
    return web.json_response(items)


async def api_pessoas_passage(request: web.Request) -> web.Response:
    item = _pessoas(request).passage(_path_id(request))
    if item is None:
        raise web.HTTPNotFound(text="passagem não encontrada")
    return web.json_response(item)


async def api_pessoas_passage_file(request: web.Request) -> web.FileResponse:
    db = _pessoas(request)
    passage_id = _path_id(request)
    kind = request.match_info["kind"]
    if kind not in IMAGE_KINDS:
        raise web.HTTPNotFound()
    path = db.passage_path(passage_id, kind)
    if not path.exists():
        raise web.HTTPNotFound(text="imagem não encontrada")
    return web.FileResponse(path, headers={"Content-Type": "image/jpeg", "Cache-Control": "private, max-age=86400"})


async def api_pessoas_passage_video(request: web.Request) -> web.FileResponse:
    db = _pessoas(request)
    passage_id = _path_id(request)
    path = db.passage_path(passage_id, "video")
    if not path.exists():
        raise web.HTTPNotFound(text="vídeo não encontrado")
    disposition = "attachment" if request.query.get("download") else "inline"
    return web.FileResponse(path, headers={"Content-Disposition": f'{disposition}; filename="zoio-pessoa-{passage_id}.mp4"', "Cache-Control": "private, max-age=86400"})


async def api_pessoas_similar(request: web.Request) -> web.Response:
    try:
        return web.json_response(_pessoas(request).similar(_path_id(request)))
    except PessoasError as exc:
        raise _pessoas_error(exc)


async def api_pessoas_passage_person(request: web.Request) -> web.Response:
    """'É a fulana': junta a passagem a uma pessoa procurada (ou cria uma com o nome)."""
    db = _pessoas(request)
    passage_id = _path_id(request)
    body = await json_body(request)
    try:
        person_id = body.get("procurada")
        if person_id is None:
            person_id = db.create_person(str(body.get("name") or ""))["id"]
        elif isinstance(person_id, bool) or not isinstance(person_id, int):
            raise web.HTTPBadRequest(text="pessoa inválida")
        return web.json_response(db.person_from_passage(person_id, passage_id))
    except PessoasError as exc:
        raise _pessoas_error(exc)


async def api_pessoas_person_create(request: web.Request) -> web.Response:
    db = _pessoas(request)
    body = await json_body(request)
    try:
        return web.json_response(db.create_person(str(body.get("name") or "")))
    except PessoasError as exc:
        raise _pessoas_error(exc)


async def api_pessoas_person(request: web.Request) -> web.Response:
    person = _pessoas(request).person(_path_id(request))
    if person is None:
        raise web.HTTPNotFound(text="pessoa não encontrada")
    return web.json_response(person)


async def api_pessoas_person_rename(request: web.Request) -> web.Response:
    db = _pessoas(request)
    body = await json_body(request)
    try:
        return web.json_response(db.rename_person(_path_id(request), str(body.get("name") or "")))
    except PessoasError as exc:
        raise _pessoas_error(exc)


async def api_pessoas_person_delete(request: web.Request) -> web.Response:
    db = _pessoas(request)
    person_id = _path_id(request)
    if db.person(person_id) is None:
        raise web.HTTPNotFound(text="pessoa não encontrada")
    db.delete_person(person_id)
    return web.json_response({"ok": True})


async def api_pessoas_photo_upload(request: web.Request) -> web.Response:
    """A foto vem crua no corpo (o app já diminui para no máximo 1600 px)."""
    db = _pessoas(request)
    person_id = _path_id(request)
    if db.person(person_id) is None:
        raise web.HTTPNotFound(text="pessoa não encontrada")
    if request.content_length and request.content_length > PHOTO_MAX:
        raise web.HTTPRequestEntityTooLarge(max_size=PHOTO_MAX, actual_size=request.content_length, text="foto grande demais (máximo 8 MB)")
    data = bytearray()
    async for chunk in request.content.iter_chunked(64 * 1024):
        data += chunk
        if len(data) > PHOTO_MAX:
            raise web.HTTPRequestEntityTooLarge(max_size=PHOTO_MAX, actual_size=len(data), text="foto grande demais (máximo 8 MB)")
    if not data.startswith(PHOTO_TYPES):
        raise web.HTTPBadRequest(text="envie uma foto JPEG ou PNG")
    try:
        return web.json_response(db.add_photo(person_id, bytes(data)))
    except PessoasError as exc:
        raise _pessoas_error(exc)


async def api_pessoas_photo(request: web.Request) -> web.FileResponse:
    db = _pessoas(request)
    path = db.photo_path(_path_id(request))
    if not path.exists():
        raise web.HTTPNotFound(text="foto não encontrada")
    return web.FileResponse(path, headers={"Content-Type": "image/jpeg", "Cache-Control": "private, max-age=86400"})


async def api_pessoas_photo_delete(request: web.Request) -> web.Response:
    db = _pessoas(request)
    photo_id = _path_id(request)
    if db.photo(photo_id) is None:
        raise web.HTTPNotFound(text="foto não encontrada")
    db.delete_photo(photo_id)
    return web.json_response({"ok": True})


async def api_pessoas_matches(request: web.Request) -> web.Response:
    db = _pessoas(request)
    person_id = _path_id(request)
    if db.person(person_id) is None:
        raise web.HTTPNotFound(text="pessoa não encontrada")
    return web.json_response(db.matches(person_id))


# ---------------------------------------------------------------- modo PC
# O programa do PC de casa (pc.py) faz a análise pesada no lugar do Pi. Ele entra
# como um aparelho com o papel "pc" e só alcança estes pedidos (veja pc_allowed).
# Cada pedido sobre uma busca leva o "contrato" (lease) recebido ao pegá-la: se a
# busca foi tirada do PC (passada para o Pi, ou parada com o PC desligado), um PC
# atrasado recebe 409 e para, sem misturar resultados.

PC_DATA_MAX = 64 * 1024
PC_IMAGE_MAX = 4 * 1024 * 1024
PC_VIDEO_MAX = 300 * 1024 * 1024
PC_STATUS_FIELDS = {"version": str, "threads": int, "cpus": int, "faces": bool, "system": str}


def _pc_device(request: web.Request) -> dict:
    if not request.app[CFG].device_approval:
        raise web.HTTPNotFound(text="aprovação de aparelhos desligada")
    device = current_device(request)
    if device is None or device.get("role") != PC_ROLE:
        raise web.HTTPForbidden(text="só o PC da análise usa este pedido")
    return device


def _pc_scan(request: web.Request) -> tuple[Pessoas, dict, int]:
    """Aparelho do PC, a busca e o contrato conferido."""
    device = _pc_device(request)
    db = request.app[PESSOAS]
    scan_id = _path_id(request)
    lease = request.headers.get(LEASE_HEADER, "")
    current = db.scan_lease(scan_id)
    if not lease or not current or not secrets.compare_digest(lease, current):
        raise web.HTTPConflict(text=json.dumps({"error": "busca_tirada_do_pc"}), content_type="application/json")
    return db, device, scan_id


def _pc_info(body: dict) -> dict:
    out = {}
    for key, kind in PC_STATUS_FIELDS.items():
        value = body.get(key)
        if isinstance(value, kind) and (kind is bool or not isinstance(value, bool)):
            out[key] = value[:40] if isinstance(value, str) else value
    return out


async def api_pc_take(request: web.Request) -> web.Response:
    """O PC pede trabalho (e avisa que está ligado). Sem busca para ele: `{"scan": null}`."""
    device = _pc_device(request)
    db = request.app[PESSOAS]
    body = await json_body(request)
    if db.pc_busy_elsewhere(device["id"]):
        return web.json_response({"scan": None, "busy": True})
    db.set_pc_status(device=device["id"], name=device["name"], scan=None, **_pc_info(body))
    got = db.pc_take()
    if got is None:
        return web.json_response({"scan": None})
    scan, lease = got
    db.set_pc_status(scan=scan["id"])
    log.info("busca %d com o PC (%s)", scan["id"], device["name"])
    return web.json_response({"scan": scan, "lease": lease, "aspect": request.app[CFG].video_aspect})


def _number(value, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        return None
    return float(value)


async def api_pc_progress(request: web.Request) -> web.Response:
    """Andamento da busca no PC (a cada ~2 s). A resposta diz se é para parar ou passar a vez."""
    db, device, scan_id = _pc_scan(request)
    body = await json_body(request)
    state, runner = db.scan_control(scan_id)
    try:
        if state in (RUNNING, CANCELLING):
            fields: dict = {}
            progress = _number(body.get("progress"), 0, 1)
            if progress is not None:
                fields["progress"] = round(progress, 4)
            if isinstance(body.get("detail"), dict):
                fields["detail"] = body["detail"]
            if fields:
                db.update_scan(scan_id, **fields)
        db.set_pc_status(device=device["id"], name=device["name"], scan=scan_id)
    except Exception as exc:
        if not disco.is_full(exc):
            raise
        # Cartão cheio: o andamento não grava, mas a ordem de parar ou passar a vez tem que chegar ao PC.
        disco.rollback(request.app[STORE].db)
        log.warning("cartão cheio: o andamento do PC não foi gravado (%s)", exc)
    return web.json_response({"state": state, "runner": runner})


def _b64(value, sizes: tuple[int, int], what: str) -> bytes:
    try:
        raw = base64.b64decode(str(value), validate=True)
    except (binascii.Error, ValueError):
        raise web.HTTPBadRequest(text=f"passagem inválida: {what}")
    if not sizes[0] <= len(raw) <= sizes[1] or len(raw) % 4:
        raise web.HTTPBadRequest(text=f"passagem inválida: {what}")
    return raw


def _pc_passage(data, scan: dict) -> tuple[int, dict, list[tuple[float, bytes]]]:
    """Confere a passagem que veio do PC e monta as colunas do banco."""

    def bad(what: str):
        raise web.HTTPBadRequest(text=f"passagem inválida: {what}")

    if not isinstance(data, dict):
        bad("formato")
    camera = data.get("camera")
    if isinstance(camera, bool) or not isinstance(camera, int) or camera not in scan["cameras"]:
        bad("câmera")
    times = {}
    for key in ("begin", "end"):
        try:
            times[key] = datetime.strptime(str(data.get(key)), PESSOAS_TIME)
        except ValueError:
            bad(key)
    if times["end"] < times["begin"]:
        bad("horário")
    fields: dict = {"begin": times["begin"].strftime(PESSOAS_TIME), "end": times["end"].strftime(PESSOAS_TIME)}
    for key, low, high in (("seconds", 0, MAX_WINDOW_HOURS * 3600), ("score", 0, 1)):
        value = _number(data.get(key), low, high)
        if value is None:
            bad(key)
        fields[key] = value
    for key, low, high in (("sightings", 1, 10**6), ("clip", 0, 2)):
        value = data.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            bad(key)
        fields[key] = value
    for key in ("stayed", "still", "night"):
        fields[key] = int(bool(data.get(key)))
    box = data.get("box")
    if box is not None:
        if not isinstance(box, list) or len(box) != 4 or any(_number(v, -1e5, 1e5) is None for v in box):
            bad("caixa")
        box = json.dumps([round(float(v), 1) for v in box])
    fields["box"] = box
    fields["appearance"] = _b64(data["appearance"], (4, 4096), "roupa") if data.get("appearance") else None
    info = data.get("file")
    if info is not None:
        if not isinstance(info, dict):
            bad("arquivo")
        info = json.dumps({k: str(info.get(k))[:200] if info.get(k) is not None else None for k in ("FileName", "BeginTime", "EndTime", "FileLength")})
    fields["file"] = info
    faces = data.get("faces") or []
    if not isinstance(faces, list) or len(faces) > 5:
        bad("rostos")
    out = []
    for f in faces:
        if not isinstance(f, dict):
            bad("rosto")
        quality = _number(f.get("quality"), 0, 100)
        if quality is None:
            bad("rosto")
        out.append((round(quality, 3), _b64(f.get("embedding"), (512, 512), "rosto")))
    fields["faces"] = len(out)
    return camera, fields, out


async def _read_part(part, limit: int) -> bytes:
    data = bytearray()
    while True:
        chunk = await part.read_chunk(64 * 1024)
        if not chunk:
            return bytes(data)
        data += chunk
        if len(data) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data))


async def _save_part(part, path: Path, kind: str) -> None:
    """Grava um arquivo da passagem aos poucos (o vídeo pode ter alguns MB) e confere o tipo."""
    limit = PC_VIDEO_MAX if kind == "video" else PC_IMAGE_MAX
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    size, head = 0, b""
    try:
        with tmp.open("wb") as fh:
            while True:
                chunk = await part.read_chunk(256 * 1024)
                if not chunk:
                    break
                if len(head) < 12:
                    head = (head + chunk)[:12]
                size += len(chunk)
                if size > limit:
                    raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=size)
                fh.write(chunk)
        ok = head[4:8] == b"ftyp" if kind == "video" else head.startswith(b"\xff\xd8\xff")
        if not ok:
            raise web.HTTPBadRequest(text=f"arquivo inválido: {kind}")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


async def api_pc_passage(request: web.Request) -> web.Response:
    """Uma pessoa achada pelo PC: os dados (JSON) e depois as fotos e o vídeo, num multipart."""
    db, _, scan_id = _pc_scan(request)
    scan = db.scan(scan_id)
    if scan is None or scan["state"] not in (RUNNING, CANCELLING):
        raise web.HTTPConflict(text=json.dumps({"error": "busca_parada"}), content_type="application/json")
    # Sem a folga livre no cartão (nem apagando cópias de gravações): a pessoa espera no PC.
    cfg = request.app[CFG]
    if disco.make_room(cfg.data_dir, cfg.min_free + (request.content_length or 0)):
        raise web.HTTPInsufficientStorage(text=json.dumps({"error": "sem_espaco"}), content_type="application/json")
    try:
        reader = await request.multipart()
    except (AssertionError, ValueError):
        raise web.HTTPBadRequest(text="envie multipart/form-data")
    part = await reader.next()
    if part is None or part.name != "dados":
        raise web.HTTPBadRequest(text="faltam os dados da passagem")
    try:
        data = json.loads(await _read_part(part, PC_DATA_MAX))
    except ValueError:
        raise web.HTTPBadRequest(text="dados da passagem: JSON inválido")
    camera, fields, faces = _pc_passage(data, scan)
    existing = db.find_passage(scan_id, camera, fields["begin"], fields["end"], fields["sightings"])
    if existing is not None:  # o PC mandou de novo (a resposta anterior se perdeu)
        return web.json_response({"id": existing, "repetida": True})
    passage_id = db.store_passage(scan_id, camera, fields, faces)
    try:
        seen: set[str] = set()
        while True:
            part = await reader.next()
            if part is None:
                break
            kind = part.name
            if kind not in (*IMAGE_KINDS, "video") or kind in seen:
                raise web.HTTPBadRequest(text=f"arquivo inesperado: {kind}")
            seen.add(kind)
            await _save_part(part, db.passage_path(passage_id, kind, scan_id), kind)
        if fields["clip"] and "video" not in seen:
            db.update_passage(passage_id, clip=0)
    except BaseException:
        db.delete_passage(passage_id)
        raise
    return web.json_response({"id": passage_id})


async def api_pc_finish(request: web.Request) -> web.Response:
    """Fim da busca no PC: pronta, com erro, parada, ou devolvida para a fila (passou a vez)."""
    db, device, scan_id = _pc_scan(request)
    body = await json_body(request)
    state = body.get("state")
    if state not in (DONE, SCAN_FAILED, CANCELLED, QUEUED):
        raise web.HTTPBadRequest(text="estado inválido")
    if db.scan_state(scan_id) == CANCELLING and state != DONE:
        state = CANCELLED  # mandaram parar: não volta para a fila
    error = str(body["error"])[:500] if body.get("error") else None
    detail = body.get("detail") if isinstance(body.get("detail"), dict) else None
    db.finish_scan(scan_id, state, error, detail)
    db.set_pc_status(device=device["id"], name=device["name"], scan=None)
    removed = db.prune_videos(request.app[CFG].pessoas_max_mb * 1024 * 1024)
    if removed:
        log.info("apaguei %d vídeos antigos de buscas para caber no limite", removed)
    log.info("busca %d: o PC terminou (%s)", scan_id, state)
    return web.json_response({"state": state})


# ---------------------------------------------------------------- portaria


def _portaria_device(request: web.Request) -> dict:
    """Aparelho com sessão e permissão de portaria (que precisa estar configurada)."""
    if not request.app[PORTEIRO].enabled:
        raise web.HTTPNotFound(text="portaria não configurada")
    device = current_device(request)
    if device is None or not device.get("gate"):
        raise web.HTTPForbidden(text="este aparelho não tem permissão de portaria")
    return device


async def api_portaria_challenge(request: web.Request) -> web.Response:
    _portaria_device(request)
    try:
        return web.json_response({"nonce": request.app[DEVICES].challenge()})
    except DeviceError as exc:
        raise web.HTTPTooManyRequests(text=str(exc))


async def api_portaria_act(request: web.Request) -> web.Response:
    """Abre o portão ou mexe numa garagem. Além da sessão, o aparelho assina um
    desafio novo com a chave dele, junto com a porta e o comando."""
    device = _portaria_device(request)
    body = await json_body(request)
    door, action = str(body.get("door", "")), str(body.get("action", ""))
    try:
        request.app[DEVICES].verify(
            device["id"], str(body.get("nonce", "")), str(body.get("signature", "")),
            message=lambda nonce, device_id: portaria_message(nonce, device_id, door, action),
        )
    except (DeviceError, LookupError) as exc:
        raise web.HTTPUnauthorized(text=f"confirmação do aparelho falhou: {exc}")
    try:
        event = await request.app[PORTEIRO].act(door, action, device["name"], device["id"])
    except GateBusy as exc:
        raise web.HTTPConflict(text=str(exc))
    except GateError as exc:
        raise web.HTTPNotFound(text=str(exc))
    return web.json_response(event, status=502 if event["status"] == FAILED else 200)


async def api_portaria_check(request: web.Request) -> web.Response:
    require_admin(request)
    try:
        return web.json_response(await request.app[PORTEIRO].check())
    except GateError as exc:
        raise web.HTTPNotFound(text=str(exc))
    except EspHomeError as exc:
        raise web.HTTPBadGateway(text=str(exc))


async def api_portaria_photo(request: web.Request) -> web.FileResponse:
    raw = request.match_info["id"]
    if not raw.isdigit():
        raise web.HTTPNotFound()
    path = request.app[PORTEIRO].photo_path(int(raw))
    if not path.exists():
        raise web.HTTPNotFound(text="foto não encontrada")
    return web.FileResponse(path, headers={"Content-Type": "image/jpeg", "Cache-Control": "private, max-age=86400"})


async def api_portaria_conversa(request: web.Request) -> web.WebSocketResponse:
    """Conversa com o portão, por WebSocket.

    1. O app manda {"type": "iniciar", "nonce", "signature"}: um desafio novo
       assinado com a chave do aparelho (porta "portao", comando "conversar").
    2. O Zóio liga o microfone e o alto-falante da placa e responde {"type": "pronto"}.
    3. Os dois lados mandam áudio em binário: PCM 16 bits little-endian, 16 kHz, mono.
    4. O app encerra com {"type": "fim"}; o Zóio, com {"type": "fim", "motivo"}.
    """
    device = _portaria_device(request)
    # heartbeat curto: celular que perdeu o sinal libera o portão em poucos segundos
    ws = web.WebSocketResponse(heartbeat=5, max_msg_size=16 * 1024)
    await ws.prepare(request)
    reason = await _talk(request, ws, device)
    if not ws.closed:
        await ws.send_json({"type": "fim", "motivo": reason})
        await ws.close()
    return ws


def _message_type(text: str) -> str | None:
    try:
        body = json.loads(text)
    except ValueError:
        return None
    return body.get("type") if isinstance(body, dict) else None


async def _talk(request: web.Request, ws: web.WebSocketResponse, device: dict) -> str:
    """A conversa em si. Devolve o motivo do fim, que o app mostra."""
    try:
        msg = await ws.receive(timeout=20)
    except asyncio.TimeoutError:
        return "o aparelho não confirmou a conversa"
    if msg.type != aiohttp.WSMsgType.TEXT:
        return "encerrada"
    try:
        body = json.loads(msg.data)
        request.app[DEVICES].verify(
            device["id"], str(body.get("nonce", "")), str(body.get("signature", "")),
            message=lambda nonce, device_id: portaria_message(nonce, device_id, GATE_ID, "conversar"),
        )
    except (ValueError, AttributeError, DeviceError, LookupError) as exc:
        return f"confirmação do aparelho falhou: {exc}"

    audio: asyncio.Queue[bytes] = asyncio.Queue()

    def on_audio(pcm: bytes) -> None:
        if audio.qsize() >= TALK_QUEUE:
            audio.get_nowait()  # o celular atrasou: descarta o mais velho
        audio.put_nowait(pcm)

    porteiro = request.app[PORTEIRO]
    try:
        call = await porteiro.start_call(device["name"], device["id"], on_audio)
    except (GateError, EspHomeError) as exc:
        return str(exc)

    async def to_app() -> str:
        while True:
            await ws.send_bytes(await audio.get())

    async def from_app() -> str:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                call.send_audio(msg.data)
            elif msg.type == aiohttp.WSMsgType.TEXT and _message_type(msg.data) == "fim":
                break
        return "encerrada"

    reason = "conexão com o aparelho caiu"
    tasks = [asyncio.create_task(to_app()), asyncio.create_task(from_app()), asyncio.create_task(call.wait())]
    try:
        await ws.send_json({"type": "pronto"})
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        first = done.pop()
        if not first.exception():
            reason = first.result()
    except (ConnectionResetError, RuntimeError):
        pass
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await porteiro.end_call(call, reason)
    return reason


# ---------------------------------------------------------------- ao vivo


def _live_target(request: web.Request) -> str:
    tail = request.match_info["tail"]
    path = LIVE_PATHS.get(tail) or ("/api/" + tail if LIVE_HLS.match(tail) else None)
    if path is None:
        raise web.HTTPNotFound()
    if tail in ("ws", "stream.m3u8"):
        allowed = {name for c in request.app[CFG].cameras for name in (c.main, c.sub)}
        if request.query.get("src") not in allowed:
            raise web.HTTPForbidden(text="câmera desconhecida")
    query = request.query_string
    return request.app[CFG].go2rtc_url + path + (f"?{query}" if query else "")


async def live_proxy(request: web.Request) -> web.StreamResponse:
    target = _live_target(request)
    if request.match_info["tail"] == "ws":
        return await _ws_proxy(request, target.replace("http", "ws", 1))
    session = request.app[HTTP]
    try:
        async with session.get(target) as upstream:
            resp = web.StreamResponse(status=upstream.status)
            for h in ("Content-Type", "Cache-Control"):
                if h in upstream.headers:
                    resp.headers[h] = upstream.headers[h]
            await resp.prepare(request)
            async for chunk in upstream.content.iter_chunked(64 * 1024):
                await resp.write(chunk)
            return resp
    except aiohttp.ClientError:
        raise web.HTTPBadGateway(text="ao vivo indisponível (go2rtc parado?)")


async def _ws_proxy(request: web.Request, target: str) -> web.WebSocketResponse:
    client = web.WebSocketResponse(heartbeat=30, max_msg_size=0)
    await client.prepare(request)

    async def pump(src, dst):
        async for msg in src:
            if msg.type == aiohttp.WSMsgType.TEXT:
                await dst.send_str(msg.data)
            elif msg.type == aiohttp.WSMsgType.BINARY:
                await dst.send_bytes(msg.data)
        await dst.close()

    try:
        async with request.app[HTTP].ws_connect(target, max_msg_size=0) as upstream:
            downstream = asyncio.create_task(pump(upstream, client))
            try:
                await pump(client, upstream)
            finally:
                downstream.cancel()
                await asyncio.gather(downstream, return_exceptions=True)
    except (aiohttp.ClientError, ConnectionResetError) as exc:
        log.debug("ws ao vivo encerrado: %s", exc)
    finally:
        await client.close()
    return client


# ---------------------------------------------------------------- montagem


async def _lifecycle(app: web.Application):
    cfg = app[CFG]
    app[HTTP] = aiohttp.ClientSession()
    tasks = []
    if cfg.alerts:
        tasks.append(asyncio.create_task(app[ALARMS].run()))
    if app[PORTEIRO].enabled:
        tasks.append(asyncio.create_task(app[PORTEIRO].run(app[HTTP])))

    async def housekeeping():
        last = None
        while True:
            try:
                app[CLIPS].prune()  # a cada 10 min: cache no limite e a folga livre no cartão
                if last is None or time.monotonic() - last >= 6 * 3600:
                    last = time.monotonic()
                    app[STORE].prune_events()
                    app[STORE].prune_sessions()
                    app[PORTEIRO].prune()
            except Exception as exc:
                log.warning("limpeza periódica falhou: %s", exc)
            await asyncio.sleep(600)

    tasks.append(asyncio.create_task(housekeeping()))
    yield
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if NOTIFIER in app:
        await app[NOTIFIER].close()
    await app[HTTP].close()
    app[STORE].close()


def create_app(cfg: Config, enable_push: bool = True) -> web.Application:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    app = web.Application(middlewares=[disk_full, security], client_max_size=64 * 1024)
    app[CFG] = cfg
    app[STORE] = store = Store(cfg.data_dir / "zoio.db")
    apply_camera_settings(cfg, store)
    app[BUS] = bus = EventBus()
    app[CLIPS] = Clips(cfg)
    app[DEVICES] = Devices(store, cfg.session_days)
    app[BG_TASKS] = set()
    notifier = None
    if enable_push:
        app[NOTIFIER] = notifier = Notifier(store, cfg.push_contact, cfg.notify_cooldown, cfg.notify_channels, approved_only=cfg.device_approval)
    app[ALARMS] = AlarmListener(cfg, store, bus, notifier)
    app[PORTEIRO] = Porteiro(cfg, store, bus, notifier)
    app[PESSOAS] = Pessoas(store, cfg.data_dir)
    app.cleanup_ctx.append(_lifecycle)

    r = app.router
    r.add_get("/", index)
    r.add_get("/sw.js", service_worker)
    r.add_get("/manifest.webmanifest", manifest)
    r.add_static("/web/", WEB_DIR)
    r.add_get("/api/config", api_config)
    r.add_get("/api/status", api_status)
    r.add_get("/api/events", api_events)
    r.add_get("/api/events/stream", api_event_stream)
    r.add_post("/api/cameras/{number:\\d+}", api_camera_update)
    r.add_get("/api/recordings", api_recordings)
    r.add_post("/api/clips", api_clip_create)
    r.add_get("/api/clips/{id}", api_clip_get)
    r.add_get("/api/clips/{id}/video.mp4", api_clip_video)
    r.add_post("/api/push/subscribe", api_push_subscribe)
    r.add_post("/api/push/unsubscribe", api_push_unsubscribe)
    r.add_post("/api/push/test", api_push_test)
    r.add_get("/api/devices/me", api_device_me)
    r.add_post("/api/devices/register", api_device_register)
    r.add_post("/api/devices/challenge", api_device_challenge)
    r.add_post("/api/devices/login", api_device_login)
    r.add_post("/api/devices/logout", api_device_logout)
    r.add_post("/api/devices/rename", api_device_rename)
    r.add_get("/api/devices", api_device_list)
    r.add_post("/api/devices/approve", api_device_approve)
    r.add_post("/api/devices/{id}/revoke", api_device_revoke)
    r.add_post("/api/devices/{id}/delete", api_device_delete)
    r.add_post("/api/devices/{id}/gate", api_device_gate)
    r.add_post("/api/devices/{id}/house", api_device_house)
    r.add_post("/api/portaria/challenge", api_portaria_challenge)
    r.add_post("/api/portaria/act", api_portaria_act)
    r.add_post("/api/portaria/check", api_portaria_check)
    r.add_get("/api/portaria/photos/{id}.jpg", api_portaria_photo)
    r.add_get(TALK_PATH, api_portaria_conversa)
    r.add_get("/api/pessoas", api_pessoas)
    r.add_post("/api/pessoas/ajustes", api_pessoas_settings)
    r.add_post("/api/pessoas/buscas", api_pessoas_scan_create)
    r.add_get("/api/pessoas/buscas/{id}", api_pessoas_scan)
    r.add_get("/api/pessoas/buscas/{id}/linha", api_pessoas_scan_timeline)
    r.add_post("/api/pessoas/buscas/{id}/parar", api_pessoas_scan_stop)
    r.add_post("/api/pessoas/buscas/{id}/apagar", api_pessoas_scan_delete)
    r.add_post("/api/pessoas/buscas/{id}/onde", api_pessoas_scan_move)
    r.add_post(PC_API + "pegar", api_pc_take)
    r.add_post(PC_API + "buscas/{id}/andamento", api_pc_progress)
    r.add_post(PC_API + "buscas/{id}/passagens", api_pc_passage)
    r.add_post(PC_API + "buscas/{id}/fim", api_pc_finish)
    r.add_get("/api/pessoas/buscas/{id}/passagens", api_pessoas_passages)
    r.add_get("/api/pessoas/passagens/{id}", api_pessoas_passage)
    r.add_get("/api/pessoas/passagens/{id}/video.mp4", api_pessoas_passage_video)
    r.add_get("/api/pessoas/passagens/{id}/parecidos", api_pessoas_similar)
    r.add_post("/api/pessoas/passagens/{id}/procurada", api_pessoas_passage_person)
    r.add_get("/api/pessoas/passagens/{id}/{kind}.jpg", api_pessoas_passage_file)
    r.add_post("/api/pessoas/procuradas", api_pessoas_person_create)
    r.add_get("/api/pessoas/procuradas/{id}", api_pessoas_person)
    r.add_post("/api/pessoas/procuradas/{id}", api_pessoas_person_rename)
    r.add_post("/api/pessoas/procuradas/{id}/apagar", api_pessoas_person_delete)
    r.add_post("/api/pessoas/procuradas/{id}/fotos", api_pessoas_photo_upload)
    r.add_get("/api/pessoas/procuradas/{id}/momentos", api_pessoas_matches)
    r.add_get("/api/pessoas/fotos/{id}.jpg", api_pessoas_photo)
    r.add_post("/api/pessoas/fotos/{id}/apagar", api_pessoas_photo_delete)
    r.add_get("/live/{tail:.+}", live_proxy)
    return app
