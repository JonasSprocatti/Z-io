"""Modo PC: o PC de casa pega a busca no Pi, analisa e devolve o resultado."""

import asyncio
import base64
import json
import shutil
import sqlite3
import subprocess
import time
from collections import namedtuple
from dataclasses import replace

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestServer

from test_devices import Phone, pair_admin
from zoio import config as zconfig, disco
from zoio.app import create_app
from zoio.pessoas import CANCELLED, CANCELLING, DONE, LEASE_HEADER, PC_KEY, QUEUED, RUNNING, Pessoas, PessoasError
from zoio.store import Store

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64


@pytest.fixture
def db(tmp_path):
    store = Store(tmp_path / "zoio.db")
    yield Pessoas(store, tmp_path)
    store.close()


def pc_online(db, device="pc1"):
    db.set_pc_status(device=device, name="PC", scan=None)


def pc_offline(db):
    db.store.set(PC_KEY, json.dumps({"device": "pc1", "at": time.time() - 3600}))


# ---------------------------------------------------------------- banco


def test_pc_takes_only_its_scans_and_resumes_after_restart(db):
    db.set_pi_enabled(True)
    pi = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    pc = db.create_scan([7], "2026-12-08 11:40", "2026-12-08 21:00", runner="pc")
    with pytest.raises(PessoasError):
        db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="nuvem")
    assert db.next_scan("pi")["id"] == pi["id"]
    assert not db.claim_scan(pc["id"], "pi")  # o Pi não pega a do PC
    scan, lease = db.pc_take()
    assert scan["id"] == pc["id"] and scan["state"] == RUNNING and scan["started_at"] and "lease" not in scan
    assert db.scan_lease(pc["id"]) == lease
    again, lease2 = db.pc_take()  # programa fechado e aberto de novo: continua a mesma, com contrato novo
    assert again["id"] == pc["id"] and lease2 != lease
    db.finish_scan(pc["id"], DONE)
    assert db.scan(pc["id"])["state"] == DONE and db.scan(pc["id"])["progress"] == 1.0
    assert db.scan_lease(pc["id"]) is None and db.pc_take() is None


def test_move_between_pi_and_pc(db):
    db.set_pi_enabled(True)
    scan = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    db.move_scan(scan["id"], "pc")  # na fila: só muda de fila
    assert db.next_scan("pi") is None and db.pc_take()[0]["id"] == scan["id"]
    pc_online(db)
    moved = db.move_scan(scan["id"], "pi")  # rodando no PC ligado: ele devolve sozinho
    assert moved["state"] == RUNNING and moved["runner"] == "pi"
    assert db.scan_control(scan["id"]) == (RUNNING, "pi")
    assert db.next_scan("pi") is None  # ainda com o PC
    pc_offline(db)  # ... mas o PC sumiu: o Pi assume
    assert db.next_scan("pi")["id"] == scan["id"] and db.scan_lease(scan["id"]) is None
    db.claim_scan(scan["id"], "pi")
    db.set_worker_status(version="teste")  # o serviço do Pi no ar...
    db.move_scan(scan["id"], "pc")  # ... rodando no Pi: o PC só pega depois que o Pi devolver
    assert db.pc_take() is None
    db.update_scan(scan["id"], state=QUEUED)
    assert db.pc_take()[0]["id"] == scan["id"]
    db.finish_scan(scan["id"], DONE)
    with pytest.raises(PessoasError):
        db.move_scan(scan["id"], "pi")


def test_moving_from_a_pc_that_is_off(db):
    db.set_pi_enabled(True)
    scan = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="pc")
    db.pc_take()
    pc_offline(db)
    moved = db.move_scan(scan["id"], "pi")
    assert moved["state"] == QUEUED and moved["runner"] == "pi" and db.scan_lease(scan["id"]) is None


def test_cancel_with_pc_on_and_off(db):
    a = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="pc")
    db.pc_take()
    pc_online(db)
    assert db.cancel_scan(a["id"])["state"] == CANCELLING  # o PC para e avisa
    db.finish_scan(a["id"], CANCELLED)
    b = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="pc")
    db.pc_take()
    pc_offline(db)
    assert db.cancel_scan(b["id"])["state"] == CANCELLED  # desligado: para na hora
    c = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="pc")
    db.pc_take()
    pc_online(db)
    db.cancel_scan(c["id"])
    pc_offline(db)  # pediu para parar e o PC sumiu antes de confirmar
    db.release_stale()
    assert db.scan(c["id"])["state"] == CANCELLED
    d = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="pc")
    db.pc_take()
    db.cancel_scan(d["id"])  # (desligado)
    db.delete_scan(d["id"])


