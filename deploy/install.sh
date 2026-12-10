#!/usr/bin/env bash
# Instala ou atualiza o Zóio no Raspberry Pi. Rode de dentro do repositório:
#   sudo ./deploy/install.sh
# Pode rodar de novo a qualquer momento; não apaga a configuração nem os dados.
set -euo pipefail

GO2RTC_VERSION="${GO2RTC_VERSION:-1.9.9}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Rode com sudo: sudo $0" >&2
  exit 1
fi

# Com o cartão quase cheio, a instalação para no meio (apt, pip): melhor avisar antes.
FREE_MB="$(df -Pm / | awk 'NR==2 {print $4}')"
if [[ "${FREE_MB:-0}" -lt 200 ]]; then
  echo "Pouco espaço no cartão: ${FREE_MB:-?} MB livres. Libere espaço e rode de novo." >&2
  echo "Como: README, 'Cartão do Pi cheio' (https://github.com/JonasSprocatti/Z-io#cartão-do-pi-cheio)" >&2
  exit 1
fi

echo "==> Pacotes do sistema"
apt-get update -qq
apt-get install -y -qq python3-venv python3-aiohttp python3-cryptography ffmpeg curl >/dev/null
apt-get clean  # os pacotes baixados já foram instalados: não precisam ocupar o cartão

echo "==> Usuário e pastas"
id zoio &>/dev/null || useradd --system --home /var/lib/zoio --shell /usr/sbin/nologin zoio
install -d -o root -g zoio -m 750 /etc/zoio
install -d -o zoio -g zoio -m 750 /var/lib/zoio
install -d -m 755 /opt/zoio/bin

echo "==> Servidor do Zóio"
[[ -x /opt/zoio/venv/bin/python ]] || python3 -m venv --system-site-packages /opt/zoio/venv
# As dependências vêm do apt (já compiladas para o Pi); o pip só instala o Zóio.
/opt/zoio/venv/bin/pip install -q --no-deps --upgrade "$REPO/server"
/opt/zoio/venv/bin/python -c "import aiohttp, cryptography; print('    aiohttp', aiohttp.__version__)"

echo "==> Pessoas nas gravações (detector de pessoas e de rostos)"
# Versões fixas, testadas no Pi 3 (Ubuntu 22.04, ARM 64 bits). Sem as dependências
# opcionais do onnxruntime (sympy, protobuf...): só a inferência é usada.
PESSOAS_PKGS="numpy==2.2.6 onnxruntime==1.23.2 av==17.1.0 pillow==12.3.0"
SFACE_URL="https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx"
SFACE_SHA256="0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"
PESSOAS=1
# shellcheck disable=SC2086
if ! /opt/zoio/venv/bin/pip install -q --no-deps --only-binary=:all: $PESSOAS_PKGS; then
  echo "    não consegui instalar as bibliotecas da busca de pessoas; o resto do Zóio segue normal"
  PESSOAS=0
fi
install -d -m 755 /opt/zoio/modelos
if [[ $PESSOAS == 1 ]] && ! echo "$SFACE_SHA256  /opt/zoio/modelos/sface.onnx" | sha256sum -c --status 2>/dev/null; then
  echo "    baixando o modelo de reconhecimento de rostos (SFace, 39 MB)…"
  if curl -fsSL -o /opt/zoio/modelos/sface.onnx.new "$SFACE_URL" \
    && echo "$SFACE_SHA256  /opt/zoio/modelos/sface.onnx.new" | sha256sum -c --status; then
    chmod 644 /opt/zoio/modelos/sface.onnx.new
    mv /opt/zoio/modelos/sface.onnx.new /opt/zoio/modelos/sface.onnx
  else
    rm -f /opt/zoio/modelos/sface.onnx.new
    echo "    não consegui baixar o modelo de rostos: a busca acha as pessoas, mas sem reconhecer rostos."
    echo "    Rode o instalador de novo mais tarde."
  fi
fi
if [[ $PESSOAS == 1 ]]; then
  /opt/zoio/venv/bin/python -c "import onnxruntime, av, numpy, PIL; print('    onnxruntime', onnxruntime.__version__, '| av', av.__version__)"
fi

echo "==> go2rtc $GO2RTC_VERSION"
case "$(uname -m)" in
  aarch64|arm64) ARCH=arm64 ;;
  armv7l|armv6l) ARCH=arm ;;
  x86_64) ARCH=amd64 ;;
  *) echo "Arquitetura não suportada: $(uname -m)" >&2; exit 1 ;;
