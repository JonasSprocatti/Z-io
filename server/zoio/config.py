"""Configuração lida de variáveis de ambiente e de um arquivo .env opcional."""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from .esphome import EspHomeError, decode_key

DEFAULT_ENV_FILE = "/etc/zoio/zoio.env"


def read_env_file(path: str | Path) -> dict[str, str]:
    """Lê linhas KEY=VALOR (aceita `export`, aspas e comentários)."""
    values: dict[str, str] = {}
    p = Path(path)
    if not p.is_file():
        return values
    # utf-8-sig: o Bloco de Notas do Windows pode gravar uma marca invisível no começo
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, raw = line.partition("=")
        values[key.strip()] = _env_value(raw.strip())
    return values


def _env_value(raw: str) -> str:
    """Valor entre aspas segue as regras do shell. Sem aspas, vale o resto da
    linha (com espaços, como `Câmera 1,Câmera 2`), até um ` #` de comentário."""
    if raw[:1] in ("'", '"'):
        try:
            parts = shlex.split(raw, comments=True)
            return parts[0] if parts else ""
        except ValueError:
            pass
    return re.split(r"\s+#", raw, maxsplit=1)[0].strip()


@dataclass
class Camera:
    number: int  # 1..N, como aparece no DVR e na URL RTSP
    name: str
    hidden: bool = False  # escondida pelo app (canal sem câmera, por exemplo)
    default_name: str = ""  # nome do zoio.env, que volta quando o nome do app é apagado

    def __post_init__(self):
        self.default_name = self.default_name or self.name

    @property
    def main(self) -> str:
        return f"cam{self.number}"

    @property
    def sub(self) -> str:
        return f"cam{self.number}_sub"


@dataclass
class Config:
    dvr_host: str
    dvr_user: str
    dvr_pass: str
    dvr_port: int = 34567
    rtsp_port: int = 554
    cameras: list[Camera] = field(default_factory=list)
    listen_host: str = "127.0.0.1"
    listen_port: int = 8080
    go2rtc_url: str = "http://127.0.0.1:1984"
    data_dir: Path = Path("/var/lib/zoio")
    allowed_users: set[str] = field(default_factory=set)
    device_approval: bool = True
    session_days: int = 30
    alerts: bool = True
    notify_channels: set[int] = field(default_factory=set)  # vazio = todas
    notify_cooldown: int = 300
    cache_max_mb: int = 2048
    # Folga livre no cartão (disco.py): abaixo dela, o Zóio apaga as cópias de gravações do
    # app; se ainda faltar, a busca de pessoas espera e o app não abre gravação nova.
    min_free_mb: int = 1000
    # Proporção da imagem na tela. O DVR manda o sub (352x240) e os canais em
    # 1080N (960x1080) "espremidos", e a câmera é 16:9. None = como chega.
    video_aspect: str | None = "16:9"
    push_contact: str = "mailto:zoio@localhost"
    # Porteiro: placa ESPHome do portão (vazio = sem portaria)
    gate_host: str | None = None
    gate_port: int = 6053
    gate_audio_port: int = 6054  # UDP da conversa (componente zoio_conversa)
    gate_key: str | None = None
    gate_name: str = "zoio-porteiro"
    gate_camera: int | None = None
    garage_cameras: list[int | None] = field(default_factory=list)  # na ordem das garagens
    garage_names: list[str] = field(default_factory=list)
    bell_names: list[str] = field(default_factory=list)  # uma campainha por casa, na ordem
    garage_travel: int = 30  # segundos que o motor leva para abrir ou fechar
    gate_error: str | None = None  # configuração do porteiro com problema
    # Pessoas nas gravações (serviço zoio-pessoas)
    pessoas_threads: int = 3  # núcleos para o detector (o Pi 3 tem 4; sobra um para o resto)
    pessoas_max_mb: int = 3000  # espaço para os vídeos curtos das buscas
    # Modo PC: endereço do Zóio (o do app, pelo Tailscale) para o PC de casa pegar as buscas
    pessoas_server: str | None = None

    @property
    def min_free(self) -> int:
        return max(0, self.min_free_mb) * 1024 * 1024

    @property
    def gate_enabled(self) -> bool:
        """A portaria só funciona com a aprovação de aparelhos ligada."""
        return bool(self.gate_host and self.gate_key and self.device_approval)

    def garage_name(self, n: int) -> str:
        return self.garage_names[n - 1] if n - 1 < len(self.garage_names) and self.garage_names[n - 1] else f"Garagem {n}"

    def bell_name(self, n: int) -> str:
        return self.bell_names[n - 1] if n - 1 < len(self.bell_names) and self.bell_names[n - 1] else f"Casa {n}"

    def garage_camera(self, n: int) -> int | None:
        return self.garage_cameras[n - 1] if n - 1 < len(self.garage_cameras) else None

    @property
    def rtsp_base(self) -> str:
        return f"rtsp://{self.dvr_host}:{self.rtsp_port}"

    def rtsp_url(self, number: int, sub: bool) -> str:
        return (
            f"{self.rtsp_base}/user={self.dvr_user}&password={self.dvr_pass}"
            f"&channel={number}&stream={1 if sub else 0}.sdp?real_stream"
        )

    def camera(self, number: int) -> Camera | None:
        return next((c for c in self.cameras if c.number == number), None)


def _flag(raw: str) -> bool:
    return raw.strip().lower() not in ("0", "false", "no", "nao", "não", "off")


def _int_set(raw: str) -> set[int]:
    return {int(x) for x in raw.replace(" ", "").split(",") if x}


