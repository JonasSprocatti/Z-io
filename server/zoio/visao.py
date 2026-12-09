"""Visão do Zóio: pessoas, rostos e cor da roupa, só com CPU (feito para o Raspberry Pi).

Usa o ONNX Runtime e três modelos pequenos:

- yolo26n.onnx: YOLO26n (Ultralytics, AGPL-3.0) exportado com a supressão de
  caixas embutida. Entrada 1x3x384x640 (RGB 0-1, com faixas cinza 114), saída
  1x100x6 (x1, y1, x2, y2, confiança, classe). Classe 0 = pessoa.
- yunet.onnx: detector de rostos YuNet 2023mar (OpenCV Zoo, MIT), com a entrada
  de tamanho livre (múltiplo de 32). Entrada BGR 0-255.
- sface.onnx: reconhecimento facial SFace 2021dec (OpenCV Zoo, Apache-2.0). O
  rosto alinhado (112x112, RGB 0-255) vira 128 números; dois rostos da mesma
  pessoa dão similaridade (cosseno) acima de ~0,36.

O YOLO e o YuNet vêm no pacote (zoio/modelos). O SFace é grande (37 MB) e o
instalador baixa para /opt/zoio/modelos. Sem ele, a busca de pessoas funciona,
mas sem rostos.
"""

from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageOps

PACKAGE_MODELS = Path(__file__).parent / "modelos"
MODEL_DIRS = (Path("/opt/zoio/modelos"), PACKAGE_MODELS)
PERSON_MODEL = "yolo26n.onnx"
FACE_MODEL = "yunet.onnx"
FACE_ID_MODEL = "sface.onnx"

PERSON = 0
FACE_MATCH = 0.363  # limiar do SFace (cosseno) indicado pela OpenCV para "mesma pessoa"

# Onde ficam os olhos, o nariz e os cantos da boca no rosto alinhado (112x112) do SFace.
FACE_TEMPLATE = np.array(
    [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]],
    dtype=np.float64,
)


def find_model(name: str) -> Path | None:
    dirs = [Path(os.environ["ZOIO_MODELOS"])] if os.environ.get("ZOIO_MODELOS") else []
    for d in [*dirs, *MODEL_DIRS]:
        if (d / name).is_file():
            return d / name
    return None


def _session(path: Path, threads: int) -> ort.InferenceSession:
    so = ort.SessionOptions()
    so.intra_op_num_threads = threads
    so.inter_op_num_threads = 1
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.log_severity_level = 3
    return ort.InferenceSession(str(path), so, providers=["CPUExecutionProvider"])


def resize(rgb: np.ndarray, width: int, height: int) -> np.ndarray:
    if rgb.shape[1] == width and rgb.shape[0] == height:
        return rgb
    return np.asarray(Image.fromarray(rgb).resize((max(1, width), max(1, height)), Image.BILINEAR))


def _nms(boxes: np.ndarray, scores: np.ndarray, threshold: float) -> list[int]:
    """Supressão de caixas sobrepostas; boxes em x1, y1, x2, y2."""
    order = scores.argsort()[::-1]
    area = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    keep: list[int] = []
    while order.size:
        i = order[0]
        keep.append(int(i))
        rest = order[1:]
        w = np.clip(np.minimum(boxes[i, 2], boxes[rest, 2]) - np.maximum(boxes[i, 0], boxes[rest, 0]), 0, None)
        h = np.clip(np.minimum(boxes[i, 3], boxes[rest, 3]) - np.maximum(boxes[i, 1], boxes[rest, 1]), 0, None)
        inter = w * h
        iou = inter / np.maximum(area[i] + area[rest] - inter, 1e-6)
        order = rest[iou < threshold]
    return keep


# ---------------------------------------------------------------- pessoas


