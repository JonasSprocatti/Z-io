"""Mensagens de erro claras: o que houve e o que fazer.

O texto das exceções do Python ("[Errno 111] Connect call failed ('192.168.1.20', 34567)",
"TimeoutError", "ClientConnectorError: ...") não diz nada para quem usa o app nem
para quem olha a janela do PC. Aqui elas viram a causa mais provável e o que fazer.
O texto original continua no log (journalctl no Pi, zoio-pc.log no PC).
"""

from __future__ import annotations

import asyncio
import errno
import re
import socket

from . import disco
from .dvrip import DVRIPError

# Códigos de erro de rede do Linux e do Windows (WinError) para cada caso.
REFUSED = {errno.ECONNREFUSED, 10061, 1225}
TIMEOUT = {errno.ETIMEDOUT, 10060, 121, 1460}
UNREACHABLE = {errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ENETDOWN, getattr(errno, "EHOSTDOWN", errno.EHOSTUNREACH), 10050, 10051, 10064, 10065, 1231, 1232}
DROPPED = {errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE, 10053, 10054, 64, 1236}
# Erros de programação: a mensagem do Python não ajuda ninguém, só o log.
UNEXPECTED = (KeyError, IndexError, TypeError, AttributeError, ValueError, ZeroDivisionError, AssertionError, NameError)

REFUSED_KIND, TIMEOUT_KIND, UNREACHABLE_KIND, NAME_KIND, DROPPED_KIND, DISK_KIND, CERT_KIND = (
    "recusou", "sem resposta", "sem caminho", "nome", "caiu", "disco", "certificado",
)

DROPPED_TEXT = "a conexão com o DVR caiu no meio. Ele pode ter reiniciado ou estar ocupado com outro download"


def _root(exc: BaseException) -> BaseException:
    """O erro de baixo: o aiohttp embrulha o erro do sistema (os_error)."""
    for _ in range(5):
        inner = getattr(exc, "os_error", None)
        if not isinstance(inner, BaseException):
            break
        exc = inner
    return exc


def kind(exc: BaseException) -> str | None:
    """Que tipo de falha de rede (ou de disco) é esta. None: nenhuma das conhecidas."""
    exc = _root(exc)
    name = exc.__class__.__name__
    if disco.is_full(exc):
        return DISK_KIND
    if "Certificate" in name or name.startswith("SSLCert"):
        return CERT_KIND
    if isinstance(exc, socket.gaierror):
        return NAME_KIND
    if isinstance(exc, ConnectionRefusedError):
        return REFUSED_KIND
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, asyncio.IncompleteReadError)):
        return DROPPED_KIND
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, socket.timeout)):
        return TIMEOUT_KIND
    if isinstance(exc, OSError):
        code = getattr(exc, "winerror", None) or exc.errno
        for codes, found in ((REFUSED, REFUSED_KIND), (TIMEOUT, TIMEOUT_KIND), (UNREACHABLE, UNREACHABLE_KIND), (DROPPED, DROPPED_KIND)):
            if code in codes:
                return found
    if name in ("ServerDisconnectedError", "ClientPayloadError"):  # aiohttp, sem erro do sistema embaixo
        return DROPPED_KIND
    return None


def plain(exc: BaseException) -> str:
    """O texto do próprio erro, quando ele já diz alguma coisa."""
    text = str(exc).strip()
    if isinstance(exc, UNEXPECTED) or not text:
        return f"erro inesperado ({exc.__class__.__name__}{': ' + text[:120] if text else ''}). Os detalhes ficam no log"
    return text[:300]