def test_pc_restart_closes_a_scan_stopped_meanwhile(db):
    scan = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="pc")
    db.pc_take()
    pc_online(db)
    db.cancel_scan(scan["id"])
    assert db.pc_take() is None  # o PC voltou sem a busca: ela fecha como parada
    assert db.scan(scan["id"])["state"] == CANCELLED


def test_pi_restart_keeps_what_the_pc_holds(db):
    db.set_pi_enabled(True)
    db.set_worker_status(version="teste")  # (o Pi caiu depois de receber o pedido)
    held = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="pc")
    db.pc_take()
    pc_online(db)
    db.move_scan(held["id"], "pi")  # o PC ainda vai devolver
    handing = db.create_scan([7], "2026-12-08 11:40", "2026-12-08 21:00")
    db.claim_scan(handing["id"], "pi")
    db.move_scan(handing["id"], "pc")  # o Pi caiu enquanto passava esta para o PC
    db.recover()
    assert db.scan_control(held["id"]) == (RUNNING, "pi") and db.scan_lease(held["id"])
    assert db.scan_control(handing["id"]) == (QUEUED, "pc")


def test_one_pc_at_a_time(db):
    db.set_pc_status(device="pc1", scan=3)
    assert db.pc_busy_elsewhere("pc2") and not db.pc_busy_elsewhere("pc1")
    db.set_pc_status(device="pc1", scan=None)
    assert not db.pc_busy_elsewhere("pc2")


def test_status_writes_are_spared(db, monkeypatch):
    db.set_pc_status(device="pc1", scan=None)
    writes = []
    monkeypatch.setattr(db.store, "set", lambda *a: writes.append(a))
    db.set_pc_status(device="pc1", scan=None)
    assert not writes
    db.set_pc_status(device="pc1", scan=4)
    assert writes


# ---------------------------------------------------------------- API


@pytest.fixture
async def client(aiohttp_client, make_cfg):
    app = create_app(make_cfg(1, alerts=False))
    c = await aiohttp_client(app)
    c.store = app["zoio_store"]
    c.devices = app["zoio_devices"]
    c.pessoas = app["zoio_pessoas"]
    return c


class PcPhone(Phone):
    async def register(self, client):
        resp = await client.post("/api/devices/register", json={"public_key": self.jwk, "name": self.name, "role": "pc"})
        data = await resp.json()
        self.id, self.code = data.get("id"), data.get("code")
        return resp.status, data


async def pair_pc(client) -> PcPhone:
    pc = PcPhone("PC da análise (CASA)")
    await pc.register(client)
    client.devices.approve(pc.id, admin=True, by="pi")  # mesmo marcando administrador...
    assert (await pc.login(client))[0] == 200
    return pc


def passage_form(begin="2026-12-08 14:00:06", end="2026-12-08 14:00:30", video=MP4, image=JPEG, wrong=None):
    data = {
        "camera": 2, "begin": begin, "end": end, "seconds": 24.0, "sightings": 12, "score": 0.9,
        "stayed": True, "still": False, "night": False, "clip": 1, "box": [10, 20, 50.5, 120],
        "appearance": base64.b64encode(b"\x00\x00\x80\x3f" * 88).decode(),
        "file": {"FileName": "/idea0/x.h264", "BeginTime": "2026-12-08 14:00:00", "EndTime": "2026-12-08 14:00:40", "FileLength": "a"},
        "faces": [{"quality": 0.8, "embedding": base64.b64encode(b"\x00\x00\x00\x3e" * 128).decode()}],
        **(wrong or {}),
    }
    fd = FormData()
    fd.add_field("dados", json.dumps(data), content_type="application/json")
    fd.add_field("recorte", image, filename="1-recorte.jpg", content_type="image/jpeg")
    fd.add_field("quadro", image, filename="1-quadro.jpg", content_type="image/jpeg")
    if video is not None:
        fd.add_field("video", video, filename="1.mp4", content_type="video/mp4")
    return fd


async def test_pc_device_is_boxed_in(client):
    admin = await pair_admin(client)
    pc = await pair_pc(client)
    device = client.store.device(pc.id)
    assert device["role"] == "pc" and not device["admin"] and not device["gate"]
    for path in ("/api/config", "/api/pessoas", "/api/events", "/api/devices"):
        assert (await client.get(path, headers=pc.h)).status == 403, path
    assert (await client.post(f"/api/devices/{pc.id}/gate", json={"allow": True}, headers=admin.h)).status == 409
    assert (await client.get("/api/devices/me", headers=pc.h)).status == 200
    # e o pedido do PC é só dele: nem um administrador pega busca por ele
    assert (await client.post("/api/pessoas/pc/pegar", json={}, headers=admin.h)).status == 403
    assert (await client.post("/api/pessoas/pc/pegar", json={})).status == 401
    devices = await (await client.get("/api/devices", headers=admin.h)).json()
    assert next(d for d in devices if d["id"] == pc.id)["role"] == "pc"


