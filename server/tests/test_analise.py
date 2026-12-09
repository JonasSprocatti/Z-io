"""Análise das gravações: acompanhamento, rolo de vídeo, a busca inteira contra o DVR simulado e os modelos."""

import asyncio
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("av")
pytest.importorskip("PIL")

from fake_dvr import FakeDVR, wrap_timed  # noqa: E402
from zoio import analise  # noqa: E402
from zoio.analise import Detection, Spool, Tracker, Worker, clip_ranges  # noqa: E402
from zoio.pessoas import DONE, PHOTO_NO_FACE, PHOTO_READY  # noqa: E402
from zoio.xmstream import Frame  # noqa: E402

START = datetime(2026, 12, 8, 14, 0, 0)


def det(x1, y1, x2, y2, score=0.9, look=None):
    return Detection(np.array([x1, y1, x2, y2], np.float32), score, look)


def test_tracker_follows_one_person_and_splits_after_a_gap():
    tr = Tracker()
    look = np.ones(4, np.float32) / 2
    for t in range(0, 20, 2):  # parada, mexendo um pouco
        tr.update(float(t), [det(100 + t, 50, 140 + t, 150, look=look)])
    assert len(tr.active) == 1 and tr.active[0].seconds == 18
    assert tr.expire(18 + analise.MAX_GAP + 1) and not tr.active
    tr.update(100.0, [det(100, 50, 140, 150)])
    assert tr.active[0].id == 2


def test_tracker_keeps_two_people_apart():
    tr = Tracker()
    red, blue = np.array([1, 0, 0, 0], np.float32), np.array([0, 0, 1, 0], np.float32)
    for t in range(0, 10, 2):
        tr.update(float(t), [det(50, 50, 90, 150, look=red), det(400, 60, 440, 160, look=blue)])
    assert len(tr.active) == 2
    assert all(len(t.sightings) == 5 for t in tr.active)
    # dois desconhecidos de cores diferentes passando longe não se misturam
    tr.update(10.0, [det(300, 50, 340, 150, look=red)])
    assert len(tr.active) == 3


def test_weak_detection_does_not_start_a_track():
    tr = Tracker()
    tr.update(0.0, [det(10, 10, 50, 100, score=analise.NEW_MIN - 0.05)])
    assert not tr.active


def test_still_track_is_flagged():
    tr = Tracker()
    for t in range(0, analise.STILL_SECONDS + 60, 10):
        tr.update(float(t), [det(10, 10, 50, 100)])
    assert tr.active[0].is_still()


def test_clip_ranges():
    assert clip_ranges(100, 130) == [(95, 134)]
    head, tail = clip_ranges(100, 1000)
    assert head == (95, 100 + analise.CLIP_HEAD) and tail == (1000 - analise.CLIP_TAIL, 1004)


def test_spool_extract_and_trim(tmp_path):
    spool = Spool(tmp_path / "rolo")
    for sec in range(0, 120, 2):
        spool.add(Frame(True, f"I{sec};".encode()), float(sec))
        spool.add(Frame(False, b"p;"), None)
    out = tmp_path / "x.es"
    assert spool.extract([(10, 13)], out)
    assert out.read_bytes() == b"I10;p;I12;p;"
    spool.add(Frame(True, b"repetido;"), 50.0)  # nova tentativa do download: fica de fora
    spool.add(Frame(False, b"p;"), None)
    spool.trim([(40, 45)], before=100)  # pedaços de 30 s: fica o de 30-58 (pedido) e o atual
    assert spool.extract([(40, 43)], out) and out.read_bytes() == b"I40;p;I42;p;"
    assert not spool.extract([(0, 5)], out)  # já apagados
    assert not spool.extract([(60, 65)], out)
    assert spool.extract([(110, 111)], out)
    spool.close()
    assert not (tmp_path / "rolo").exists()