def dvr(exc: BaseException, host: str, port: int) -> str:
    """Falha ao falar com o DVR (listar ou baixar gravações)."""
    where = f"{host}:{port}"
    if isinstance(exc, DVRIPError):
        text = str(exc)
        if "203" in text or "senha" in text:
            return "o DVR recusou o usuário ou a senha. Confira DVR_USER e DVR_PASS"
        if "205" in text or "206" in text or "bloqueado" in text:
            return "o DVR bloqueou o usuário depois de tentativas com a senha errada. Espere alguns minutos e confira DVR_PASS"
        if "caiu" in text or "encerrada" in text or "não conectado" in text:
            return DROPPED_TEXT
        return f"o {text}" if text.startswith("DVR ") else f"o DVR recusou o pedido ({text})"
    found = kind(exc)
    if found == REFUSED_KIND:
        return f"o DVR recusou a conexão em {where}. O IP do DVR pode ter mudado: confira DVR_HOST"
    if found == TIMEOUT_KIND:
        return f"o DVR não respondeu em {where}. Ele está ligado e na mesma rede? Se o IP dele mudou, confira DVR_HOST"
    if found == UNREACHABLE_KIND:
        return f"não há caminho até o DVR em {where}. Este aparelho está na rede de casa?"
    if found == NAME_KIND:
        return f"não achei o endereço do DVR ({host}). Confira DVR_HOST"
    if found == DROPPED_KIND:
        return DROPPED_TEXT
    if found == DISK_KIND:
        return "faltou espaço no disco para guardar o vídeo"
    return plain(exc)


def zoio(exc: BaseException) -> str:
    """Falha do PC ao falar com o Zóio do Pi (pelo endereço do app, no Tailscale)."""
    found = kind(exc)
    if found == NAME_KIND:
        return "o endereço do Zóio não foi encontrado. O Tailscale está ligado e conectado neste PC?"
    if found == REFUSED_KIND:
        return "o Pi recusou a conexão (o Zóio pode estar reiniciando ou sendo atualizado)"
    if found == TIMEOUT_KIND:
        return "o Pi não respondeu a tempo. Ele está ligado? O Tailscale está conectado neste PC?"
    if found == UNREACHABLE_KIND:
        return "não há caminho até o Pi. O Tailscale está ligado e conectado neste PC?"
    if found == DROPPED_KIND:
        return "a conexão com o Pi caiu no meio"
    if found == CERT_KIND:
        return "o certificado do endereço do Zóio não confere. Confira ZOIO_SERVIDOR (o endereço do app)"
    return plain(exc)


def by_camera(errors: dict[int, str]) -> str | None:
    """Junta o erro de cada câmera; câmeras com o mesmo erro aparecem juntas."""
    groups: dict[str, list[int]] = {}
    for cam, text in errors.items():
        if text:
            groups.setdefault(text, []).append(cam)
    parts = []
    for text, cams in groups.items():
        names = ", ".join(map(str, cams[:-1])) + f" e {cams[-1]}" if len(cams) > 1 else str(cams[0])
        parts.append(f"{'câmeras' if len(cams) > 1 else 'câmera'} {names}: {text}")
    return "; ".join(parts) or None


# Erros gravados por versões antigas (antes da 0.8.3), com o texto cru do Python.
_OLD_CONNECT = re.compile(r"\[Errno (\d+)\] Connect call failed \('([^']+)', (\d+)\)")
_OLD_CAMERA = re.compile(r"câmera (\d+): ")


def _old_errno(m: re.Match) -> str:
    code, host, port = int(m.group(1)), m.group(2), int(m.group(3))
    return dvr(OSError(code, ""), host, port)


def readable(text: str | None) -> str | None:
    """O erro de uma busca, para mostrar. Os antigos (texto cru do Python) ficam legíveis."""
    if not text or ("Errno" not in text and "TimeoutError" not in text and "login recusado" not in text):
        return text
    cams = _OLD_CAMERA.split(text)
    if len(cams) < 3 or cams[0].strip():  # não é "câmera N: ...; câmera M: ..."
        return _fix(text)
    errors = {int(cams[i]): _fix(cams[i + 1].strip().rstrip(";").strip()) for i in range(1, len(cams) - 1, 2)}
    return by_camera(errors)


def _fix(text: str) -> str:
    text = _OLD_CONNECT.sub(_old_errno, text)
    if text.strip() in ("TimeoutError", "CancelledError"):
        return "o DVR demorou demais para responder (tempo esgotado). Ele está ligado e na mesma rede?"
    if "login recusado" in text:
        return dvr(DVRIPError(text), "", 0)
    return text