async def test_pc_flow_over_the_api(client):
    admin = await pair_admin(client)
    pc = await pair_pc(client)
    resp = await client.post("/api/pessoas/buscas", json={"cameras": [2, 3], "begin": "2026-12-08 14:00", "end": "2026-12-08 15:00", "runner": "pc"}, headers=admin.h)
    scan = await resp.json()
    assert scan["runner"] == "pc" and scan["state"] == QUEUED
    assert (await client.post("/api/pessoas/buscas", json={"cameras": [2], "begin": "2026-12-08 14:00", "end": "2026-12-08 15:00", "runner": "x"}, headers=admin.h)).status == 400

    took = await (await client.post("/api/pessoas/pc/pegar", json={"version": "0.8.0", "threads": 8, "cpus": 12, "faces": True, "system": "Windows"}, headers=pc.h)).json()
    assert took["scan"]["id"] == scan["id"] and took["aspect"] == "16:9"
    lease = took["lease"]
    home = await (await client.get("/api/pessoas", headers=admin.h)).json()
    assert home["pc"]["online"] and home["pc"]["threads"] == 8 and home["pc"]["scan"] == scan["id"] and "device" not in home["pc"]

    base = f"/api/pessoas/pc/buscas/{scan['id']}"
    bad = {**pc.h, LEASE_HEADER: "outro"}
    assert (await client.post(f"{base}/andamento", json={}, headers=bad)).status == 409
    h = {**pc.h, LEASE_HEADER: lease}
    detail = {"cameras": {"2": {"state": "analisando", "until": "2026-12-08 14:30:00"}}, "eta_text": "3 min"}
    answer = await (await client.post(f"{base}/andamento", json={"progress": 0.4, "detail": detail}, headers=h)).json()
    assert answer == {"state": RUNNING, "runner": "pc"}
    got = client.pessoas.scan(scan["id"])
    assert got["progress"] == 0.4 and got["detail"] == detail

    resp = await client.post(f"{base}/passagens", data=passage_form(), headers=h)
    assert resp.status == 200, await resp.text()
    pid = (await resp.json())["id"]
    p = client.pessoas.passage(pid)
    assert p["camera"] == 2 and p["stayed"] and p["faces"] == 1 and p["clip"] == 1 and p["box"] == [10, 20, 50.5, 120]
    assert p["file"]["FileName"] == "/idea0/x.h264"
    for kind in ("recorte", "quadro", "video"):
        assert client.pessoas.passage_path(pid, kind).read_bytes()[:4] in (JPEG[:4], MP4[:4])
    assert (await client.get(f"/api/pessoas/passagens/{pid}/video.mp4", headers=admin.h)).status == 200
    again = await (await client.post(f"{base}/passagens", data=passage_form(), headers=h)).json()
    assert again == {"id": pid, "repetida": True}  # resposta perdida, mandou de novo: não duplica

    # arquivo que não é o que diz ser: recusa e não deixa a passagem pela metade
    resp = await client.post(f"{base}/passagens", data=passage_form(begin="2026-12-08 14:10:00", end="2026-12-08 14:10:20", video=b"nada de mp4"), headers=h)
    assert resp.status == 400
    assert client.pessoas.scan(scan["id"])["total"] == 1
    for wrong in ({"camera": 5}, {"begin": "ontem"}, {"faces": [{"quality": 1, "embedding": "AAAA"}]}, {"score": 7}):
        resp = await client.post(f"{base}/passagens", data=passage_form(begin="2026-12-08 14:20:00", wrong=wrong), headers=h)
        assert resp.status == 400, wrong
    no_video = await (await client.post(f"{base}/passagens", data=passage_form(begin="2026-12-08 14:40:00", end="2026-12-08 14:40:20", video=None), headers=h)).json()
    assert client.pessoas.passage(no_video["id"])["clip"] == 0  # sem o vídeo, sem o botão do vídeo

    done = await (await client.post(f"{base}/fim", json={"state": DONE, "detail": detail}, headers=h)).json()
    assert done == {"state": DONE}
    final = client.pessoas.scan(scan["id"])
    assert final["state"] == DONE and final["progress"] == 1.0 and final["total"] == 2
    assert (await client.post(f"{base}/andamento", json={}, headers=h)).status == 409  # contrato acabou


