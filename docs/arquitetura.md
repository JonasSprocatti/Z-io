# Arquitetura do Zóio

## Restrições que guiaram as escolhas

| Restrição | Consequência |
|---|---|
| Raspberry Pi 3B (4 núcleos ARM fracos, 1 GB de RAM) | Nada de recodificar vídeo no Pi: só repasse e remux. A única análise de imagem (busca de pessoas) roda no PC de casa; no Pi, só se ligada, num serviço separado com prioridade baixa. |
| DVR Xiongmai AHB8004R-MH-NVT, firmware V4.03 | RTSP na porta 554 para o ao vivo. DVRIP na porta 34567 para gravações e alarmes (testado em 26/10/2026). |
| Tudo em H.265 hoje | O ao vivo depende de o navegador tocar H.265. A recomendação é passar o fluxo secundário para H.264. |
| Acesso fora de casa só para aparelhos autorizados | Tailscale. Nenhuma porta aberta no roteador, e a nuvem XMEye fica de fora do app. |
| Android, iOS, desktop e web | Um único app web instalável (PWA), sem lojas nem builds por plataforma. |

## Componentes

### go2rtc (`zoio-go2rtc.service`)
Binário único em Go, leve, que converte RTSP em MSE/HLS para o navegador sem recodificar. A configuração é gerada pelo Zóio a cada início (`python -m zoio go2rtc-config`) a partir do `/etc/zoio/zoio.env`. Assim a senha do DVR não fica em nenhum arquivo do repositório. Ele escuta só em `127.0.0.1:1984`, com RTSP, WebRTC e RTMP desligados.

Fluxos: `camN` (principal, para a tela cheia) e `camN_sub` (secundário, para a grade).

### zoio (`zoio.service`)
Servidor Python (aiohttp) com quatro papéis:

1. **App e API.** Serve o PWA (`server/zoio/web/`) e a API em `/api/*`.
2. **Proxy do ao vivo.** `/live/*` repassa ao go2rtc só o player (`video-stream.js`), o WebSocket e o HLS, e só para os fluxos conhecidos (`camN` e `camN_sub`). A API de administração do go2rtc, que permite criar fontes novas e até rodar comandos, nunca fica acessível.
3. **Gravações** (`clips.py`, `dvrip.py`, `xmstream.py`). Busca com `OPFileQuery` (paginada, 64 por vez) e download com `OPPlayBack`/`DownloadStart`. O fluxo privado da Xiongmai (quadros `00 00 01 FC/FD/FA/F9`) é desmontado em Annex B, e o ffmpeg faz o remux para MP4 (`-c copy`, com `hvc1` para o Safari tocar H.265). Um download por vez, com progresso, e cache em disco com limite (`ZOIO_CACHE_MAX_MB`).
4. **Alertas** (`alarms.py`, `push.py`). Uma conexão DVRIP fica permanentemente inscrita nos alarmes (`AlarmSet` 1500 → `AlarmInfo` 1504), com keepalive e reconexão automática. O DVR repete "Start" enquanto há movimento, e só as transições são gravadas no SQLite (retenção de 30 dias). As telas abertas recebem os eventos por SSE (`/api/events/stream`). As notificações usam Web Push (RFC 8291/8292) implementado direto com `cryptography`: o conteúdo vai cifrado, o serviço de push da Apple ou do Google só entrega, e o Pi só faz conexões de saída. Há um intervalo mínimo por câmera (`ZOIO_NOTIFY_COOLDOWN`).

### zoio-pessoas (`zoio-pessoas.service`)
Serviço separado que procura pessoas nas gravações (`analise.py`, `visao.py`). O app não carrega nada dele: os dois conversam só pelo SQLite. O app cria a busca (`buscas`, estado "na fila") e lê o andamento e o resultado (`passagens`, `rostos`, `procuradas`, `fotos`); o serviço pega a próxima busca do Pi, escreve o andamento a cada 2 s e avisa que está vivo a cada 15 s (chave `pessoas_worker`). A análise no Pi vem desligada (chave `pessoas_pi`): aí o serviço não pega buscas, só lê as fotos de "Procurar por foto", carregando os modelos quando chega uma e soltando depois de 10 minutos sem uso. As imagens e os vídeos ficam em `/var/lib/zoio/pessoas/`.

Para cada câmera, ele lista os arquivos do período, baixa um por vez com fila limitada (`dvrip.download(max_chunks=...)`: o TCP segura o DVR quando a análise fica para trás), lê a hora gravada em cada quadro I (`xmstream.Demuxer.frames`), guarda o vídeo sem recodificar num rolo de pedaços de 30 s e decodifica só os quadros I com o PyAV. Um filtro de movimento barato decide quando rodar o YOLO26n; um acompanhamento simples (sobreposição, distância, tamanho e cor da roupa) junta as detecções em passagens. Rostos: YuNet na cabeça recortada da imagem original, alinhamento pelos 5 pontos e SFace (128 números). Para quem parou, o vídeo da visita sai do rolo por remux do ffmpeg. Modelos com o ONNX Runtime na CPU, 3 threads (`ZOIO_PESSOAS_THREADS`); systemd com `Nice=15`, `CPUWeight=20`, `IOWeight=20` e `MemoryMax=600M`. Detalhes em [pessoas.md](pessoas.md).