class PersonDetector:
    def __init__(self, path: Path, threads: int = 3):
        self.sess = _session(path, threads)
        inp = self.sess.get_inputs()[0]
        self.input = inp.name
        self.h, self.w = int(inp.shape[2]), int(inp.shape[3])

    def detect(self, rgb: np.ndarray, min_score: float = 0.3) -> np.ndarray:
        """Pessoas na imagem: matriz N x 5 (x1, y1, x2, y2, confiança) em pixels da imagem."""
        h, w = rgb.shape[:2]
        s = min(self.w / w, self.h / h)
        nw, nh = round(w * s), round(h * s)
        img = resize(rgb, nw, nh)
        dx, dy = (self.w - nw) // 2, (self.h - nh) // 2
        canvas = np.full((self.h, self.w, 3), 114, np.uint8)
        canvas[dy : dy + nh, dx : dx + nw] = img
        x = canvas.transpose(2, 0, 1)[None].astype(np.float32) * np.float32(1 / 255)
        out = self.sess.run(None, {self.input: x})[0][0]
        out = out[(out[:, 4] >= min_score) & (np.rint(out[:, 5]) == PERSON)]
        boxes = (out[:, :4] - np.array([dx, dy, dx, dy], np.float32)) / s
        boxes[:, [0, 2]] = boxes[:, [0, 2]].clip(0, w)
        boxes[:, [1, 3]] = boxes[:, [1, 3]].clip(0, h)
        ok = (boxes[:, 2] - boxes[:, 0] >= 4) & (boxes[:, 3] - boxes[:, 1] >= 8)
        return np.column_stack([boxes[ok], out[ok, 4]]).astype(np.float32)


# ---------------------------------------------------------------- rostos


