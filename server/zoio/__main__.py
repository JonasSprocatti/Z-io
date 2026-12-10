"""Linha de comando: `python -m zoio serve | go2rtc-config ARQUIVO | check | aparelhos | portao | pessoas`."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sys
import time
from datetime import datetime, timedelta

import aiohttp
from aiohttp import web

from . import clips, config, devices, disco, dvrip, esphome, go2rtc
from .alarms import EventBus
from .app import create_app
from .esphome import EspHomeError
from .pessoas import CANCELLING, RUNNING, STUCK_AFTER, Pessoas, PessoasError
from .porteiro import GateError, Porteiro
from .store import Store
from .xmstream import Demuxer

STATUS = {devices.PENDING: "aguardando", devices.APPROVED: "aprovado", devices.REVOKED: "revogado"}


FMT = "%Y-%m-%d %H:%M:%S"


async def check(cfg: config.Config, download: bool = False, alarm_seconds: float = 15) -> int:
    """Testa login, relógio, busca de gravações, alarmes e, se pedido, um
    download curto. Só lê do DVR, sem mudar nada nele. Devolve quantos testes falharam."""
    failures = 0
    newest: tuple[config.Camera, dict] | None = None
    print(f"DVR {cfg.dvr_host}:{cfg.dvr_port}…")
    async with dvrip.Connection(cfg.dvr_host, cfg.dvr_port, cfg.dvr_user, cfg.dvr_pass) as conn:
        print(f"  login ok (sessão 0x{conn.session:08X}, keepalive {conn.alive_interval}s)")

        try:
            shown = await conn.clock()
            local = datetime.now().astimezone()
            diff = (datetime.strptime(shown, FMT) - local.replace(tzinfo=None)).total_seconds()
            print(f"  relógio do DVR: {shown}; Pi: {local.strftime(FMT)} {local.tzname()} (diferença {diff:+.0f}s)")
            if abs(diff) > 120:
                print("  atenção: o relógio do DVR difere do Pi. Confira o fuso e o horário de verão nos dois.")
        except (dvrip.DVRIPError, ValueError, asyncio.TimeoutError) as exc:
            print(f"  relógio do DVR: não consegui ler ({exc or exc.__class__.__name__})")

        end = datetime.now()
        begin = end - timedelta(hours=24)
        for cam in cfg.cameras:
            files = await conn.query_files(cam.number - 1, begin.strftime(FMT), end.strftime(FMT))
            print(f"  {cam.name}: {len(files)} gravações nas últimas 24h")
            for f in files:
                if newest is None or f["BeginTime"] > newest[1]["BeginTime"]:
                    newest = (cam, f)
        if newest:
            print(f"  mais recente: {json.dumps(newest[1], ensure_ascii=False)}")

        events: list[dict] = []
        try:
            await conn.subscribe_alarms(events.append)
            print(f"  ouvindo alarmes por {alarm_seconds:g}s…")
            await asyncio.sleep(alarm_seconds)
            print(f"  {len(events)} alarmes recebidos")
            for e in events[:5]:
                print(f"    {e}")
        except (dvrip.DVRIPError, asyncio.TimeoutError) as exc:
            failures += 1
            print(f"  alarmes: FALHOU ({exc or 'sem resposta do DVR'}). Rode com -v para ver os pacotes.")

    if download:
        if newest is None:
            print("  download: nenhuma gravação nas últimas 24h para testar")
        else:
            try:
                await check_download(cfg, *newest)
            except Exception as exc:
                failures += 1
                print(f"  download: FALHOU ({exc or exc.__class__.__name__}). Rode com -v para ver os pacotes.")
    return failures


async def check_download(cfg: config.Config, cam: config.Camera, entry: dict, limit: int = 3 * 1024 * 1024) -> None:
    """Baixa só o começo (até `limit` bytes) de uma gravação e converte para MP4."""
    print(f"  baixando até {limit // 1024 // 1024} MB de {entry['FileName']} ({cam.name})…")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    raw, out = cfg.data_dir / "check.es", cfg.data_dir / "check.mp4"
    demux = Demuxer()
    received = 0
    started = time.monotonic()
    try:
        with raw.open("wb") as f:
            async with dvrip.Connection(cfg.dvr_host, cfg.dvr_port, cfg.dvr_user, cfg.dvr_pass) as conn:
                async with contextlib.aclosing(conn.download(entry["FileName"], entry["BeginTime"], entry["EndTime"])) as chunks:
                    async for chunk in chunks:
                        received += len(chunk)
                        f.write(demux.feed(chunk))
                        if received >= limit:
                            break
        elapsed = max(time.monotonic() - started, 0.001)
        info = demux.info
        print(
            f"  recebidos {received / 1e6:.1f} MB em {elapsed:.1f}s ({received / 1e6 / elapsed:.2f} MB/s): "
            f"{info.codec} {info.width}x{info.height} {info.fps} fps, {info.video_frames} quadros de vídeo, "
            f"{info.audio_frames} de áudio, {info.skipped_bytes} bytes ignorados"
        )
        if info.video_frames == 0:
            raise RuntimeError("o DVR não mandou vídeo")
        await clips.remux(raw, out, info.codec or "hevc", info.fps or 15)
    finally:
        raw.unlink(missing_ok=True)
    probe = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_name,width,height",
        "-of", "compact=p=0:nk=1", str(out), stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await probe.communicate()
    print(f"  MP4 ok: {out} ({' | '.join(stdout.decode().split())})")


def manage_devices(cfg: config.Config, action: str | None, ref: str | None, common: bool, deny: bool = False) -> int:
    """Lista, aprova ou revoga aparelhos direto no banco (o servidor vê na hora)."""
    store = Store(cfg.data_dir / "zoio.db")
    manager = devices.Devices(store, cfg.session_days)
    try:
        if action is None or action == "listar":
            items = store.devices()
            if not items:
                print("Nenhum aparelho cadastrado. Abra o Zóio no aparelho para ele aparecer aqui.")
            for d in items:
                seen = datetime.fromtimestamp(d["last_seen"]).strftime("%d/%m %H:%M") if d["last_seen"] else "nunca"
                extras = (" (admin)" if d["admin"] else "") + (" (portaria)" if d["gate"] else "") + (f" (casa {d['house']})" if d["house"] else "")
                extras += " (PC da análise)" if d.get("role") == devices.PC_ROLE else ""
                print(f"{d['code']}  {STATUS.get(d['status'], d['status']):<10} {d['name']}{extras}  · visto: {seen}  · id {d['id']}")
            if not cfg.device_approval:
                print("Atenção: a aprovação de aparelhos está desligada (ZOIO_DEVICE_APPROVAL=0).")
            return 0
        if not ref:
            print("Informe o código do aparelho (ex.: ABCD-EFGH) ou o id.", file=sys.stderr)
            return 2
        device = manager.find(ref)
        if action == "aprovar":
            device = manager.approve(device["id"], admin=not common, by="pi")
            kind = "PC da análise (só a busca de pessoas)" if device.get("role") == devices.PC_ROLE else ("comum" if common else "administrador (pode aprovar outros)")
            print(f"Aprovado: {device['name']} ({device['code']}), {kind}.")
        elif action == "revogar":
            manager.revoke(device["id"])
            print(f"Revogado: {device['name']} ({device['code']}). As sessões dele caíram.")
        elif action == "excluir":
            manager.delete(device["id"])
            print(f"Excluído: {device['name']} ({device['code']}). Ele pode pedir acesso de novo.")
        elif action == "portao":
            device = manager.set_gate(device["id"], not deny)
            print(f"{device['name']} ({device['code']}) {'pode' if device['gate'] else 'não pode mais'} usar a portaria (portão, garagens e campainha).")
        return 0
    except devices.DeviceError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()


def manage_porteiro(cfg: config.Config, action: str, door: str | None, seconds: float = 60) -> int:
    """Testa a placa do porteiro, abre o portão, aciona uma garagem ou escuta o rádio pelo Pi."""
    if cfg.gate_error:
        print(f"Erro na configuração: {cfg.gate_error}", file=sys.stderr)
        return 1
    if not cfg.gate_enabled:
        print("Portaria não configurada: defina ZOIO_GATE_HOST e ZOIO_GATE_KEY no /etc/zoio/zoio.env.", file=sys.stderr)
        return 1

    async def radio(porteiro: Porteiro) -> int:
        print(f"Escutando o rádio da placa por {seconds:.0f} s. Aperte cada botão do controle perto dela,")
        print("um de cada vez, e abra e feche cada garagem que tiver sensor sem fio.", flush=True)
        codes: list[tuple[int, str]] = []

        def on_code(protocol: int, code: str) -> None:
            codes.append((protocol, code))
            print(f"  {len(codes)}. protocolo {protocol}, código {code} ({len(code)} bits)", flush=True)

        await porteiro.radio(seconds, on_code)
        if not codes:
            print("Nenhum código chegou. Confira o receptor (DATA no GPIO8, VCC no 3V3) e a antena.", file=sys.stderr)
            return 1
        print("Anote qual botão ou sensor gerou cada código e ponha no secrets.yaml da placa")
        print("(radio_protocolo, radio_garagem_N, sensor_protocolo, sensor_garagem_N_abriu/_fechou).")
        return 0

    async def run() -> int:
        store = Store(cfg.data_dir / "zoio.db")
        porteiro = Porteiro(cfg, store, EventBus())
        try:
            if action == "radio":
                return await radio(porteiro)
            async with porteiro.session():
                info = porteiro.info
                if action == "testar":
                    print(f"Placa {info['name']} ({info['mac'] or 'MAC ?'}), {info['version']}")
                    print(f"  botões: {', '.join(info['buttons']) or 'nenhum'}")
                    print(f"  sensores: {', '.join(info['sensors']) or 'nenhum'}")
                    for d in porteiro.doors.values():
                        extra = "" if d.kind == "portao" else (" (com sensor)" if d.sensor else " (sem sensor: só acionar)")
                        print(f"  porta {d.id}: {d.name}{extra}" + (f", câmera {d.camera}" if d.camera else ""))
                    bells = porteiro.bell_list()
                    if len(bells) > 1:
                        print("  campainhas: " + ", ".join(b["name"] for b in bells))
                    else:
                        print("  campainha: " + ("ok" if bells else "não encontrada"))
                    if info.get("exit_button"):
                        print("  botão de saída: ok")
                    if "portao" not in porteiro.doors:
                        print("  atenção: não achei o botão abrir_portao.")
                        return 1
                    return 0
                target = "portao" if action == "abrir" else (door or "")
                if target not in porteiro.doors:
                    print(f"Porta desconhecida: {target or '(nenhuma)'}. Portas: {', '.join(porteiro.doors) or 'nenhuma'}", file=sys.stderr)
                    return 2
                async with aiohttp.ClientSession() as http:
                    porteiro.http = http
                    event = await porteiro.act(target, "abrir" if target == "portao" else "acionar", "Pi", None)
            if event["detail"]["error"]:
                print(f"Falhou: {event['detail']['error']}", file=sys.stderr)
                return 1
            print(f"{event['detail']['name']}: {event['status'].lower()}." + (" Foto salva." if event["detail"]["photo"] else ""))
            return 0
        except (EspHomeError, GateError) as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1
        finally:
            store.close()

    return asyncio.run(run())


def _size(n: int) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def manage_pessoas(cfg: config.Config, args) -> int:
    """Busca de pessoas nas gravações pela linha de comando (o serviço zoio-pessoas faz o trabalho)."""
    action = args.acao
    if action == "pc":
        from .pc import run_pc  # o PC de casa faz a análise e manda o resultado para o Pi

        return run_pc(cfg, verbose=args.verbose)
    if action == "worker":
        from .analise import run_worker  # numpy e ONNX só aqui: o servidor não carrega

        run_worker(cfg)
        return 0
    if action == "testar":
        from .analise import self_test

        return self_test(cfg)
    store = Store(cfg.data_dir / "zoio.db")
    db = Pessoas(store, cfg.data_dir)
    try:
        worker = db.worker_status()
        if action == "buscar":
            if not (args.cameras and args.inicio and args.fim):
                print('Use: sudo zoio pessoas buscar --cameras 2,7 --inicio "2026-12-08 11:40" --fim "2026-12-08 21:00"', file=sys.stderr)
                return 2
            cams = [int(x) for x in args.cameras.replace(" ", "").split(",") if x]
            unknown = [c for c in cams if cfg.camera(c) is None]
            if unknown:
                print(f"Câmera desconhecida: {', '.join(map(str, unknown))}", file=sys.stderr)
                return 2
            # Sem --pc: onde o app manda (o PC de casa, a não ser que a análise no Pi esteja ligada)
            scan = db.create_scan(cams, args.inicio, args.fim, args.minimo, by="Pi", runner="pc" if args.pc else None)
            on_pc = scan["runner"] == "pc"
            where = "do PC de casa" if on_pc else "do Pi"
            print(f"Busca {scan['id']} na fila {where}: câmeras {', '.join(map(str, scan['cameras']))}, de {scan['begin']} a {scan['end']} (fica quem parou {scan['min_stay']} s ou mais).")
            if on_pc and not db.pc_status()["online"]:
                print("Atenção: o PC de casa não está conectado. Abra o Zóio no PC (atalho \"Zoio no PC\"); a busca espera por ele.", file=sys.stderr)
            elif not on_pc and not worker["online"]:
                print("Atenção: o serviço zoio-pessoas não está rodando. Veja: sudo systemctl status zoio-pessoas", file=sys.stderr)
            print(f"Acompanhe com: sudo zoio pessoas estado {scan['id']}  (ou no app, aba Pessoas)")
            return 0
        if action == "estado":
            db.release_stale()
            pi_on = db.pi_enabled()
            print("Onde analisar: " + ("no PC de casa e no Pi" if pi_on else "só no PC de casa (o Pi não analisa vídeo; para mudar: app › Pessoas)"))
            state = "rodando" if worker["online"] else "PARADO (sudo systemctl status zoio-pessoas)"
            role = "análise e fotos" if pi_on else "lê as fotos de Procurar por foto"
            print(f"Serviço do Pi ({role}): {state}" + (f", sem rostos (falta {', '.join(worker['missing'])})" if worker.get("missing") else ""))
            pc = db.pc_status()
            if pc.get("at"):
                seen = datetime.fromtimestamp(pc["at"]).strftime("%d/%m %H:%M")
                print(f"PC de casa: {'conectado' if pc['online'] else 'desligado'} ({pc.get('name') or 'PC'}, visto {seen})")
            disk = disco.status(cfg.data_dir, cfg.min_free)
            if disk["free"] is not None:
                low = " POUCO ESPAÇO: libere espaço no Pi (README, 'Cartão do Pi cheio')." if disk["low"] else ""
                print(f"Cartão do Pi: {disco.size_text(disk['free'])} livres de {disco.size_text(disk['total'])} (o Zóio guarda {disco.size_text(disk['reserve'])} de folga).{low}")
            scans = [db.scan(args.busca)] if args.busca else db.scans(10)
            for scan in scans:
                if scan is None:
                    print("Busca não encontrada.", file=sys.stderr)
                    return 1
                d = scan["detail"] or {}
                pct = f" {scan['progress'] * 100:.0f}%" if scan["state"] in (RUNNING, CANCELLING) else ""
                eta = f", faltam ~{d.get('eta_text')}" if scan["state"] == RUNNING and d.get("eta") else ""
                where = " no PC" if scan.get("runner") == "pc" else ""
                idle = scan.get("idle")
                if idle is not None:  # há quanto tempo não avança: para saber se travou
                    eta += f", PARADA há {idle // 60} min" if idle >= STUCK_AFTER else f", atualizada há {idle} s"
                space = d.get("space") if scan["state"] == RUNNING else None
                if space:
                    eta += f", ESPERANDO ESPAÇO {'no PC' if space.get('where') == 'pc' else 'no cartão'}"
                print(f"#{scan['id']} {scan['state']}{where}{pct}{eta} · câmeras {','.join(map(str, scan['cameras']))} · {scan['begin'][:16]} a {scan['end'][:16]} · {scan['stayed']} ficaram, {scan['total']} passagens")
                for cam, c in (d.get("cameras") or {}).items():
                    extra = f", até {c['until'][11:16]}" if c.get("until") else ""
                    gb = f", baixado {_size(c['received'])} de {_size(c['bytes'])}" if c.get("bytes") else ""
                    print(f"    câmera {cam}: {c['state']}{extra}{gb}" + (f" · erros: {'; '.join(c['errors'])}" if c.get("errors") else ""))
                if scan.get("error"):
                    print(f"    erro: {scan['error']}")
            if not scans:
                print("Nenhuma busca ainda.")
            return 0
        if action == "resultado":
            if not args.busca or db.scan(args.busca) is None:
                print("Informe o número da busca (veja com: sudo zoio pessoas estado).", file=sys.stderr)
                return 2
            items = db.passages(args.busca, "todas" if args.todas else "paradas", limit=1000)
            if not items:
                print("Nenhuma pessoa " + ("encontrada." if args.todas else "parou na frente das câmeras (use --todas para ver quem só passou)."))
            for p in items:
                tags = [t for t, ok in (("rosto", p["faces"]), ("vídeo", p["clip"]), ("noite", p["night"]), ("imóvel o tempo todo", p["still"])) if ok]
                kind = "ficou" if p["stayed"] and not p["still"] else "passou"
                print(f"{p['begin']}  câmera {p['camera']}  {kind} {p['seconds']:.0f} s" + (f"  ({', '.join(tags)})" if tags else ""))
            return 0
        if action == "parar":
            if not args.busca:
                print("Informe o número da busca.", file=sys.stderr)
                return 2
            scan = db.cancel_scan(args.busca)
            print(f"Busca {scan['id']}: {scan['state']}.")
            return 0
    except PessoasError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 2


def main() -> None:
    parser = argparse.ArgumentParser(prog="zoio")
    parser.add_argument("--env", help="arquivo de configuração (padrão: /etc/zoio/zoio.env)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="inicia o servidor")
    g = sub.add_parser("go2rtc-config", help="gera a configuração do go2rtc")
    g.add_argument("path")
    c = sub.add_parser("check", help="testa a conexão com o DVR")
    c.add_argument("--baixar", action="store_true", help="também baixa o começo da gravação mais recente e converte para MP4")
    d = sub.add_parser("aparelhos", help="lista, aprova ou revoga aparelhos")
    d.add_argument("acao", nargs="?", choices=["listar", "aprovar", "revogar", "excluir", "portao"])
    d.add_argument("codigo", nargs="?", help="código mostrado no aparelho (ex.: ABCD-EFGH) ou id")
    d.add_argument("--comum", action="store_true", help="aprova sem permissão de aprovar outros aparelhos nem de usar a portaria")
    d.add_argument("--nao", action="store_true", help="com 'portao': tira a permissão de portaria")
    pt = sub.add_parser("portao", help="placa do porteiro: gerar chave, testar, abrir o portão, acionar uma garagem ou escutar o rádio")
    pt.add_argument("acao", choices=["chave", "testar", "abrir", "acionar", "radio"])
    pt.add_argument("porta", nargs="?", help="com 'acionar': garagem_1, garagem_2...")
    pt.add_argument("--segundos", type=float, default=60, help="com 'radio': quanto tempo escutar (padrão 60)")
    pe = sub.add_parser("pessoas", help="pessoas nas gravações: buscar num período, ver o andamento e o resultado")
    pe.add_argument("acao", choices=["buscar", "estado", "resultado", "parar", "testar", "worker", "pc"])
    pe.add_argument("busca", nargs="?", type=int, help="número da busca (com estado, resultado e parar)")
    pe.add_argument("--cameras", help="com 'buscar': câmeras separadas por vírgula, ex.: 2,7")
    pe.add_argument("--inicio", help='com \'buscar\': começo, hora do DVR ("AAAA-MM-DD HH:MM")')
    pe.add_argument("--fim", help='com \'buscar\': fim ("AAAA-MM-DD HH:MM")')
    pe.add_argument("--minimo", type=int, default=15, help="com 'buscar': segundos parado para contar como 'ficou' (padrão 15)")
    pe.add_argument("--todas", action="store_true", help="com 'resultado': mostra também quem só passou")
    pe.add_argument("--pc", action="store_true", help="com 'buscar': analisa no PC de casa (o padrão, a não ser que a análise no Pi esteja ligada no app)")
    args = parser.parse_args()

    if args.cmd == "portao" and args.acao == "chave":  # não precisa da configuração
        print(esphome.new_key())
        print("Use a mesma chave em ZOIO_GATE_KEY (/etc/zoio/zoio.env) e em api_key (secrets da placa).", file=sys.stderr)
        return

    if args.cmd == "pessoas" and args.acao == "pc":
        pass  # numa janela do PC: só a hora e o recado; o detalhe vai para um arquivo (pc.setup_logging)
    else:
        logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    cfg = config.load(args.env)

    if args.cmd == "serve":
        web.run_app(create_app(cfg), host=cfg.listen_host, port=cfg.listen_port, print=None)
    elif args.cmd == "go2rtc-config":
        print(go2rtc.write(cfg, args.path))
    elif args.cmd == "check":
        sys.exit(1 if asyncio.run(check(cfg, download=args.baixar)) else 0)
    elif args.cmd == "aparelhos":
        sys.exit(manage_devices(cfg, args.acao, args.codigo, args.comum, args.nao))
    elif args.cmd == "portao":
        sys.exit(manage_porteiro(cfg, args.acao, args.porta, args.segundos))
    elif args.cmd == "pessoas":
        sys.exit(manage_pessoas(cfg, args))


if __name__ == "__main__":
    main()