### Modo PC (`pc.py`, fora do Pi)
No Pi 3 a análise leva perto de 1 s por quadro. A mesma análise (`analise.Scan`) também roda no PC de casa, com um adaptador no lugar do SQLite que conversa com o Pi pelo endereço do app (Tailscale): o programa do PC é um aparelho com o papel `pc`, aprovado pelo código como os outros, que só alcança `/api/pessoas/pc/*`. Cada busca tem um lugar (`runner`: `pi` ou `pc`); o PC pega as dele com um contrato (`lease`) que vai em cada pedido, manda o andamento a cada 2 s (a resposta diz se é para parar ou passar a vez) e cada pessoa num multipart conferido pelo Pi. O andamento informado nunca passa à frente das pessoas ainda não enviadas, para quem continuar a busca (o Pi, se o PC sumir) não perder ninguém. O PC baixa direto do DVR, com a senha num arquivo local (`pc.env`). Parar ou mudar a busca de lugar anota a hora do pedido (`asked_at`); sem confirmação de quem está com ela em 2 minutos, o Pi resolve sozinho e troca o contrato. Os erros de rede, do DVR e do disco viram frases em português (`erros.py`), e o rastro técnico fica no log.

### Tailscale serve
Publica `https://<pi>.<tailnet>.ts.net` → `http://127.0.0.1:8080`, com certificado válido (necessário para PWA, service worker e Web Push) e o cabeçalho `Tailscale-User-Login`, que o Zóio confere quando `ZOIO_ALLOWED_USERS` está definido.

## Aprovação de aparelhos (`devices.py`)

Mesmo dentro da VPN, cada aparelho precisa ser aprovado individualmente:

1. **Chave do aparelho.** O app gera um par ECDSA P-256 pela WebCrypto com `extractable: false` e guarda no IndexedDB. Nem o JavaScript do app consegue ler a chave privada, só pedir assinaturas.
2. **Cadastro.** `POST /api/devices/register` envia a chave pública (JWK). O servidor valida o ponto na curva e calcula o **código** (8 caracteres base32 do SHA-256 da chave, 40 bits), que aparece na tela do aparelho. Há no máximo 10 pedidos pendentes, e os mais antigos saem.
3. **Aprovação pelo código.** Um aparelho administrador digita o código visto na tela do aparelho novo (`POST /api/devices/approve`), ou o dono do Pi roda `zoio aparelhos aprovar CÓDIGO`. Aprovar pelo código, e não clicando num item da lista, impede que um intruso com o mesmo nome seja aprovado por engano.
4. **Entrada.** `POST /api/devices/challenge` devolve um desafio aleatório de uso único, válido por 2 minutos. O aparelho assina `zoio-login\n<desafio>\n<id>` e envia para `POST /api/devices/login`. Com a assinatura válida e o aparelho aprovado, o servidor cria uma sessão: um token aleatório de 256 bits num cookie `HttpOnly; Secure; SameSite=Strict`, guardado no banco só como SHA-256. A validade se renova com o uso.
5. **Revogação.** Apaga as sessões e as inscrições de push do aparelho na hora. Um aparelho revogado não consegue se recadastrar com a mesma chave até ser excluído da lista. O último administrador não pode ser revogado pelo app, para ninguém ficar trancado para fora. O Pi sempre pode.

Exceções sem sessão: a "casca" do app (`/`, `/web/*`, `/sw.js`, manifesto), os endpoints de cadastro e entrada e os segmentos HLS do go2rtc que trazem um `id` de sessão válido. O player nativo do iPhone antigo busca esses segmentos sozinho e nem sempre manda o cookie. O `id` é aleatório (`crypto/rand`, ~47 bits) e só existe depois que um aparelho aprovado abriu o WebSocket do ao vivo.

## Portaria (`esphome.py`, `porteiro.py`, `conversa.py`)

Uma placa ESP32-S3 com ESPHome no portão tem três relés (fechadura e as botoeiras das duas garagens), um sensor magnético por garagem, o botão da campainha, um microfone e um alto-falante. O tempo de cada pulso está gravado no firmware. O Zóio fala com ela pela API nativa do ESPHome (porta 6053), cifrada com Noise e uma chave de 32 bytes, implementada direto com `cryptography`.

A conexão fica sempre aberta: o Zóio assina os estados da placa, recebe na hora a campainha, os sensores das garagens e o sinal do Wi-Fi, manda um ping a cada 20 s e reconecta sozinho com espera crescente. O estado de cada porta (aberta, em movimento, incerta depois de um Parar) e as ações permitidas são calculados no servidor e vão para o app por SSE (`portaria`).

