"""Pessoas nas gravações: banco, comparações e API (só para administrador)."""

import json
import math
from array import array

import pytest
from test_devices import Phone, pair_admin

from zoio import pessoas as pp
from zoio.app import create_app
from zoio.pessoas import Pessoas, PessoasError
from zoio.store import Store


def unit(*values) -> bytes:
    n = math.sqrt(sum(v * v for v in values))
    return array("f", [v / n for v in values]).tobytes()


@pytest.fixture
def db(tmp_path):
    store = Store(tmp_path / "zoio.db")
    yield Pessoas(store, tmp_path)
    store.close()


def add_passage(db, scan_id, camera=2, begin="2026-12-08 14:00:06", seconds=24.0, stayed=True, faces=0, look=None, night=0):
    return db.add_passage(
        scan_id, camera, begin=begin, end=begin, seconds=seconds, sightings=12, score=0.9,
        stayed=int(stayed), still=0, night=night, faces=faces, box=json.dumps([1, 2, 3, 4]), appearance=look, file=None,
    )


def test_scan_validation(db):
    db.set_pi_enabled(True)  # (aqui, a fila do Pi)
    with pytest.raises(PessoasError, match="depois"):
        db.create_scan([2], "2026-12-08 15:00", "2026-12-08 14:00")
    with pytest.raises(PessoasError, match="longo"):
        db.create_scan([2], "2026-12-01 00:00", "2026-12-08 00:00")
    with pytest.raises(PessoasError, match="câmera"):
        db.create_scan([], "2026-12-08 11:40", "2026-12-08 21:00")
    with pytest.raises(PessoasError, match="horário"):
        db.create_scan([2], "ontem", "hoje")
    scan = db.create_scan([7, 2, 2], "2026-12-08T11:40", "2026-12-08 21:00", 15)
    assert scan["cameras"] == [2, 7] and scan["begin"] == "2026-12-08 11:40:00" and scan["state"] == pp.QUEUED
    assert db.next_scan()["id"] == scan["id"]
    assert db.claim_scan(scan["id"]) and db.scan_state(scan["id"]) == pp.RUNNING
    assert not db.claim_scan(scan["id"])  # já pega: ninguém pega de novo
    other = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    db.cancel_scan(other["id"])
    assert not db.claim_scan(other["id"]) and db.scan_state(other["id"]) == pp.CANCELLED


def test_cancel_delete_and_recover(db):
    db.set_pi_enabled(True)
    db.set_worker_status(version="teste")  # o serviço do Pi está no ar: ele mesmo confirma que parou
    a = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    assert db.cancel_scan(a["id"])["state"] == pp.CANCELLED  # na fila: cancela na hora
    b = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    db.update_scan(b["id"], state=pp.RUNNING)
    assert db.cancel_scan(b["id"])["state"] == pp.CANCELLING  # rodando: o serviço para
    with pytest.raises(PessoasError, match="pare"):
        db.delete_scan(b["id"])
    c = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    db.update_scan(c["id"], state=pp.RUNNING)
    db.recover()  # o serviço reiniciou
    assert db.scan_state(b["id"]) == pp.CANCELLED and db.scan_state(c["id"]) == pp.QUEUED
    pid = add_passage(db, a["id"], faces=1)
    db.add_faces([(0.9, unit(1, 0))], passage_id=pid)
    db.scan_dir(a["id"]).mkdir(parents=True)
    db.passage_path(pid, "recorte", a["id"]).write_bytes(b"jpg")
    db.delete_scan(a["id"])
    assert db.scan(a["id"]) is None and not db.scan_dir(a["id"]).exists()
    assert db.db.execute("SELECT COUNT(*) FROM rostos").fetchone()[0] == 0


def test_idle_says_how_long_a_running_scan_has_not_moved(db, monkeypatch):
    # O app mostra "atualizado há..." e avisa "Sem avançar há..." por este número (relógio do Pi).
    clock = [1000.0]
    monkeypatch.setattr(pp.time, "time", lambda: clock[0])
    db.set_pi_enabled(True)
    scan = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    assert db.scan(scan["id"])["idle"] is None  # na fila: não conta
    assert db.claim_scan(scan["id"])
    clock[0] += 5
    assert db.scan(scan["id"])["idle"] == 5
    db.update_scan(scan["id"], progress=0.1, detail={"cameras": {}})
    clock[0] += 200
    assert db.scan(scan["id"])["idle"] == 200 and [b["idle"] for b in db.scans()] == [200]
    db.update_scan(scan["id"], error=None)  # sem andamento: não conta como andar
    assert db.scan(scan["id"])["idle"] == 200
    db.update_scan(scan["id"], detail={"cameras": {}})
    assert db.scan(scan["id"])["idle"] == 0
    db.update_scan(scan["id"], state=pp.DONE, progress=1.0)
    assert db.scan(scan["id"])["idle"] is None