async def test_moving_a_running_pc_scan_back_to_the_pi(client):
    admin = await pair_admin(client)
    pc = await pair_pc(client)
    assert (await (await client.post("/api/pessoas/ajustes", json={"pi": True}, headers=admin.h)).json()) == {"pi": True}
    scan = await (await client.post("/api/pessoas/buscas", json={"cameras": [2], "begin": "2026-12-08 14:00", "end": "2026-12-08 15:00", "runner": "pc"}, headers=admin.h)).json()
    took = await (await client.post("/api/pessoas/pc/pegar", json={}, headers=pc.h)).json()
    h = {**pc.h, LEASE_HEADER: took["lease"]}
    base = f"/api/pessoas/pc/buscas/{scan['id']}"
    moved = await (await client.post(f"/api/pessoas/buscas/{scan['id']}/onde", json={"runner": "pi"}, headers=admin.h)).json()
    assert moved["runner"] == "pi" and moved["state"] == RUNNING
    assert (await (await client.post(f"{base}/andamento", json={}, headers=h)).json())["runner"] == "pi"
    assert (await (await client.post(f"{base}/fim", json={"state": QUEUED}, headers=h)).json()) == {"state": QUEUED}
    assert client.pessoas.next_scan("pi")["id"] == scan["id"]
    # pararam enquanto ele passava a vez: não volta para a fila
    scan2 = await (await client.post("/api/pessoas/buscas", json={"cameras": [2], "begin": "2026-12-08 14:00", "end": "2026-12-08 15:00", "runner": "pc"}, headers=admin.h)).json()
    client.pessoas.claim_scan(scan["id"], "pi")  # (o Pi pegou a primeira)
    took = await (await client.post("/api/pessoas/pc/pegar", json={}, headers=pc.h)).json()
    assert took["scan"]["id"] == scan2["id"]
    await client.post(f"/api/pessoas/buscas/{scan2['id']}/parar", json={}, headers=admin.h)
    h = {**pc.h, LEASE_HEADER: took["lease"]}
    assert (await (await client.post(f"/api/pessoas/pc/buscas/{scan2['id']}/andamento", json={}, headers=h)).json())["state"] == CANCELLING
    assert (await (await client.post(f"/api/pessoas/pc/buscas/{scan2['id']}/fim", json={"state": QUEUED}, headers=h)).json()) == {"state": CANCELLED}


async def test_where_to_analyze_setting(client):
    admin = await pair_admin(client)
    common = Phone("comum")
    await common.register(client)
    client.devices.approve(common.id, admin=False, by="teste")
    await common.login(client)
    home = await (await client.get("/api/pessoas", headers=admin.h)).json()
    assert home["pi"] is False  # o padrão: só o PC analisa
    body = {"cameras": [2], "begin": "2026-12-08 14:00", "end": "2026-12-08 15:00"}
    assert (await (await client.post("/api/pessoas/buscas", json=body, headers=admin.h)).json())["runner"] == "pc"
    old_app = await (await client.post("/api/pessoas/buscas", json={**body, "runner": "pi"}, headers=admin.h)).json()
    assert old_app["runner"] == "pc"
    moved = await client.post(f"/api/pessoas/buscas/{old_app['id']}/onde", json={"runner": "pi"}, headers=admin.h)
    assert moved.status == 400 and "desligada" in await moved.text()
    assert (await client.post("/api/pessoas/ajustes", json={"pi": True}, headers=common.h)).status == 403
    assert (await client.post("/api/pessoas/ajustes", json={"pi": "sim"}, headers=admin.h)).status == 400
    assert (await (await client.post("/api/pessoas/ajustes", json={"pi": True}, headers=admin.h)).json()) == {"pi": True}
    scan = await (await client.post("/api/pessoas/buscas", json=body, headers=admin.h)).json()
    assert scan["runner"] == "pi"
    one = await (await client.get(f"/api/pessoas/buscas/{scan['id']}", headers=admin.h)).json()
    assert one["pi"] is True
    await client.post("/api/pessoas/ajustes", json={"pi": False}, headers=admin.h)
    assert client.pessoas.scan(scan["id"])["runner"] == "pc"  # a da fila do Pi foi para o PC


async def test_pc_gets_the_stop_order_even_with_the_card_full(client, monkeypatch):
    admin = await pair_admin(client)
    pc = await pair_pc(client)
    scan = await (await client.post("/api/pessoas/buscas", json={"cameras": [2], "begin": "2026-12-08 14:00", "end": "2026-12-08 15:00"}, headers=admin.h)).json()
    took = await (await client.post("/api/pessoas/pc/pegar", json={}, headers=pc.h)).json()
    h = {**pc.h, LEASE_HEADER: took["lease"]}
    await client.post(f"/api/pessoas/buscas/{scan['id']}/parar", json={}, headers=admin.h)

    def full(*args, **kw):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(client.pessoas, "update_scan", full)
    monkeypatch.setattr(client.pessoas, "set_pc_status", full)
    resp = await client.post(f"/api/pessoas/pc/buscas/{scan['id']}/andamento", json={"progress": 0.5}, headers=h)
    assert resp.status == 200 and (await resp.json())["state"] == CANCELLING