`POST /api/portaria/act` recebe `{door, action}` e exige sessão de um aparelho com a permissão `gate` e uma assinatura nova do aparelho sobre `zoio-portaria\n<desafio>\n<id>\n<porta>\n<ação>` (desafio de `POST /api/portaria/challenge`). O servidor só aceita a ação que o estado permite (fechar só com o sensor dizendo "aberta"; durante o movimento, só parar) e espera 5 s entre dois comandos da mesma porta. Cada comando, cada toque da campainha e cada mudança de sensor que não veio do Zóio vira um evento (`Portao`, `Garagem` ou `Campainha`) no SQLite, com uma foto do fluxo principal da câmera daquela porta (quadro do go2rtc). A campainha vai por push urgente para os aparelhos com a permissão; os comandos avisam os outros administradores.

A conversa usa o WebSocket `GET /api/portaria/conversa`: o app manda o desafio assinado (ação `conversar`), e o Zóio passa a ser a ponte entre o WebSocket e a placa, com áudio PCM de 16 kHz nos dois sentidos. Entre o Pi e a placa o áudio vai por UDP (porta 6054 da placa), com AES-128-GCM e uma chave sorteada a cada conversa, entregue pela API cifrada (`conversa_iniciar`). Uma conversa por vez; os outros aparelhos veem quem está falando. Detalhes em [porteiro.md](porteiro.md).

## Segurança

- Nenhum serviço escuta fora do `127.0.0.1`. O único caminho de fora é a VPN (hoje, o Tailscale; alternativas em [acesso-remoto.md](acesso-remoto.md)). A exceção é a conversa com o portão: enquanto ela dura, o Zóio abre um socket UDP ligado só ao endereço da placa, que descarta tudo o que não vier cifrado com a chave daquela conversa.
- Cada aparelho precisa ser aprovado (seção acima). A VPN é a primeira trava, e a aprovação é a segunda.
- A portaria exige, além disso, a permissão do aparelho e uma assinatura nova a cada comando, presa à porta e à ação. A placa não tem página web nem OTA.
- `ZOIO_ALLOWED_USERS` restringe a logins específicos do Tailscale.
- Content-Security-Policy restrita: só scripts do próprio Zóio, sem iframes nem objetos, e conexões só com o próprio endereço.
- Pedidos com `Origin` de outro site são recusados (CSRF e WebSocket entre origens).
- Os nomes de arquivo e os horários das gravações são validados. O id do clipe é um hash, e o caminho nunca vem do cliente.
- A busca de pessoas é só para aparelhos administradores. O aparelho do PC da análise (papel `pc`) não vira administrador nem ganha portaria, mesmo marcado assim ao aprovar, e só alcança os pedidos do modo PC; os pedidos sobre uma busca exigem o contrato dela, e as pessoas que ele manda são conferidas (câmera da busca, horários, tamanhos, JPEG e MP4 de verdade). As fotos enviadas passam por limite de tamanho (8 MB) e conferência do formato (JPEG ou PNG); os caminhos dos arquivos são sempre montados pelo servidor a partir de números.
- Os serviços rodam como o usuário `zoio`, com `ProtectSystem=strict`, `ProtectHome` e `NoNewPrivileges`.
- A senha do DVR fica só em `/etc/zoio/zoio.env` (root:zoio 640) e no `go2rtc.yaml` gerado em `/var/lib/zoio` (600).
- Limitação conhecida: a URL RTSP da Xiongmai leva a senha em texto puro na rede local (é o próprio formato do DVR). Evite `&` e `#` na senha do DVR.

## Uso de recursos esperado no Pi 3B

- go2rtc: repasse puro, perto de 1–3% de CPU por fluxo. Só puxa do DVR o que alguém está assistindo, e o player para quando a câmera sai da tela.
- zoio: menos de 60 MB de RAM, CPU desprezível em repouso.
- ffmpeg: só durante o remux de um clipe (segundos, sem recodificar).
- zoio-pessoas: com a análise no Pi desligada (o padrão), só acorda para ler fotos. Ligada, fica parado quando não há busca. Durante uma busca, até 3 núcleos com prioridade baixa e algumas centenas de MB de RAM (teto de 600 MB); o detector leva perto de 1 segundo por quadro analisado no Pi 3B (por isso o modo PC). Com a busca no PC, o Pi só recebe o resultado.
- Rede: 8 fluxos secundários somam cerca de 1–2 Mbit/s. Um principal fica em torno de 1–2 Mbit/s. Uma busca de pessoas baixa as gravações o mais rápido que o DVR e o Wi-Fi deixam (~1 MB/s).

## Próximos passos

1. Fase 2: validar a portaria com a placa de verdade (ligação, gravação do firmware pelo Pi e o primeiro `zoio portao testar`).
2. Miniatura nos alertas de movimento, com um quadro do go2rtc (a portaria já faz isso).
3. Linha do tempo do dia por câmera, com marcações de movimento.