def test_scans_table_from_0_8_0_gets_moved_at(tmp_path):
    store = Store(tmp_path / "zoio.db")
    store.db.executescript(
        """
        CREATE TABLE buscas (id INTEGER PRIMARY KEY, created_at REAL NOT NULL, cameras TEXT NOT NULL, begin TEXT NOT NULL,
            end TEXT NOT NULL, min_stay INTEGER NOT NULL, state TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0, detail TEXT,
            error TEXT, started_at REAL, finished_at REAL, requested_by TEXT, runner TEXT NOT NULL DEFAULT 'pi', lease TEXT);
        INSERT INTO buscas (created_at, cameras, begin, end, min_stay, state, detail)
            VALUES (1, '2', '2026-12-08 11:40:00', '2026-12-08 21:00:00', 15, 'rodando', '{}');
        """
    )
    db = Pessoas(store, tmp_path)
    (scan,) = db.scans()
    assert scan["state"] == pp.RUNNING and scan["idle"] is None  # da versão antiga: sem hora, sem aviso
    db.update_scan(scan["id"], progress=0.2)
    assert db.scan(scan["id"])["idle"] == 0
    store.close()


def test_a_scan_stuck_stopping_before_0_8_3_stops_by_itself(tmp_path, monkeypatch):
    # Na 0.8.2, uma busca "Parando…" com o PC esperando o Pi cheio ficava assim para sempre.
    store = Store(tmp_path / "zoio.db")
    store.db.executescript(
        """
        CREATE TABLE buscas (id INTEGER PRIMARY KEY, created_at REAL NOT NULL, cameras TEXT NOT NULL, begin TEXT NOT NULL,
            end TEXT NOT NULL, min_stay INTEGER NOT NULL, state TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0, detail TEXT,
            error TEXT, started_at REAL, finished_at REAL, requested_by TEXT, runner TEXT NOT NULL DEFAULT 'pi', lease TEXT, moved_at REAL);
        INSERT INTO buscas (created_at, cameras, begin, end, min_stay, state, detail, runner, lease)
            VALUES (1, '2', '2026-12-08 11:40:00', '2026-12-08 21:00:00', 15, 'cancelando', '{}', 'pc', 'abc');
        """
    )
    db = Pessoas(store, tmp_path)
    db.set_pc_status(device="pc1", name="PC", scan=1)  # o PC continua ligado, esperando
    db.release_stale()
    assert db.scan_state(1) == pp.CANCELLING
    monkeypatch.setattr(pp, "ASK_LIMIT", 0.0)
    db.release_stale()
    assert db.scan_state(1) == pp.CANCELLED and db.scan_lease(1) is None
    store.close()


def test_analysis_goes_to_the_pc_unless_the_pi_is_turned_on(db):
    # O padrão (0.8.3): só o PC de casa analisa. O Pi guarda o resultado.
    assert db.pi_enabled() is False and db.default_runner() == "pc"
    a = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    b = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="pi")  # (um app antigo pedindo o Pi)
    assert a["runner"] == b["runner"] == "pc"
    assert db.next_scan("pi") is None
    with pytest.raises(PessoasError, match="desligada"):
        db.move_scan(a["id"], "pi")
    db.set_pi_enabled(True)  # mudou de ideia: o Pi analisa também
    c = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    d = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    assert c["runner"] == "pi" and db.next_scan("pi")["id"] == c["id"]
    db.set_worker_status(version="teste")
    assert db.claim_scan(c["id"], "pi")
    db.set_pi_enabled(False)  # desligou de novo: nada fica com o Pi
    assert db.scan(d["id"])["runner"] == "pc" and db.scan_control(c["id"]) == (pp.RUNNING, "pc")
    assert db.pc_take()[0]["id"] == a["id"]  # (a do Pi só vai quando o Pi devolver)
    db.update_scan(c["id"], guard=True, state=pp.QUEUED)  # o Pi viu e devolveu
    assert db.scan(c["id"])["asked_at"] is None


