"""Erros em português claro: o que houve e o que fazer."""

import asyncio
import errno
import socket
import sqlite3

from zoio import erros
from zoio.dvrip import DVRIPError

HOST, PORT = "192.168.1.20", 34567


def test_dvr_network_problems():
    refused = erros.dvr(ConnectionRefusedError(errno.ECONNREFUSED, "Connect call failed"), HOST, PORT)
    assert refused == "o DVR recusou a conexão em 192.168.1.20:34567. O IP do DVR pode ter mudado: confira DVR_HOST"
    for timeout in (asyncio.TimeoutError(), TimeoutError(), OSError(errno.ETIMEDOUT, "x")):
        assert erros.dvr(timeout, HOST, PORT).startswith("o DVR não respondeu em 192.168.1.20:34567")
    assert erros.dvr(OSError(errno.EHOSTUNREACH, "x"), HOST, PORT).startswith("não há caminho até o DVR")
    assert "não achei o endereço do DVR" in erros.dvr(socket.gaierror(-2, "Name or service not known"), "dvr.casa", PORT)
    for dropped in (ConnectionResetError(), asyncio.IncompleteReadError(b"", 20), DVRIPError("conexão com o DVR caiu")):
        assert erros.dvr(dropped, HOST, PORT).startswith("a conexão com o DVR caiu no meio")


def test_windows_codes_are_understood():
    # No Windows (o PC de casa) os erros de rede chegam com o código do Windows.
    refused = OSError(None, "x")
    refused.winerror = 1225
    assert erros.kind(refused) == erros.REFUSED_KIND
    late = OSError(None, "x")
    late.winerror = 121
    assert erros.kind(late) == erros.TIMEOUT_KIND


def test_dvr_login_and_other_errors():
    assert erros.dvr(DVRIPError("login recusado (203: senha incorreta)"), HOST, PORT) == "o DVR recusou o usuário ou a senha. Confira DVR_USER e DVR_PASS"
    assert "bloqueou o usuário" in erros.dvr(DVRIPError("login recusado (206: usuário bloqueado temporariamente)"), HOST, PORT)
    assert erros.dvr(DVRIPError("DVR recusou a reprodução (102)"), HOST, PORT) == "o DVR recusou a reprodução (102)"
    assert erros.dvr(DVRIPError("algo novo"), HOST, PORT) == "o DVR recusou o pedido (algo novo)"
    assert erros.dvr(sqlite3.OperationalError("database or disk is full"), HOST, PORT) == "faltou espaço no disco para guardar o vídeo"
    assert erros.dvr(KeyError("FileName"), HOST, PORT) == "erro inesperado (KeyError: 'FileName'). Os detalhes ficam no log"
    assert erros.dvr(RuntimeError("o Zóio recusou a passagem"), HOST, PORT) == "o Zóio recusou a passagem"


def test_pc_talking_to_the_pi():
    assert "Tailscale" in erros.zoio(socket.gaierror(11001, "getaddrinfo failed"))
    assert erros.zoio(ConnectionRefusedError()) == "o Pi recusou a conexão (o Zóio pode estar reiniciando ou sendo atualizado)"

    class ClientConnectorError(Exception):  # o aiohttp embrulha o erro do sistema
        os_error = TimeoutError()

    assert erros.zoio(ClientConnectorError()).startswith("o Pi não respondeu a tempo")

    class ServerDisconnectedError(Exception):
        pass

    assert erros.zoio(ServerDisconnectedError()) == "a conexão com o Pi caiu no meio"


def test_errors_by_camera():
    assert erros.by_camera({2: "x"}) == "câmera 2: x"
    assert erros.by_camera({2: "x", 7: "x"}) == "câmeras 2 e 7: x"
    assert erros.by_camera({2: "x", 3: "y", 7: "x", 8: "x"}) == "câmeras 2, 7 e 8: x; câmera 3: y"
    assert erros.by_camera({}) is None


def test_errors_saved_by_old_versions_become_readable():
    old = "câmera 2: [Errno 111] Connect call failed ('192.168.1.20', 34567); câmera 7: [Errno 111] Connect call failed ('192.168.1.20', 34567)"
    assert erros.readable(old) == "câmeras 2 e 7: o DVR recusou a conexão em 192.168.1.20:34567. O IP do DVR pode ter mudado: confira DVR_HOST"
    assert erros.readable("câmera 2: TimeoutError").startswith("câmera 2: o DVR demorou demais para responder")
    assert erros.readable("câmera 7: login recusado (203: senha incorreta)") == "câmera 7: o DVR recusou o usuário ou a senha. Confira DVR_USER e DVR_PASS"
    assert erros.readable("[Errno 113] Connect call failed ('192.168.1.20', 34567)").startswith("não há caminho até o DVR em 192.168.1.20:34567")
    assert erros.readable("1 pessoa achada no PC não chegou ao Pi (o cartão do Pi estava cheio)") == "1 pessoa achada no PC não chegou ao Pi (o cartão do Pi estava cheio)"
    assert erros.readable(None) is None