class FaceDetector:
    """YuNet: devolve N x 15 (x, y, largura, altura, 5 pontos x/y, confiança), como a OpenCV."""

    STRIDES = (8, 16, 32)

    def __init__(self, path: Path, threads: int = 1, score: float = 0.7, nms: float = 0.3):
        self.sess = _session(path, threads)
        self.input = self.sess.get_inputs()[0].name
        self.outputs = [o.name for o in self.sess.get_outputs()]
        self.score, self.nms = score, nms

    def detect(self, rgb: np.ndarray) -> np.ndarray:
        h, w = rgb.shape[:2]
        ph, pw = math.ceil(h / 32) * 32, math.ceil(w / 32) * 32
        blob = np.zeros((1, 3, ph, pw), np.float32)
        blob[0, :, :h, :w] = rgb[..., ::-1].transpose(2, 0, 1)  # o YuNet foi treinado em BGR
        outs = dict(zip(self.outputs, self.sess.run(None, {self.input: blob})))
        found = []
        for s in self.STRIDES:
            cols = pw // s
            cls = outs[f"cls_{s}"][0, :, 0].clip(0, 1)
            obj = outs[f"obj_{s}"][0, :, 0].clip(0, 1)
            score = np.sqrt(cls * obj)
            idx = np.nonzero(score >= self.score)[0]
            if not idx.size:
                continue
            bbox = outs[f"bbox_{s}"][0][idx]
            kps = outs[f"kps_{s}"][0][idx]
            r, c = (idx // cols).astype(np.float32), (idx % cols).astype(np.float32)
            bw, bh = np.exp(bbox[:, 2]) * s, np.exp(bbox[:, 3]) * s
            x1 = (c + bbox[:, 0]) * s - bw / 2
            y1 = (r + bbox[:, 1]) * s - bh / 2
            pts = np.empty_like(kps)
            pts[:, 0::2] = (kps[:, 0::2] + c[:, None]) * s
            pts[:, 1::2] = (kps[:, 1::2] + r[:, None]) * s
            found.append(np.column_stack([x1, y1, bw, bh, pts, score[idx]]))
        if not found:
            return np.zeros((0, 15), np.float32)
        faces = np.concatenate(found)
        xyxy = np.column_stack([faces[:, 0], faces[:, 1], faces[:, 0] + faces[:, 2], faces[:, 1] + faces[:, 3]])
        return faces[_nms(xyxy, faces[:, 14], self.nms)].astype(np.float32)


def similarity_transform(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
    """Matriz 2x3 (escala, rotação e deslocamento) que leva src em dst (Umeyama)."""
    src, dst = src.astype(np.float64), dst.astype(np.float64)
    mu_s, mu_d = src.mean(0), dst.mean(0)
    sc, dc = src - mu_s, dst - mu_d
    cov = dc.T @ sc / len(src)
    u, sig, vt = np.linalg.svd(cov)
    d = np.ones(2)
    if np.linalg.det(u) * np.linalg.det(vt) < 0:
        d[-1] = -1
    rot = u @ np.diag(d) @ vt
    var = (sc**2).sum() / len(src)
    scale = (sig * d).sum() / var if var > 0 else 1.0
    m = np.zeros((2, 3))
    m[:, :2] = scale * rot
    m[:, 2] = mu_d - scale * rot @ mu_s
    return m


def align_face(rgb: np.ndarray, landmarks: np.ndarray) -> np.ndarray:
    """Recorta o rosto em 112x112 com os olhos e a boca no lugar que o SFace espera."""
    m = similarity_transform(landmarks.reshape(5, 2), FACE_TEMPLATE)
    a = np.linalg.inv(m[:, :2])
    # O PIL pede o caminho inverso (para cada pixel da saída, de onde ler na
    # entrada) e mede a partir do centro dos pixels; o +0,5 deixa igual à OpenCV.
    t = -a @ m[:, 2] + 0.5 - a @ np.array([0.5, 0.5])
    coeffs = (a[0, 0], a[0, 1], t[0], a[1, 0], a[1, 1], t[1])
    img = Image.fromarray(rgb).transform((112, 112), Image.AFFINE, coeffs, resample=Image.BILINEAR)
    return np.asarray(img)


class FaceEncoder:
    def __init__(self, path: Path, threads: int = 1):
        self.sess = _session(path, threads)
        self.input = self.sess.get_inputs()[0].name

    def embed(self, aligned_rgb: np.ndarray) -> np.ndarray:
        x = aligned_rgb.astype(np.float32).transpose(2, 0, 1)[None]  # RGB 0-255, sem normalizar
        v = self.sess.run(None, {self.input: x})[0][0].astype(np.float32)
        n = float(np.linalg.norm(v))
        return v / n if n else v


def face_pose(face: np.ndarray) -> float:
    """1 = de frente, 0 = de perfil (pela posição do nariz entre os olhos)."""
    re, le, nose = face[4:6], face[6:8], face[8:10]
    eye_dist = float(np.linalg.norm(le - re))
    if eye_dist < 1:
        return 0.0
    mid = (re + le) / 2
    off = abs(float(nose[0] - mid[0])) / eye_dist
    return max(0.0, 1.0 - off / 0.5)


@dataclass
class FaceShot:
    """Um rosto achado: vetor do SFace, o recorte alinhado e uma nota de qualidade (0-1)."""

    embedding: np.ndarray
    crop: np.ndarray
    quality: float
    width: float  # largura do rosto em pixels reais da câmera


# ---------------------------------------------------------------- roupa


REGIONS = ((0.2, 0.12, 0.8, 0.5), (0.25, 0.5, 0.75, 0.9))  # tronco e pernas, dentro da caixa
APPEARANCE_SIZE = 2 * (12 * 3 + 8)
FULL_BODY = 1.8  # altura/largura mínima da pessoa numa foto enviada para valer a cor da roupa


def appearance(rgb: np.ndarray, box) -> np.ndarray:
    """Cores da roupa: histograma de matiz e saturação (cores) e de brilho (cinzas)
    do tronco e das pernas. Vetor normalizado; o produto escalar de dois vetores
    vai de 0 (nada a ver) a 1 (iguais)."""
    x1, y1, x2, y2 = (float(v) for v in box[:4])
    w, h = x2 - x1, y2 - y1
    parts = []
    for rx1, ry1, rx2, ry2 in REGIONS:
        a, b = int(y1 + ry1 * h), int(y1 + ry2 * h)
        c, d = int(x1 + rx1 * w), int(x1 + rx2 * w)
        crop = rgb[max(a, 0) : max(b, a + 1), max(c, 0) : max(d, c + 1)]
        hist = np.zeros(12 * 3 + 8, np.float32)
        if crop.size:
            hsv = np.asarray(Image.fromarray(crop).resize((12, 16), Image.BILINEAR).convert("HSV"), np.int32).reshape(-1, 3)
            hue, sat, val = hsv[:, 0], hsv[:, 1], hsv[:, 2]
            color = (sat > 50) & (val > 40)
            hb = hue[color] * 12 // 256
            sb = np.minimum((sat[color] - 51) * 3 // 205, 2)
            hist[:36] = np.bincount(hb * 3 + sb, minlength=36)[:36]
            hist[36:] = np.bincount(val[~color] * 8 // 256, minlength=8)[:8]
            hist /= max(float(hist.sum()), 1.0)
        parts.append(np.sqrt(hist))
    v = np.concatenate(parts)
    n = float(np.linalg.norm(v))
    return (v / n if n else v).astype(np.float32)


def is_night(rgb: np.ndarray) -> bool:
    """Imagem do infravermelho (sem cor)."""
    small = rgb[::8, ::8].astype(np.int16)
    spread = small.max(axis=2) - small.min(axis=2)
    return float(spread.mean()) < 6.0


# ---------------------------------------------------------------- tudo junto


class Models:
    """Carrega os modelos uma vez. Sem o SFace (ou o YuNet), fica sem rostos."""

    def __init__(self, threads: int = 3):
        person = find_model(PERSON_MODEL)
        if person is None:
            raise FileNotFoundError(f"modelo {PERSON_MODEL} não encontrado (reinstale o Zóio)")
        self.people = PersonDetector(person, threads)
        self.missing: list[str] = []
        face, face_id = find_model(FACE_MODEL), find_model(FACE_ID_MODEL)
        self.faces = FaceDetector(face) if face else None
        self.encoder = FaceEncoder(face_id) if face_id else None
        if face is None:
            self.missing.append(FACE_MODEL)
        if face_id is None:
            self.missing.append(FACE_ID_MODEL)

    @property
    def face_ready(self) -> bool:
        return self.faces is not None and self.encoder is not None

    def face_in(self, rgb: np.ndarray, min_width: float = 24.0, scale: float = 1.0) -> FaceShot | None:
        """O melhor rosto de uma imagem (recorte da cabeça ou foto enviada).

        `scale` diz quantos pixels da imagem valem um pixel real da câmera (o
        recorte pode ter sido ampliado); rostos com menos de `min_width` pixels
        reais de largura não servem para reconhecer."""
        if not self.face_ready:
            return None
        faces = self.faces.detect(rgb)
        best, best_q = None, 0.0
        for f in faces:
            real_w = float(f[2]) / scale
            if real_w < min_width:
                continue
            pose = face_pose(f)
            if pose < 0.3:
                continue
            q = float(f[14]) * min(1.0, real_w / 64.0) * (0.5 + 0.5 * pose)
            if q > best_q:
                best, best_q = f, q
        if best is None:
            return None
        crop = align_face(rgb, best[4:14])
        return FaceShot(self.encoder.embed(crop), crop, best_q, float(best[2]) / scale)

    def photo(self, path: Path) -> dict:
        """Analisa uma foto enviada: o maior rosto (para reconhecer) e a roupa da maior pessoa."""
        img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
        img.thumbnail((1280, 1280))
        rgb = np.asarray(img)
        result: dict = {"face": None, "faces": 0, "appearance": None}
        if self.face_ready:
            for side in (800, 1280):
                s = min(1.0, side / max(rgb.shape[:2]))
                small = resize(rgb, round(rgb.shape[1] * s), round(rgb.shape[0] * s))
                faces = self.faces.detect(small)
                faces = faces[faces[:, 2] >= 20] if len(faces) else faces
                if len(faces):
                    result["faces"] = len(faces)
                    biggest = faces[np.argmax(faces[:, 2] * faces[:, 3])]
                    crop = align_face(small, biggest[4:14])
                    result["face"] = FaceShot(self.encoder.embed(crop), crop, float(biggest[14]), float(biggest[2]) / s)
                    break
        people = self.people.detect(resize(rgb, 640, round(640 * rgb.shape[0] / rgb.shape[1])) if rgb.shape[1] > 640 else rgb, 0.4)
        if len(people):
            s = rgb.shape[1] / 640 if rgb.shape[1] > 640 else 1.0
            box = people[np.argmax((people[:, 2] - people[:, 0]) * (people[:, 3] - people[:, 1]))]
            # Só de corpo inteiro: numa foto de perto, "tronco" e "pernas" cairiam no rosto e no peito.
            if box[3] - box[1] >= FULL_BODY * (box[2] - box[0]):
                result["appearance"] = appearance(rgb, box[:4] * s)
        return result


def benchmark(models: Models, rounds: int = 5) -> dict:
    """Tempo de cada modelo, em ms (para `zoio pessoas testar`)."""
    rng = np.random.default_rng(1)
    frame = rng.integers(0, 255, (360, 640, 3), dtype=np.uint8)
    out = {}
    models.people.detect(frame)
    t = time.perf_counter()
    for _ in range(rounds):
        models.people.detect(frame)
    out["pessoas_ms"] = (time.perf_counter() - t) / rounds * 1000
    if models.face_ready:
        head = rng.integers(0, 255, (192, 160, 3), dtype=np.uint8)
        models.faces.detect(head)
        t = time.perf_counter()
        for _ in range(rounds):
            models.faces.detect(head)
        out["rostos_ms"] = (time.perf_counter() - t) / rounds * 1000
        face = rng.integers(0, 255, (112, 112, 3), dtype=np.uint8)
        models.encoder.embed(face)
        t = time.perf_counter()
        for _ in range(rounds):
            models.encoder.embed(face)
        out["reconhecer_ms"] = (time.perf_counter() - t) / rounds * 1000
    return out