esac
if ! /opt/zoio/bin/go2rtc -version 2>/dev/null | grep -q "$GO2RTC_VERSION"; then
  curl -fsSL -o /opt/zoio/bin/go2rtc.new \
    "https://github.com/AlexxIT/go2rtc/releases/download/v${GO2RTC_VERSION}/go2rtc_linux_${ARCH}"
  chmod 755 /opt/zoio/bin/go2rtc.new
  mv /opt/zoio/bin/go2rtc.new /opt/zoio/bin/go2rtc
  sha256sum /opt/zoio/bin/go2rtc
fi

echo "==> Configuração"
if [[ ! -f /etc/zoio/zoio.env ]]; then
  install -o root -g zoio -m 640 "$REPO/deploy/zoio.env.example" /etc/zoio/zoio.env
  # Aproveita as credenciais do teste anterior (~/.zoio-dvr.env), se existirem.
  OLD="$(getent passwd "${SUDO_USER:-root}" | cut -d: -f6)/.zoio-dvr.env"
  if [[ -f "$OLD" ]]; then
    for key in DVR_HOST DVR_USER DVR_PASS; do
      value="$(bash -c "set -a; . '$OLD'; printf '%s' \"\${$key:-}\"")"
      if [[ -n "$value" ]]; then
        python3 - "$key" "$value" <<'PY'
import sys, re, shlex
key, value = sys.argv[1], sys.argv[2]
path = "/etc/zoio/zoio.env"
text = open(path, encoding="utf-8").read()
text = re.sub(rf"^{key}=.*$", f"{key}={shlex.quote(value)}", text, count=1, flags=re.M)
open(path, "w", encoding="utf-8").write(text)
PY
      fi
    done
    echo "    credenciais copiadas de $OLD"
  else
    echo "    edite /etc/zoio/zoio.env e coloque a senha do DVR"
  fi
fi

echo "==> Atalho de linha de comando (sudo zoio ...)"
cat > /usr/local/bin/zoio <<'SH'
#!/bin/sh
# Atalho para a linha de comando do Zóio. Roda como o usuário do serviço.
# Exemplos: sudo zoio aparelhos | sudo zoio aparelhos aprovar ABCD-EFGH | sudo zoio check
exec sudo -u zoio env ZOIO_ENV_FILE=/etc/zoio/zoio.env /opt/zoio/venv/bin/python -m zoio "$@"
SH
chmod 755 /usr/local/bin/zoio

echo "==> Serviços"
install -m 644 "$REPO/deploy/zoio.service" /etc/systemd/system/zoio.service
install -m 644 "$REPO/deploy/zoio-go2rtc.service" /etc/systemd/system/zoio-go2rtc.service
install -m 644 "$REPO/deploy/zoio-pessoas.service" /etc/systemd/system/zoio-pessoas.service
systemctl daemon-reload
systemctl enable -q zoio-go2rtc zoio
systemctl restart zoio-go2rtc zoio
if [[ $PESSOAS == 1 ]]; then
  systemctl enable -q zoio-pessoas
  systemctl restart zoio-pessoas
else
  systemctl disable -q --now zoio-pessoas 2>/dev/null || true
fi

echo "==> Acesso pelo Tailscale (só aparelhos da sua rede Tailscale)"
if command -v tailscale >/dev/null; then
  # Se o Serve ainda não foi liberado na conta, o tailscale mostra um link e
  # fica esperando. O timeout evita que o instalador trave nesse ponto.
  if SERVE_OUT="$(timeout 20 tailscale serve --bg --https=443 http://127.0.0.1:8080 2>&1)"; then
    NAME="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
    echo "    Abra https://$NAME no celular ou no computador (com o Tailscale ligado)."
  else
    echo "    Não consegui ativar o 'tailscale serve'. O Tailscale respondeu:"
    printf '%s\n' "$SERVE_OUT" | grep -v '^\s*$' | tail -n 6 | sed 's/^/      /' || true
    echo "    Libere o Serve pelo link acima (ou ative MagicDNS e HTTPS em https://login.tailscale.com/admin/dns)"
    echo "    e rode: sudo tailscale serve --bg --https=443 http://127.0.0.1:8080"
  fi
else
  echo "    Tailscale não encontrado."
fi

sleep 2
systemctl --no-pager --lines=0 status zoio zoio-go2rtc zoio-pessoas | grep -E "●|Active:" || true
echo "Pronto."
echo "  Testar o DVR:            sudo zoio check"
echo "  Ver aparelhos:           sudo zoio aparelhos"
echo "  Aprovar o 1º aparelho:   abra o Zóio nele e rode: sudo zoio aparelhos aprovar CÓDIGO"
echo "  Pessoas nas gravações:   aba Pessoas no app, ou: sudo zoio pessoas testar / estado"