async def test_stop_does_not_wait_for_a_pi_that_cannot_receive(tmp_path, monkeypatch):
    rdb = zpc.RemoteDB(None, {"id": 1}, "x", tmp_path)
    rdb.enqueued, rdb.uploaded = 3, 1  # duas pessoas ainda no PC
    rdb.pi_full = True
    with pytest.raises(asyncio.TimeoutError):  # rodando: espera o Pi ter espaço (as pessoas não se perdem)
        await asyncio.wait_for(rdb.drain(), 0.3)
    rdb.control = (CANCELLING, "pc")  # mandaram parar
    assert await asyncio.wait_for(rdb.drain(), 1) == (2, "o cartão do Pi estava cheio")
    rdb.pi_full = False
    rdb.offline_since = time.monotonic()
    assert await asyncio.wait_for(rdb.drain(), 1) == (2, "sem contato com o Pi")
    rdb.offline_since = None
    monkeypatch.setattr(zpc, "STOP_DRAIN", 0.2)
    rdb.control = (RUNNING, "pi")  # passar a vez conta igual
    assert await asyncio.wait_for(rdb.drain(), 2) == (2, "o envio demorou demais")
    rdb.uploaded = 3
    assert await rdb.drain() == (0, None)


Usage = namedtuple("Usage", "total used free")


async def test_pi_with_little_space_holds_the_passages_on_the_pc(client, monkeypatch):
    admin = await pair_admin(client)
    pc = await pair_pc(client)
    scan = await (await client.post("/api/pessoas/buscas", json={"cameras": [2], "begin": "2026-12-08 14:00", "end": "2026-12-08 15:00", "runner": "pc"}, headers=admin.h)).json()
    took = await (await client.post("/api/pessoas/pc/pegar", json={}, headers=pc.h)).json()
    h = {**pc.h, LEASE_HEADER: took["lease"]}
    base = f"/api/pessoas/pc/buscas/{scan['id']}"
    client.app["zoio_cfg"].min_free_mb = 100
    free = {"n": 10 * 10**6}
    monkeypatch.setattr(disco.shutil, "disk_usage", lambda path: Usage(16 * 10**9, 16 * 10**9 - free["n"], free["n"]))
    resp = await client.post(f"{base}/passagens", data=passage_form(), headers=h)
    assert resp.status == 507 and (await resp.json()) == {"error": "sem_espaco"}
    assert client.pessoas.scan(scan["id"])["total"] == 0
    status = await (await client.get("/api/status", headers=admin.h)).json()
    assert status["disk"] == {"free": 10 * 10**6, "total": 16 * 10**9, "reserve": 100 * disco.MB, "low": True}
    assert (await (await client.get(f"/api/pessoas/buscas/{scan['id']}", headers=admin.h)).json())["disk"]["low"]
    free["n"] = 10 * 10**9
    assert (await client.post(f"{base}/passagens", data=passage_form(), headers=h)).status == 200


async def test_full_card_gets_a_clear_answer_and_the_app_still_opens(client, monkeypatch):
    admin = await pair_admin(client)

    def full(*args, **kw):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(client.pessoas, "create_scan", full)
    resp = await client.post("/api/pessoas/buscas", json={"cameras": [2], "begin": "2026-12-08 14:00", "end": "2026-12-08 15:00"}, headers=admin.h)
    assert resp.status == 507 and "cartão do Pi está cheio" in await resp.text()
    # anotar o uso da sessão também falha com o cartão cheio: o app abre mesmo assim
    monkeypatch.setattr(client.store, "update_device", full)
    client.devices._last_seen.clear()
    assert (await client.get("/api/pessoas", headers=admin.h)).status == 200


# ---------------------------------------------------------------- o programa do PC contra o Pi de verdade

np = pytest.importorskip("numpy")
pytest.importorskip("av")

from fake_dvr import FakeDVR, wrap_timed  # noqa: E402
from test_analise import START, FakeModels, box_video  # noqa: E402,F401
from zoio import analise, pc as zpc  # noqa: E402

FILES = [{"Channel": 1, "FileName": "/idea0/2026-12-08/002/14.00.00-14.00.40[R][@1][0].h264", "BeginTime": "2026-12-08 14:00:00", "EndTime": "2026-12-08 14:00:40"}]