class WhiteBoxDetector:
    """'Pessoa' = retângulo branco no vídeo de teste."""

    def detect(self, rgb, min_score=0.3):
        ys, xs = np.nonzero(rgb.mean(axis=2) > 200)
        if not len(xs):
            return np.zeros((0, 5), np.float32)
        return np.array([[xs.min(), ys.min(), xs.max() + 1, ys.max() + 1, 0.9]], np.float32)


class FakeFace:
    def __init__(self):
        self.embedding = np.ones(128, np.float32) / np.sqrt(128)
        self.quality = 0.9
        self.crop = np.zeros((112, 112, 3), np.uint8)


class FakeModels:
    people = WhiteBoxDetector()
    faces = None
    encoder = None
    face_ready = False
    missing = ["sface.onnx"]

    def photo(self, path):
        if "sem-rosto" in path.read_bytes().decode(errors="ignore"):
            return {"face": None, "faces": 0, "appearance": None}
        return {"face": FakeFace(), "faces": 1, "appearance": np.ones(88, np.float32) / np.sqrt(88)}


@pytest.fixture(scope="module")
def box_video(tmp_path_factory) -> bytes:
    """40 s, 15 quadros/s, quadro I a cada 2 s; um retângulo branco dos 6 aos 30 s."""
    out = tmp_path_factory.mktemp("pessoas") / "box.hevc"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=320x180:r=15:d=40",
            "-vf", "drawbox=x=100:y=40:w=40:h=100:color=white:t=fill:enable='between(t,6,30)'",
            "-c:v", "libx265", "-x265-params", "log-level=none:repeat-headers=1:keyint=30:min-keyint=30:scenecut=0:bframes=0",
            "-f", "hevc", str(out),
        ],
        check=True,
    )
    return out.read_bytes()