def test_stop_and_move_never_wait_forever(db, monkeypatch):
    # Quem está com a busca tem ASK_LIMIT para confirmar; depois disso, o Zóio resolve sem ele.
    db.set_pi_enabled(True)
    db.set_worker_status(version="teste")
    db.set_pc_status(device="pc1", name="PC", scan=None)
    on_pc = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00", runner="pc")
    _, lease = db.pc_take()
    on_pi = db.create_scan([7], "2026-12-08 11:40", "2026-12-08 21:00")
    assert db.claim_scan(on_pi["id"], "pi")
    assert db.cancel_scan(on_pc["id"])["state"] == pp.CANCELLING  # o PC está ligado: ele para e confirma
    assert db.move_scan(on_pi["id"], "pc")["state"] == pp.RUNNING  # o Pi para e devolve
    db.release_stale()
    assert db.scan_state(on_pc["id"]) == pp.CANCELLING and db.scan_state(on_pi["id"]) == pp.RUNNING
    assert db.cancel_scan(on_pc["id"])["state"] == pp.CANCELLING  # apertar de novo não recomeça a contagem
    monkeypatch.setattr(pp, "ASK_LIMIT", 0.0)  # ... e ninguém confirmou (o PC esperando o Pi cheio, o Pi travado)
    db.release_stale()
    stopped, moved = db.scan(on_pc["id"]), db.scan(on_pi["id"])
    assert stopped["state"] == pp.CANCELLED and stopped["finished_at"] and db.scan_lease(on_pc["id"]) is None
    assert moved["state"] == pp.QUEUED and moved["runner"] == "pc"
    # quem estava com elas volta atrasado: não escreve mais nada
    assert db.update_scan(on_pi["id"], guard=True, progress=0.9) is False and not db.still_mine(on_pi["id"])
    assert db.pc_take()[0]["id"] == on_pi["id"]
    assert db.scan_lease(on_pc["id"]) != lease


def test_stop_is_immediate_when_nobody_holds_the_scan(db):
    db.set_pi_enabled(True)
    scan = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    assert db.claim_scan(scan["id"], "pi")
    assert db.cancel_scan(scan["id"])["state"] == pp.CANCELLED  # o serviço do Pi está fora do ar


def test_checking_for_stale_scans_does_not_hold_the_database(db):
    # Um UPDATE sem commit segura o banco para os outros programas (o serviço e o app são
    # processos diferentes): conferir sem ter o que mudar não pode deixar transação aberta.
    db.set_worker_status(version="teste")
    db.set_pi_enabled(True)
    scan = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    assert db.claim_scan(scan["id"], "pi")
    db.set_pi_enabled(False)
    db.release_stale()
    assert not db.db.in_transaction
    db.update_scan(scan["id"], guard=True, state=pp.QUEUED)
    for _ in range(2):
        db.release_stale()
        db.apply_pi_setting()
        db.next_scan("pi")
        assert not db.db.in_transaction


def test_old_error_texts_are_readable(db):
    scan = db.create_scan([2, 7], "2026-12-08 11:40", "2026-12-08 21:00")
    raw = "câmera 2: [Errno 111] Connect call failed ('192.168.1.20', 34567); câmera 7: [Errno 111] Connect call failed ('192.168.1.20', 34567)"
    db.update_scan(scan["id"], state=pp.FAILED, error=raw)
    error = db.scan(scan["id"])["error"]
    assert error.startswith("câmeras 2 e 7: o DVR recusou a conexão em 192.168.1.20:34567") and "DVR_HOST" in error
    assert db.scans()[0]["error"] == error


def test_passage_filters_and_counts(db):
    scan = db.create_scan([2, 7], "2026-12-08 11:40", "2026-12-08 21:00")
    add_passage(db, scan["id"], 2, "2026-12-08 14:00:06", 24, True, faces=1)
    add_passage(db, scan["id"], 7, "2026-12-08 13:00:00", 4, False)
    add_passage(db, scan["id"], 7, "2026-12-08 15:00:00", 300, True)
    assert [p["begin"][11:16] for p in db.passages(scan["id"], "paradas")] == ["14:00", "15:00"]
    assert len(db.passages(scan["id"], "todas")) == 3
    assert len(db.passages(scan["id"], "rostos")) == 1
    assert [p["seconds"] for p in db.passages(scan["id"], "todas", order="tempo")] == [300, 24, 4]
    assert len(db.passages(scan["id"], "todas", camera=7)) == 2
    s = db.scan(scan["id"])
    assert (s["total"], s["stayed"], s["with_face"]) == (3, 2, 1)
    p = db.passages(scan["id"], "rostos")[0]
    assert p["face"].endswith("/rosto.jpg") and p["video"] is None and p["stayed"] is True
    assert len(db.timeline(scan["id"])) == 3