@pytest.fixture
async def pi(make_cfg):
    """O Zóio do Pi num servidor HTTP de verdade, com o DVR simulado."""
    servers = []

    async def start(recording: bytes):
        files = [{**FILES[0], "FileLength": hex(len(recording) // 1024)[2:]}]
        dvr = await FakeDVR(files=files, recording=recording).start()
        cfg = make_cfg(dvr.port, alerts=False)
        app = create_app(cfg)
        server = TestServer(app)
        await server.start_server()
        servers.append((server, dvr))
        return cfg, app, server, dvr

    yield start
    for server, dvr in servers:
        await server.close()
        await dvr.stop()


async def approve_when_asked(app, said: list, timeout=10.0):
    """Faz o papel de quem aprova no app, depois que o PC mostrou o código na janela."""
    devices, store = app["zoio_devices"], app["zoio_store"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = [d for d in store.devices(status="pending") if d.get("role") == "pc"]
        if pending and any(pending[0]["code"] in line for line in said):
            devices.approve(pending[0]["id"], admin=True, by="teste")
            return pending[0]
        await asyncio.sleep(0.05)
    raise AssertionError(f"o PC não pediu acesso: {said}")


async def connect_pc(server, monkeypatch, tmp_path, said: list):
    monkeypatch.setattr(zpc, "APPROVAL_POLL", 0.05)
    monkeypatch.setattr(zpc, "say", said.append)
    identity = zpc.Identity(tmp_path / "pc" / "aparelho.json")
    client = zpc.Server(str(server.make_url("")), identity, "PC da análise (teste)")
    await client.__aenter__()
    return client


def pc_config(make_cfg, dvr, server, tmp_path):
    return replace(make_cfg(dvr.port), data_dir=tmp_path / "pc" / "dados", pessoas_server=str(server.make_url("")).rstrip("/"))


async def test_pc_program_does_the_scan(pi, box_video, make_cfg, monkeypatch, tmp_path):  # noqa: F811
    cfg, app, server, dvr = await pi(wrap_timed(box_video, START))
    db = app["zoio_pessoas"]
    scan = db.create_scan([2], "2026-12-08 14:00", "2026-12-08 14:00:40", 15, runner="pc")
    pc_cfg = pc_config(make_cfg, dvr, server, tmp_path)
    said: list = []
    client = await connect_pc(server, monkeypatch, tmp_path, said)
    try:
        approval = asyncio.create_task(approve_when_asked(app, said))
        await client.login()
        device = await approval
        assert client.identity.id == device["id"] and client.identity.code == device["code"]
        assert any("aprove o código" in line for line in said)
        worker = zpc.PcWorker(pc_cfg, client, FakeModels())
        await worker.run(once=True)
    finally:
        await client.__aexit__()
    final = db.scan(scan["id"])
    assert final["state"] == DONE, final
    assert final["detail"]["cameras"]["2"]["state"] == "pronta" and final["detail"]["cameras"]["2"]["stayed"] == 1
    (p,) = db.passages(scan["id"], "todas")
    assert p["begin"] == "2026-12-08 14:00:06" and p["end"] == "2026-12-08 14:00:30" and p["clip"] == 1
    video = db.passage_path(p["id"], "video")
    assert db.passage_path(p["id"], "recorte").stat().st_size > 0 and video.stat().st_size > 0
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_tag_string,display_aspect_ratio", "-of", "default=nw=1", str(video)], capture_output=True, text=True, check=True).stdout
    assert "hvc1" in probe and "16:9" in probe
    assert not list((pc_cfg.data_dir / "pessoas" / "buscas").glob("*/*"))  # o PC não guarda nada
    status = db.pc_status()
    assert status["online"] and status["scan"] is None and status["faces"] is False
    assert not any("saiu deste PC" in line for line in said), said  # terminou sem tropeçar no próprio fim
    assert any("pronta: 1 pessoas" in line for line in said), said
    # aparelho do PC de volta, depois de reaberto: entra sem pedir aprovação de novo
    again = zpc.Server(str(server.make_url("")), zpc.Identity(tmp_path / "pc" / "aparelho.json"), "x")
    async with again:
        await asyncio.wait_for(again.login(), 5)
        assert again.token


async def test_scan_moves_from_the_pi_to_the_pc_midway(pi, box_video, make_cfg, monkeypatch, tmp_path):  # noqa: F811
    cfg, app, server, dvr = await pi(wrap_timed(box_video, START))
    db = app["zoio_pessoas"]
    monkeypatch.setattr(analise, "PROGRESS_EVERY", 0.0)

    class SlowModels(FakeModels):
        class people:  # noqa: N801
            @staticmethod
            def detect(rgb, min_score=0.3):
                time.sleep(0.15)
                return FakeModels.people.detect(rgb, min_score)

    db.set_pi_enabled(True)  # (só o PC analisa, a não ser que liguem o Pi no app)
    pi_worker = analise.Worker(cfg, models=SlowModels())
    scan = db.create_scan([2], "2026-12-08 14:00", "2026-12-08 14:00:40", 15)
    pi_run = asyncio.create_task(pi_worker.run_scan(db.scan(scan["id"])))
    deadline = time.monotonic() + 20
    while (db.scan(scan["id"])["detail"].get("cameras", {}).get("2", {}).get("until") or "") < "2026-12-08 14:00:14":
        assert time.monotonic() < deadline and not pi_run.done()
        await asyncio.sleep(0.05)
    db.move_scan(scan["id"], "pc")
    await asyncio.wait_for(pi_run, 20)
    handed = db.scan(scan["id"])
    assert handed["state"] == QUEUED and handed["runner"] == "pc" and handed["finished_at"] is None
    assert handed["detail"]["cameras"]["2"]["state"] == "na fila"

    pc_cfg = pc_config(make_cfg, dvr, server, tmp_path)
    said: list = []
    client = await connect_pc(server, monkeypatch, tmp_path, said)
    try:
        approval = asyncio.create_task(approve_when_asked(app, said))
        await client.login()
        await approval
        await zpc.PcWorker(pc_cfg, client, FakeModels()).run(once=True)
    finally:
        await client.__aexit__()
    final = db.scan(scan["id"])
    assert final["state"] == DONE and final["detail"]["cameras"]["2"]["state"] == "pronta"
    passages = db.passages(scan["id"], "todas")
    assert passages and max(p["end"] for p in passages) == "2026-12-08 14:00:30"
    assert min(p["begin"] for p in passages) == "2026-12-08 14:00:06"


async def test_stop_from_the_app_while_the_pi_card_is_full(pi, box_video, make_cfg, monkeypatch, tmp_path):  # noqa: F811
    # O caso de 10/12: o PC achou gente, o Pi estava sem a folga livre e recusava as pessoas,
    # e mandaram parar. O PC não pode ficar esperando o Pi: para logo e diz o que não chegou.
    cfg, app, server, dvr = await pi(wrap_timed(box_video, START))
    db = app["zoio_pessoas"]
    app["zoio_cfg"].min_free_mb = 10**7  # o cartão do Pi "sem folga": 507 para cada pessoa
    monkeypatch.setattr(zpc, "RETRY_FIRST", 0.05)
    monkeypatch.setattr(zpc, "RETRY_MAX", 0.2)
    monkeypatch.setattr(zpc, "PROGRESS_EVERY", 0.1)
    scan = db.create_scan([2], "2026-12-08 14:00", "2026-12-08 14:00:40", 15)
    pc_cfg = pc_config(make_cfg, dvr, server, tmp_path)
    said: list = []
    client = await connect_pc(server, monkeypatch, tmp_path, said)
    try:
        approval = asyncio.create_task(approve_when_asked(app, said))
        await client.login()
        await approval
        worker = zpc.PcWorker(pc_cfg, client, FakeModels())
        run = asyncio.create_task(worker.run(once=True))
        deadline = time.monotonic() + 20
        while not (worker.current and worker.current.pi_full):  # achou a pessoa e o Pi recusou
            assert time.monotonic() < deadline and not run.done(), said
            await asyncio.sleep(0.05)
        assert db.cancel_scan(scan["id"])["state"] == CANCELLING  # o PC está ligado: ele confirma
        started = time.monotonic()
        await asyncio.wait_for(run, 10)
        assert time.monotonic() - started < 5
    finally:
        await client.__aexit__()
    final = db.scan(scan["id"])
    assert final["state"] == CANCELLED and final["total"] == 0, final
    assert "1 pessoa achada no PC não chegou ao Pi (o cartão do Pi estava cheio)" in final["error"]
    assert any("parada: 1 pessoas achadas" in line for line in said), said


def test_progress_never_runs_ahead_of_the_uploads(tmp_path):
    rdb = zpc.RemoteDB(None, {"id": 1}, "x", tmp_path)
    rdb.update_scan(1, progress=0.1, detail={"n": 1}, started_at=5)
    rdb.enqueued = 2  # duas pessoas na fila para o Pi
    rdb.update_scan(1, progress=0.5, detail={"n": 2})
    assert rdb.ready_snapshot() == {"progress": 0.1, "detail": {"n": 1}}
    assert rdb.ready_snapshot() == {}
    rdb.uploaded = 2
    assert rdb.ready_snapshot() == {"progress": 0.5, "detail": {"n": 2}}
    rdb.update_scan(1, state=DONE, finished_at=1, error=None)
    assert rdb.final == {"state": DONE, "error": None}


async def test_passages_wait_on_the_pc_while_the_pi_card_is_full(tmp_path, monkeypatch):
    said: list = []
    monkeypatch.setattr(zpc, "say", said.append)
    monkeypatch.setattr(zpc, "RETRY_FIRST", 0.01)
    answers = [(507, "cheio"), (507, "cheio"), (507, "cheio"), (200, {"id": 1})]

    class Pi:
        async def request(self, method, path, **kw):
            return answers.pop(0)

    rdb = zpc.RemoteDB(Pi(), {"id": 1}, "x", tmp_path)
    waits: list = []
    rdb.waiting = lambda: waits.append(1)  # o PC marca a busca como viva: o vigia não recomeça o programa
    rdb.update_scan(1, progress=0.1, detail={"n": 1})
    await rdb.flush()
    assert rdb.snapshots == [(0, {"progress": 0.1, "detail": {"n": 1}})]  # o andamento fica para depois
    pid = rdb.add_passage(1, 2, begin="2026-12-08 14:00:06", end="2026-12-08 14:00:30", seconds=24.0, sightings=12, score=0.9, stayed=1, still=0, night=0, clip=0, box=None, file=None, appearance=None)
    await rdb.upload(pid)
    assert len(waits) == 2 and not answers and not rdb.pi_full
    assert sum("cartão do Pi está quase cheio" in line for line in said) == 1  # avisa uma vez só
    assert "Espaço no Pi de volta" in said[-1]


async def test_remux_without_ffmpeg(tmp_path, box_video, monkeypatch):  # noqa: F811
    from zoio import clips

    src = tmp_path / "x.hevc"
    src.write_bytes(box_video)
    real_which = shutil.which
    monkeypatch.setattr(clips.shutil, "which", lambda name: None if name == "ffmpeg" else real_which(name))
    out = tmp_path / "x.mp4"
    await clips.remux(src, out, "hevc", 15, "16:9")
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_tag_string,display_aspect_ratio,nb_frames", "-of", "default=nw=1", str(out)], capture_output=True, text=True, check=True).stdout
    assert "hvc1" in probe and "display_aspect_ratio=16:9" in probe and "nb_frames=600" in probe
    assert abs(float(probe.split("duration=")[1].split()[0]) - 40) < 0.2
    assert not (tmp_path / "x.part.mp4").exists()


# ---------------------------------------------------------------- configuração no PC


def test_pc_config(tmp_path, monkeypatch):
    for key in list(zconfig.os.environ):
        if key.startswith(("DVR_", "ZOIO_")):
            monkeypatch.delenv(key)
    env = tmp_path / "pc.env"
    # Bloco de Notas: marca invisível no começo do arquivo
    env.write_bytes("﻿DVR_HOST=192.168.1.10\nDVR_USER=admin\nDVR_PASS=segredo\nZOIO_SERVIDOR=https://zoio.exemplo.ts.net/\n".encode("utf-8"))
    cfg = zconfig.load(str(env))
    assert cfg.dvr_host == "192.168.1.10" and cfg.pessoas_server == "https://zoio.exemplo.ts.net"
    assert cfg.data_dir == tmp_path / "dados" and 1 <= cfg.pessoas_threads <= 8
    env.write_text("DVR_HOST=a\nDVR_USER=b\nDVR_PASS=c\nZOIO_SERVIDOR=http://192.168.1.10:8080\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="https"):
        zconfig.load(str(env))
    env.write_text("DVR_HOST=a\nDVR_USER=b\nDVR_PASS=c\n", encoding="utf-8")
    cfg = zconfig.load(str(env))  # no Pi: como sempre
    assert str(cfg.data_dir) == "/var/lib/zoio" and cfg.pessoas_threads == 3 and cfg.pessoas_server is None


def test_identity_survives_restart(tmp_path):
    a = zpc.Identity(tmp_path / "aparelho.json")
    a.id = "abc"
    a.save()
    b = zpc.Identity(tmp_path / "aparelho.json")
    assert b.id == "abc" and b.jwk() == a.jwk() and b.code == a.code
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from zoio.devices import b64u_decode

    sig = b64u_decode(b.sign(b"oi"))
    der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
    a.key.public_key().verify(der, b"oi", ec.ECDSA(hashes.SHA256()))


def test_single_instance(tmp_path):
    with zpc.single_instance(tmp_path / "pc.lock"):
        with pytest.raises(SystemExit, match="já está aberto"):
            with zpc.single_instance(tmp_path / "pc.lock"):
                pass
    with zpc.single_instance(tmp_path / "pc.lock"):
        pass


async def test_pc_refuses_an_outdated_pi(aiohttp_server, tmp_path):
    from aiohttp import web

    async def me(request):  # Zóio 0.7: sem o modo PC
        return web.json_response({"required": True, "device": None, "has_admin": True})

    old = web.Application()
    old.router.add_get("/api/devices/me", me)
    server = await aiohttp_server(old)
    async with zpc.Server(str(server.make_url("")), zpc.Identity(tmp_path / "a.json"), "PC") as client:
        with pytest.raises(zpc.Outdated):
            await client.login()