@pytest.mark.parametrize("timed", [True, False], ids=["hora-nos-quadros", "sem-hora"])
async def test_scan_finds_who_stayed_and_cuts_the_video(box_video, make_cfg, timed):
    # Sem hora nos quadros, ela sai do começo do arquivo e da contagem de quadros.
    rec = wrap_timed(box_video, START if timed else None)
    files = [{"Channel": 1, "FileName": "/idea0/2026-12-08/002/14.00.00-14.00.40[R][@1][0].h264", "BeginTime": "2026-12-08 14:00:00", "EndTime": "2026-12-08 14:00:40", "FileLength": hex(len(rec) // 1024)[2:]}]
    dvr = await FakeDVR(files=files, recording=rec).start()
    try:
        cfg = make_cfg(dvr.port)
        worker = Worker(cfg, models=FakeModels())
        scan = worker.db.create_scan([2], "2026-12-08 14:00", "2026-12-08 14:00:40", 15)
        await worker.run_scan(worker.db.scan(scan["id"]))
    finally:
        await dvr.stop()
    scan = worker.db.scan(scan["id"])
    assert scan["state"] == DONE, scan
    assert scan["progress"] == 1.0
    cam = scan["detail"]["cameras"]["2"]
    assert cam["state"] == "pronta" and cam["people"] == 1 and cam["stayed"] == 1 and not cam["errors"]
    (p,) = worker.db.passages(scan["id"], "todas")
    assert p["begin"] == "2026-12-08 14:00:06" and p["end"] == "2026-12-08 14:00:30"
    assert p["stayed"] and p["seconds"] == 24 and p["clip"] == 1
    assert p["file"]["FileName"].endswith("[0].h264")
    for kind in ("recorte", "quadro", "video"):
        assert worker.db.passage_path(p["id"], kind).stat().st_size > 0
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_tag_string,display_aspect_ratio", "-of", "default=nw=1", str(worker.db.passage_path(p["id"], "video"))],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "hvc1" in probe and "16:9" in probe
    duration = float(probe.split("duration=")[1].split()[0])
    assert 30 <= duration <= 38  # 24 s de visita + 5 antes + 4 depois, em GOPs de 2 s
    assert not list((cfg.data_dir / "pessoas" / "rolo").glob("*/*.es"))  # rolo apagado no fim


async def test_scan_without_recordings_and_dvr_down(make_cfg):
    dvr = await FakeDVR(files=[]).start()
    try:
        worker = Worker(make_cfg(dvr.port), models=FakeModels())
        scan = worker.db.create_scan([1], "2026-12-08 14:00", "2026-12-08 15:00", 15)
        await worker.run_scan(worker.db.scan(scan["id"]))
    finally:
        await dvr.stop()
    scan = worker.db.scan(scan["id"])
    assert scan["state"] == DONE and scan["total"] == 0
    assert scan["detail"]["cameras"]["1"]["errors"] == ["nenhuma gravação nesse período"]

    worker = Worker(make_cfg(1), models=FakeModels())  # porta fechada: DVR fora do ar
    scan = worker.db.create_scan([1], "2026-12-08 14:00", "2026-12-08 15:00", 15)
    await worker.run_scan(worker.db.scan(scan["id"]))
    scan = worker.db.scan(scan["id"])
    assert scan["state"] == "erro" and "câmera 1" in scan["error"]


async def test_photos_are_analyzed(make_cfg):
    worker = Worker(make_cfg(1), models=FakeModels())
    person = worker.db.create_person("Carteiro")
    ok = worker.db.add_photo(person["id"], b"\xff\xd8\xff foto")
    bad = worker.db.add_photo(person["id"], b"\xff\xd8\xff sem-rosto")
    loop = asyncio.get_running_loop()
    for photo in worker.db.pending_photos():
        await worker.process_photo(loop, photo)
    assert worker.db.photo(ok["id"])["state"] == PHOTO_READY
    assert worker.db.photo(bad["id"])["state"] == PHOTO_NO_FACE
    assert "sface" in worker.db.photo(bad["id"])["error"]  # sem o modelo, explica o motivo
    rows = worker.db.db.execute("SELECT COUNT(*) FROM rostos WHERE foto_id = ?", (ok["id"],)).fetchone()[0]
    assert rows == 1


def test_only_one_worker_at_a_time(make_cfg):
    import fcntl

    from zoio.analise import run_worker

    cfg = make_cfg()
    lock_path = cfg.data_dir / "pessoas" / "servico.lock"
    lock_path.parent.mkdir(parents=True)
    with open(lock_path, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(SystemExit, match="Outro serviço"):
            run_worker(cfg)


# ---------------------------------------------------------------- modelos de verdade (quando instalados)


@pytest.fixture(scope="module")
def models():
    pytest.importorskip("onnxruntime")
    from zoio.visao import Models

    return Models(threads=1)


def test_person_detector_on_empty_scene(models):
    blank = np.full((360, 640, 3), 90, np.uint8)
    assert models.people.detect(blank).shape == (0, 5)


def test_face_tools(models):
    from zoio.visao import FACE_TEMPLATE, align_face, appearance, similarity_transform

    assert models.faces is not None  # o YuNet vem no pacote
    assert len(models.faces.detect(np.zeros((100, 140, 3), np.uint8))) == 0
    src = FACE_TEMPLATE * 2.5 + [30, 40]
    m = similarity_transform(src, FACE_TEMPLATE)
    back = (m[:, :2] @ src.T).T + m[:, 2]
    assert np.allclose(back, FACE_TEMPLATE, atol=1e-6)
    img = np.random.default_rng(0).integers(0, 255, (400, 400, 3), dtype=np.uint8)
    assert align_face(img, src.reshape(-1)).shape == (112, 112, 3)
    look = appearance(img, [100, 50, 200, 350])
    assert look.shape == (88,) and abs(float(look @ look) - 1) < 1e-5


def test_photo_with_face_model_if_present(models, tmp_path):
    if not models.face_ready:
        pytest.skip("sface.onnx não está instalado (o instalador baixa no Pi)")
    from PIL import Image

    path = tmp_path / "vazia.jpg"
    Image.new("RGB", (400, 300), (120, 120, 120)).save(path)
    assert models.photo(path)["face"] is None