@pytest.mark.parametrize("numpy", [True, False])
def test_matches_by_face_and_by_clothes(db, monkeypatch, numpy):
    if not numpy:
        import builtins

        real = builtins.__import__

        def no_numpy(name, *a, **k):
            if name == "numpy":
                raise ImportError
            return real(name, *a, **k)

        monkeypatch.setattr(builtins, "__import__", no_numpy)
    scan = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    same = add_passage(db, scan["id"], begin="2026-12-08 14:00:00", faces=1, look=unit(1, 1, 0, 0))
    other = add_passage(db, scan["id"], begin="2026-12-08 15:00:00", faces=1, look=unit(0, 0, 1, 1))
    clothes = add_passage(db, scan["id"], begin="2026-12-08 16:00:00", look=unit(1, 0.9, 0, 0))
    db.add_faces([(0.9, unit(1, 0.1, 0))], passage_id=same)
    db.add_faces([(0.9, unit(0, 1, 0))], passage_id=other)
    person = db.create_person("Carteiro")
    photo = db.add_photo(person["id"], b"\xff\xd8\xff")
    db.set_photo_result(photo["id"], pp.PHOTO_READY, [(0.9, unit(1, 0, 0))], unit(1, 1, 0, 0), 1)
    found = db.matches(person["id"])
    assert [(m["id"], m["match"]["by"]) for m in found] == [(same, "rosto"), (clothes, "roupa")]
    assert found[0]["match"]["label"] == "muito parecido"
    similar = db.similar(same)
    assert [m["id"] for m in similar] == [clothes]


def test_person_from_passage(db):
    scan = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    pid = add_passage(db, scan["id"], faces=1, look=unit(1, 0))
    db.add_faces([(0.8, unit(0, 1))], passage_id=pid)
    with pytest.raises(PessoasError, match="foto"):
        db.person_from_passage(db.create_person("X")["id"], pid)
    db.scan_dir(scan["id"]).mkdir(parents=True)
    db.passage_path(pid, "rosto", scan["id"]).write_bytes(b"\xff\xd8\xffrosto")
    person = db.person_from_passage(db.create_person("Vizinho")["id"], pid)
    (photo,) = person["photos"]
    assert photo["state"] == pp.PHOTO_READY and photo["source"] == f"passagem:{pid}" and photo["has_appearance"]
    assert db.photo_path(photo["id"]).read_bytes() == b"\xff\xd8\xffrosto"
    # a passagem de onde saiu a foto também aparece: é o mesmo rosto, e serve de conferência
    assert [m["id"] for m in db.matches(person["id"])] == [pid]
    db.delete_person(person["id"])
    assert db.person(person["id"]) is None and not db.photo_path(photo["id"]).exists()


def test_prune_videos(db):
    scan = db.create_scan([2], "2026-12-08 11:40", "2026-12-08 21:00")
    ids = [add_passage(db, scan["id"]) for _ in range(3)]
    db.scan_dir(scan["id"]).mkdir(parents=True)
    for pid in ids:
        db.passage_path(pid, "video", scan["id"]).write_bytes(b"x" * 1000)
        db.update_passage(pid, clip=1)
    assert db.prune_videos(max_bytes=1500) == 2
    assert [p["clip"] for p in db.passages(scan["id"], "todas")] == [0, 0, 1]


# ---------------------------------------------------------------- API


@pytest.fixture
async def client(aiohttp_client, make_cfg):
    app = create_app(make_cfg(1, alerts=False))
    c = await aiohttp_client(app)
    c.store = app["zoio_store"]
    c.devices = app["zoio_devices"]
    c.pessoas = app["zoio_pessoas"]
    return c


async def test_api_is_admin_only(client):
    assert (await client.get("/api/pessoas")).status == 401
    common = Phone("Comum")
    await common.register(client)
    client.devices.approve(common.id, admin=False, by="pi")
    await common.login(client)
    assert (await client.get("/api/pessoas", headers=common.h)).status == 403
    assert (await client.post("/api/pessoas/buscas", json={}, headers=common.h)).status == 403