def _aspect(raw: str) -> str | None:
    raw = raw.strip().lower()
    if raw == "original":
        return None
    w, sep, h = raw.partition(":")
    if not (sep and w.isdigit() and h.isdigit() and int(w) and int(h)):
        raise SystemExit(f"ZOIO_VIDEO_ASPECT inválido: {raw!r} (use 16:9, 4:3 ou original)")
    return f"{int(w)}:{int(h)}"


def load(env_file: str | None = None) -> Config:
    env_path = Path(env_file or os.environ.get("ZOIO_ENV_FILE", DEFAULT_ENV_FILE))
    env = read_env_file(env_path)
    env.update({k: v for k, v in os.environ.items() if k.startswith(("DVR_", "ZOIO_", "GO2RTC_"))})
    server = env.get("ZOIO_SERVIDOR", "").strip().rstrip("/") or None
    if server and not server.startswith("https://"):
        raise SystemExit(f"ZOIO_SERVIDOR precisa começar com https:// (o endereço do app), não {server!r}")
    # No PC (modo PC), os dados ficam ao lado do arquivo de configuração e a análise usa
    # todos os núcleos (até 8); no Pi, /var/lib/zoio e 3 núcleos (sobra um para o resto).
    default_dir = str(env_path.resolve().parent / "dados") if server else "/var/lib/zoio"
    default_threads = str(min(8, os.cpu_count() or 4)) if server else "3"

    missing = [k for k in ("DVR_HOST", "DVR_USER", "DVR_PASS") if not env.get(k)]
    if missing:
        raise SystemExit(f"Configuração incompleta, faltam: {', '.join(missing)}")

    count = int(env.get("ZOIO_CHANNELS", "8"))
    names = [n.strip() for n in env.get("ZOIO_CHANNEL_NAMES", "").split(",")]
    hidden = _int_set(env.get("ZOIO_HIDE_CHANNELS", ""))
    cameras = [
        Camera(i, names[i - 1] if i - 1 < len(names) and names[i - 1] else f"Câmera {i}")
        for i in range(1, count + 1)
        if i not in hidden
    ]
    host, _, port = env.get("ZOIO_LISTEN", "127.0.0.1:8080").rpartition(":")
    gate_key, gate_error = env.get("ZOIO_GATE_KEY") or None, None
    if gate_key:
        try:
            decode_key(gate_key)
        except EspHomeError as exc:
            gate_key, gate_error = None, f"ZOIO_GATE_KEY: {exc}"
    numbers = {c.number for c in cameras}

    def camera_ref(raw: str) -> int | None:  # câmera que não existe é ignorada
        raw = raw.strip()
        return int(raw) if raw.isdigit() and int(raw) in numbers else None

    garage_cameras = [camera_ref(x) for x in env["ZOIO_GARAGE_CAMERAS"].split(",")] if env.get("ZOIO_GARAGE_CAMERAS", "").strip() else []
    return Config(
        dvr_host=env["DVR_HOST"],
        dvr_user=env["DVR_USER"],
        dvr_pass=env["DVR_PASS"],
        dvr_port=int(env.get("DVR_PORT", "34567")),
        rtsp_port=int(env.get("DVR_RTSP_PORT", "554")),
        cameras=cameras,
        listen_host=host or "127.0.0.1",
        listen_port=int(port),
        go2rtc_url=env.get("GO2RTC_URL", "http://127.0.0.1:1984").rstrip("/"),
        data_dir=Path(env.get("ZOIO_DATA_DIR") or default_dir),
        allowed_users={u.strip().lower() for u in env.get("ZOIO_ALLOWED_USERS", "").split(",") if u.strip()},
        device_approval=_flag(env.get("ZOIO_DEVICE_APPROVAL", "1")),
        session_days=int(env.get("ZOIO_SESSION_DAYS", "30")),
        alerts=_flag(env.get("ZOIO_ALERTS", "1")),
        notify_channels=_int_set(env.get("ZOIO_NOTIFY_CHANNELS", "")),
        notify_cooldown=int(env.get("ZOIO_NOTIFY_COOLDOWN", "300")),
        cache_max_mb=int(env.get("ZOIO_CACHE_MAX_MB", "2048")),
        min_free_mb=int(env.get("ZOIO_MIN_FREE_MB") or "1000"),
        video_aspect=_aspect(env.get("ZOIO_VIDEO_ASPECT") or "16:9"),
        push_contact=env.get("ZOIO_PUSH_CONTACT", "mailto:zoio@localhost"),
        gate_host=env.get("ZOIO_GATE_HOST") or None,
        gate_port=int(env.get("ZOIO_GATE_PORT", "6053")),
        gate_audio_port=int(env.get("ZOIO_GATE_AUDIO_PORT", "6054")),
        gate_key=gate_key,
        gate_name=env.get("ZOIO_GATE_NAME", "zoio-porteiro"),
        gate_camera=camera_ref(env.get("ZOIO_GATE_CAMERA", "")),
        garage_cameras=garage_cameras,
        garage_names=[n.strip() for n in env.get("ZOIO_GARAGE_NAMES", "").split(",")] if env.get("ZOIO_GARAGE_NAMES", "").strip() else [],
        bell_names=[n.strip() for n in env.get("ZOIO_BELL_NAMES", "").split(",")] if env.get("ZOIO_BELL_NAMES", "").strip() else [],
        garage_travel=int(env.get("ZOIO_GARAGE_TRAVEL", "30")),
        gate_error=gate_error,
        pessoas_threads=max(1, int(env.get("ZOIO_PESSOAS_THREADS") or default_threads)),
        pessoas_max_mb=int(env.get("ZOIO_PESSOAS_MAX_MB", "3000")),
        pessoas_server=server,
    )