async def test_api_scan_flow(client):
    admin = await pair_admin(client)
    h = admin.h
    data = await (await client.get("/api/pessoas", headers=h)).json()
    assert data["worker"]["online"] is False and data["buscas"] == [] and data["procuradas"] == []
    bad = await client.post("/api/pessoas/buscas", json={"cameras": [9], "begin": "2026-12-08 11:40", "end": "2026-12-08 21:00"}, headers=h)
    assert bad.status == 404
    bad = await client.post("/api/pessoas/buscas", json={"cameras": [2], "begin": "2026-12-08 21:00", "end": "2026-12-08 11:40"}, headers=h)
    assert bad.status == 400
    resp = await client.post("/api/pessoas/buscas", json={"cameras": [2, 3], "begin": "2026-12-08T11:40", "end": "2026-12-08T21:00", "min_stay": 15}, headers=h)
    assert resp.status == 200
    scan = await resp.json()
    assert scan["requested_by"] == "Admin" and scan["state"] == "na fila"
    pid = add_passage(client.pessoas, scan["id"], faces=1)
    client.pessoas.scan_dir(scan["id"]).mkdir(parents=True)
    client.pessoas.passage_path(pid, "recorte", scan["id"]).write_bytes(b"\xff\xd8\xffimg")
    items = await (await client.get(f"/api/pessoas/buscas/{scan['id']}/passagens?filtro=todas", headers=h)).json()
    assert [i["id"] for i in items] == [pid]
    assert (await client.get(f"/api/pessoas/buscas/{scan['id']}/passagens?filtro=xx", headers=h)).status == 400
    img = await client.get(f"/api/pessoas/passagens/{pid}/recorte.jpg", headers=h)
    assert img.status == 200 and await img.read() == b"\xff\xd8\xffimg"
    assert (await client.get(f"/api/pessoas/passagens/{pid}/quadro.jpg", headers=h)).status == 404
    assert (await client.get(f"/api/pessoas/passagens/{pid}/senha.jpg", headers=h)).status == 404
    assert (await client.get(f"/api/pessoas/passagens/{pid}/video.mp4", headers=h)).status == 404
    assert (await client.get(f"/api/pessoas/buscas/{scan['id']}/linha", headers=h)).status == 200
    assert (await client.get(f"/api/pessoas/passagens/{pid}/parecidos", headers=h)).status == 200
    one = await (await client.get(f"/api/pessoas/buscas/{scan['id']}", headers=h)).json()
    assert one["idle"] is None and one["worker_online"] is False  # na fila; serviço do Pi fora do ar neste teste
    stop = await (await client.post(f"/api/pessoas/buscas/{scan['id']}/parar", json={}, headers=h)).json()
    assert stop["state"] == "cancelada"
    assert (await client.post(f"/api/pessoas/buscas/{scan['id']}/apagar", json={}, headers=h)).status == 200
    assert (await client.get(f"/api/pessoas/buscas/{scan['id']}", headers=h)).status == 404


async def test_api_people_and_photos(client):
    admin = await pair_admin(client)
    h = admin.h
    person = await (await client.post("/api/pessoas/procuradas", json={"name": "  Carteiro  "}, headers=h)).json()
    assert person["name"] == "Carteiro"
    assert (await client.post("/api/pessoas/procuradas", json={"name": " "}, headers=h)).status == 400
    url = f"/api/pessoas/procuradas/{person['id']}/fotos"
    assert (await client.post(url, data=b"GIF89a", headers={**h, "Content-Type": "image/gif"})).status == 400
    big = b"\xff\xd8\xff" + b"0" * (8 * 1024 * 1024)
    assert (await client.post(url, data=big, headers={**h, "Content-Type": "image/jpeg"})).status == 413
    photo = await (await client.post(url, data=b"\xff\xd8\xff-foto", headers={**h, "Content-Type": "image/jpeg"})).json()
    assert photo["state"] == "pendente"
    got = await client.get(photo["url"], headers=h)
    assert got.status == 200 and await got.read() == b"\xff\xd8\xff-foto"
    renamed = await (await client.post(f"/api/pessoas/procuradas/{person['id']}", json={"name": "Carteiro dos Correios"}, headers=h)).json()
    assert renamed["name"] == "Carteiro dos Correios" and len(renamed["photos"]) == 1
    assert await (await client.get(f"/api/pessoas/procuradas/{person['id']}/momentos", headers=h)).json() == []
    assert (await client.post(f"/api/pessoas/fotos/{photo['id']}/apagar", json={}, headers=h)).status == 200
    assert (await client.get(photo["url"], headers=h)).status == 404
    assert (await client.post(f"/api/pessoas/procuradas/{person['id']}/apagar", json={}, headers=h)).status == 200
    assert (await client.get(f"/api/pessoas/procuradas/{person['id']}", headers=h)).status == 404


async def test_api_cross_origin_upload_blocked(client):
    admin = await pair_admin(client)
    person = await (await client.post("/api/pessoas/procuradas", json={"name": "X"}, headers=admin.h)).json()
    resp = await client.post(f"/api/pessoas/procuradas/{person['id']}/fotos", data=b"\xff\xd8\xff", headers={**admin.h, "Origin": "https://evil.example"})
    assert resp.status == 403
