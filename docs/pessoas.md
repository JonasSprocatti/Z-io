# Pessoas nas gravações

O Zóio procura pessoas nas gravações que já estão no DVR e separa quem **parou** na frente da câmera de quem só passou. Para cada pessoa ele guarda o horário, quanto tempo ficou, a melhor foto, o rosto (quando deu para ver) e um vídeo curto da visita. Também dá para cadastrar uma pessoa com fotos e ver em que momentos ela aparece.

Foi feito para perguntas como "o carteiro veio mesmo?": em vez de assistir horas de gravação, você olha uma lista de poucas visitas, cada uma com foto e vídeo.

A análise roda no Raspberry Pi, num serviço separado (`zoio-pessoas`) com prioridade baixa, ou, bem mais rápido, [no PC de casa](#analisar-no-pc-de-casa), que manda o resultado para o Pi. Nada sai de casa: as gravações, as fotos e os rostos ficam no Pi. Só aparelhos **administradores** veem a aba Pessoas.

## Sumário

- [Como usar pelo app](#como-usar-pelo-app)
- [Procurar por foto](#procurar-por-foto)
- [Analisar no PC de casa](#analisar-no-pc-de-casa)
- [Linha de comando](#linha-de-comando)
- [Quanto tempo leva](#quanto-tempo-leva)
- [O que ele acerta e o que não acerta](#o-que-ele-acerta-e-o-que-não-acerta)
- [Como funciona por dentro](#como-funciona-por-dentro)
- [Configuração](#configuração)
- [Problemas comuns](#problemas-comuns)

## Como usar pelo app

1. Abra a aba **Pessoas**.
2. Em **Procurar pessoas nas gravações**, marque as câmeras que mostram o lugar, escolha o **começo** e o **fim** (na hora do DVR), quanto tempo alguém precisa ficar para contar como parado (padrão 15 segundos) e **onde analisar**: no PC de casa (rápido, [precisa instalar](#analisar-no-pc-de-casa)) ou no Pi (lento).
3. Toque em **Procurar**. A busca vai para a fila e começa a baixar as gravações do DVR. Pode fechar o app: o resultado vai aparecendo sozinho, e a previsão de quanto falta aparece depois de alguns minutos. Uma busca na fila ou rodando pode mudar de lugar no meio (**Passar para o PC de casa** ou **Passar para o Pi**, na tela da busca): quem estava com ela para, e o outro continua dali.

   Para saber se a busca está andando, veja o **atualizado há** embaixo das câmeras e o "vídeo das HH:MM" de cada câmera, que avança enquanto ela analisa. Depois de 3 minutos sem avançar, o app avisa **Sem avançar há...**. Se chegar a 15 minutos, quem está analisando (o Pi ou o PC) recomeça sozinho e continua de onde parou; se travar duas vezes no mesmo ponto do vídeo, pula 1 minuto dali e avisa no andamento da câmera.
4. Na tela da busca:
   - a **linha do tempo** mostra cada passagem por câmera (as mais fortes são de quem parou);
   - **Pararam** mostra só quem ficou o tempo mínimo; **Todas** mostra também quem só passou; **Com rosto**, só as passagens em que deu para ver um rosto;
   - dá para filtrar por câmera e ordenar **por horário** ou por **quem ficou mais**.
5. Toque numa passagem para ver a foto grande, o recorte da pessoa, o rosto e o vídeo da visita. Nesse painel:
   - **Parecidos** procura a mesma pessoa nas outras passagens (pelo rosto ou pela roupa);
   - **Quem é?** cadastra a pessoa (ou junta a uma já cadastrada) usando o rosto dessa passagem;
   - **Baixar vídeo** salva o MP4 da visita;
   - **Gravação inteira** abre a gravação do DVR já no momento da visita.

O formulário também pode vir preenchido pelo endereço. Por exemplo, câmeras 2 e 7, de 08/12 às 11:40 até 21:00:

```
https://<nome-do-pi>.<sua-rede>.ts.net/#pessoas?cams=2,7&inicio=2026-12-08T11:40&fim=2026-12-08T21:00
```

O DVR apaga as gravações mais antigas quando o HD enche, então vale procurar logo depois do acontecido.

## Procurar por foto

1. Em **Procurar por foto**, digite um nome (por exemplo, "Carteiro") e toque em **Adicionar**.
2. Abra a pessoa e toque em **Mandar fotos**. Mande uma ou mais fotos com o rosto bem visível, de frente e de perto. Fotos grandes são reduzidas no próprio celular antes de subir.
3. O Pi acha o rosto em cada foto e mostra quantos achou. Numa foto de corpo inteiro, ele também guarda a cor da roupa. Foto sem rosto fica marcada "sem rosto" e só vale pela roupa, se for de corpo inteiro.
4. **Momentos em que aparece** lista as passagens de todas as buscas já feitas, das mais parecidas para as menos:
   - **rosto muito parecido** ou **rosto parecido**: comparação dos rostos (SFace);
   - **talvez**: rosto com semelhança baixa, vale conferir pela foto;
   - **roupa parecida**: compara a cor da roupa (tronco e pernas) com as passagens de dia. Vem depois dos rostos e é bem menos certeira: só ajuda se a pessoa estava com a mesma roupa. Em **Parecidos**, a roupa compara dia com dia e noite com noite.

As buscas novas entram na comparação assim que terminam. Para a pessoa aparecer, a câmera precisa ter gravado o período: o Zóio compara com as passagens que as buscas já encontraram.

## Analisar no PC de casa

No Pi 3 a análise é lenta: perto de 1 segundo por quadro, o que dá horas para um dia de gravação de duas câmeras. Um PC comum faz o mesmo trabalho dezenas de vezes mais rápido. No modo PC, um programa no computador de casa:

- entra no Zóio pelo mesmo endereço do app (pelo Tailscale), como um aparelho que você aprova uma vez. Esse aparelho, o **PC da análise**, só faz a busca de pessoas: não vê as câmeras nem as gravações no app, não aprova ninguém e não abre o portão, mesmo que alguém marque "administrador" ao aprovar;
- pega as buscas marcadas para o PC, baixa as gravações direto do DVR e analisa com até 8 núcleos;
- manda para o Pi cada pessoa encontrada (fotos, rosto e vídeo curto) e o andamento. O resultado aparece no app do mesmo jeito.

O PC precisa estar na rede de casa (para alcançar o DVR) e com o Tailscale ligado na mesma conta do celular. A senha do DVR fica num arquivo no PC (`C:\zoio-pc\pc.env`), que só o seu usuário lê; ela não passa pelo Pi nem pelo app.

### Instalar no Windows

1. Instale o [Tailscale](https://tailscale.com/download/windows) no PC e entre com a mesma conta do celular. Para conferir, abra o endereço do app no navegador do PC.
2. Atualize o Zóio no Pi (`cd ~/zoio && git pull && sudo ./deploy/install.sh`), para ele aceitar o PC.
3. No PC, abra o **PowerShell** (menu Iniciar, digite "PowerShell") e cole:

   ```powershell
   irm https://raw.githubusercontent.com/JonasSprocatti/Z-io/main/deploy/windows/instalar-pc.ps1 | iex
   ```

   O [instalador](../deploy/windows/instalar-pc.ps1) usa o Python 3.12 (instala pelo winget, se precisar), cria a pasta `C:\zoio-pc`, instala o Zóio e as bibliotecas da análise, pergunta o endereço do app, o IP, o usuário e a senha do DVR e cria o atalho **Zoio no PC** na área de trabalho.
4. Abra o atalho. Na primeira vez ele baixa o modelo de rostos (37 MB), confere o DVR e mostra um código. No app, num aparelho administrador, vá em **Ajustes › Aparelhos** e aprove esse código (ele aparece como "PC da análise").
5. Deixe a janela aberta. Ela mostra o andamento a cada 30 segundos: quanto já foi, o download, o ritmo e quanto falta.

Para atualizar o programa do PC, rode o comando do passo 3 de novo: a configuração fica. Para mudar o IP ou a senha do DVR, abra `C:\zoio-pc\pc.env` no Bloco de Notas.

### Usar

- Na aba **Pessoas**, em **Onde analisar**, escolha **No PC de casa**. O app mostra se o PC está conectado; desligado, a busca espera na fila e começa quando você abrir o atalho.
- Uma busca rodando no Pi pode ir para o PC: abra a busca e toque em **Passar para o PC de casa**. O Pi termina o quadro em que está e devolve a busca; o PC continua do ponto em que o Pi parou, sem perder quem já foi achado. **Passar para o Pi** faz o contrário (por exemplo, para desligar o PC).
- Fechar a janela no meio não perde nada: a busca volta para a fila do PC e continua de onde parou quando você abrir de novo (ou passe para o Pi).
- O PC analisa uma busca por vez. Se ele sumir no meio (desligou, caiu a rede), **Parar** e **Passar para o Pi** funcionam na hora, sem esperar por ele.

### Em outro sistema

O programa é o mesmo (`zoio pessoas pc`) e roda em Linux ou Mac com Python 3.12 ou mais novo:

```bash
python3 -m venv ~/zoio-pc
~/zoio-pc/bin/pip install "zoio[pessoas] @ https://github.com/JonasSprocatti/Z-io/archive/refs/heads/main.zip#subdirectory=server"
~/zoio-pc/bin/zoio --env ~/zoio-pc/pc.env pessoas pc
```

com o `~/zoio-pc/pc.env` assim (`chmod 600`):

```
ZOIO_SERVIDOR=https://<nome-do-pi>.<sua-rede>.ts.net
DVR_HOST=192.168.1.10
DVR_USER=admin
DVR_PASS='senha do DVR'
```

Os dados do PC (a chave dele no Zóio e o modelo de rostos) ficam na pasta `dados`, ao lado do `pc.env`.

## Linha de comando

```bash
sudo zoio pessoas testar      # carrega os modelos e mede a velocidade no Pi
sudo zoio pessoas buscar --cameras 2,7 --inicio "2026-12-08 11:40" --fim "2026-12-08 21:00"
sudo zoio pessoas buscar --pc --cameras 2,7 --inicio "2026-12-08 11:40" --fim "2026-12-08 21:00"  # no PC de casa
sudo zoio pessoas estado      # andamento das últimas buscas, há quanto tempo cada uma não avança, se o PC está ligado e o espaço livre no cartão (ou: estado 3)
sudo zoio pessoas resultado 3 # quem parou na busca 3 (--todas: também quem só passou)
sudo zoio pessoas parar 3     # cancela a busca 3
```

`--minimo N` (em `buscar`) muda quantos segundos contam como "parou" (padrão 15). Uma busca pode ter até 48 horas de gravação. As buscas rodam uma de cada vez, na ordem; as outras esperam "na fila".

O serviço que faz o trabalho é o `zoio-pessoas`:

```bash
systemctl status zoio-pessoas
journalctl -u zoio-pessoas -f    # log da análise ao vivo
```

## Quanto tempo leva

No Pi 3, o que mais pesa é a análise: perto de 1 segundo por quadro analisado. Ele olha um quadro a cada ~2 segundos de vídeo (os quadros completos que o DVR grava), e só procura pessoas quando a imagem mudou, quando já tem alguém na cena ou a cada 20 segundos. Uma tarde parada passa rápido; uma rua movimentada leva perto de 1 hora de análise por hora de gravação, por câmera. Enquanto isso o download espera a análise, então um download lento no andamento não quer dizer rede ruim. `sudo zoio pessoas testar` mede o tempo por quadro no seu Pi.

No PC de casa, o mesmo quadro leva poucos centésimos de segundo, e quem passa a mandar no tempo é o download do DVR (perto de 1 MB/s pelo Wi-Fi do Pi; pelo cabo, bem mais). O app mostra o ritmo ("1 h de gravação a cada X min") e a previsão de quanto falta.

Enquanto analisa, o Pi continua mostrando o ao vivo normalmente: o serviço fica com a menor prioridade de processador e disco, e no máximo 600 MB de memória.

## O que ele acerta e o que não acerta

- **Pessoa parada na frente do portão** é o caso mais fácil: ela aparece em vários quadros seguidos, e o tempo parado sai com precisão de poucos segundos.
- **Quem passa correndo** pode aparecer em um ou dois quadros só (um a cada ~2 s). Ele entra em **Todas**, não em **Pararam**.
- **Pessoa de moto ou dentro do carro** só conta se der para ver a pessoa. Um entregador que nem desce da moto pode aparecer como passagem curta.
- **Rosto** só sai quando a pessoa chega perto da câmera e olha mais ou menos para ela. Em câmera alta ou de longe, quase nunca. Aí a comparação é pela roupa, que é bem menos certeira (duas pessoas de camiseta preta se parecem).
- **À noite**, com o infravermelho, a imagem fica em preto e branco: a cor da roupa não serve, e o rosto piora.
- **Coisas paradas que parecem gente** (um boneco, uma roupa no varal) aparecem como "imóvel o tempo todo" e ficam de fora de **Pararam**.
- **O vídeo da visita** sai da gravação principal, sem recodificar. Nos canais em H.265, ele toca no Safari e no Chrome com aceleração de vídeo; se não tocar, use **Baixar vídeo** ou **Gravação inteira**.

## Como funciona por dentro

```
DVR ──DVRIP──► zoio-pessoas ──► SQLite (/var/lib/zoio/zoio.db) ◄── zoio (app e API)
               │                 /var/lib/zoio/pessoas/  (fotos, rostos, vídeos)
               ├─ YOLO26n  (pessoas)
               ├─ YuNet    (rostos)
               └─ SFace    (rosto → 128 números)
```

1. **Lista e baixa.** Para cada câmera, lista os arquivos do período no DVR e baixa um de cada vez pelo DVRIP. A fila do download é limitada: quando a análise fica para trás, o Pi para de ler e o próprio TCP segura o DVR, em vez de encher a memória. Se o download cair, baixa aquele arquivo de novo (até 3 tentativas), e a análise continua de onde tinha parado.
2. **Horário exato.** Cada quadro completo do fluxo da Xiongmai traz a data e a hora gravadas; é por elas que o Zóio sabe a hora de cada imagem, sem depender do nome do arquivo.
3. **Rolo.** O vídeo baixado fica num "rolo" de pedaços de 30 s, sem recodificar, só pelo tempo necessário para recortar o vídeo de cada visita. Depois é apagado.
4. **Decodifica só os quadros completos** (PyAV), a 640 pixels de largura e já em 16:9.
5. **Movimento.** Compara a imagem com a anterior em blocos (160x90). Sem mudança, não roda o detector, a não ser que já tenha alguém na cena ou que tenham passado 20 s.
6. **Pessoas.** O YOLO26n (ONNX Runtime, 3 threads) acha as pessoas.
7. **Acompanhamento.** Liga cada pessoa à do quadro anterior pela sobreposição, pela distância, pelo tamanho e pela cor da roupa. Quem some por mais de 10 s encerra a passagem.
8. **Rosto.** Quando a pessoa está grande o bastante, recorta a cabeça da imagem original (mais nítida que a analisada), acha o rosto com o YuNet, alinha pelos olhos, nariz e boca e calcula o vetor com o SFace. Guarda os 3 melhores rostos de cada passagem.
9. **Roupa.** Histograma de cor do tronco e das pernas, para comparar quando não há rosto.
10. **Grava a passagem:** foto da cena com a pessoa marcada, recorte, rosto, e para quem parou o vídeo da visita (5 s antes até 4 s depois; visita longa vira começo e fim). O vídeo sai do rolo por remux do ffmpeg, com a proporção certa.

O servidor principal (`zoio`) não carrega nada disso: ele só lê e escreve as tabelas da busca no SQLite e serve as imagens. O serviço `zoio-pessoas` pega a próxima busca da fila do Pi, escreve o andamento a cada 2 s e avisa que está vivo a cada 15 s. Se o Pi reiniciar no meio, a busca interrompida volta para a fila e continua de onde parou.

**Vigia.** O andamento só é escrito quando algo anda (chegou vídeo do DVR, um quadro foi analisado, começou outra tentativa de download), e o Pi anota a hora de cada um (`moved_at`); a API devolve `idle`, os segundos desde o último. Dentro do programa, uma linha de execução à parte confere isso a cada 30 s: com 15 minutos sem nada andar, ela escreve no log onde cada parte do programa estava (no PC, em `C:\zoio-pc\dados\travou.txt`) e fecha o programa com o código 75. O systemd (no Pi) ou o atalho (no PC) abre de novo, e a busca continua de 10 s antes do último ponto analisado. Fechar o programa é o único jeito de soltar uma parte travada fora do Python, como um decodificador. O ponto em que travou fica em `travou.json`, ao lado dos dados: se travar de novo no mesmo ponto, quem retomar pula 1 minuto dali.

**Espaço livre.** Antes de baixar cada arquivo, e de 5 em 5 s durante o download, a análise confere se o disco (o cartão do Pi, ou o disco do PC) ainda tem a folga livre de `ZOIO_MIN_FREE_MB`. Se faltar, apaga as cópias de gravações abertas no app (são só cache) e, se ainda faltar, para de baixar e espera, conferindo de novo a cada 30 s; o andamento ganha `space` (`{free, reserve, where}`) e o app mostra **Esperando espaço...**. Se uma gravação falhar por disco cheio no meio do arquivo, a análise espera do mesmo jeito e baixa aquele arquivo de novo, sem contar como tentativa e sem repetir vídeo no recorte. Os vídeos das visitas não saem por falta de espaço (só pelo limite de `ZOIO_PESSOAS_MAX_MB`). Com o banco sem conseguir gravar, o serviço do Pi espera em vez de cair, e a busca volta para a fila quando der. Restos de uma busca interrompida (o rolo e os recortes pela metade) são apagados quando o serviço começa.

**No PC** (`server/zoio/pc.py`), a mesma análise roda com um "banco" de mentira que, em vez de gravar no SQLite, conversa com o Pi pelos pedidos `/api/pessoas/pc/...`:

- cada busca tem um lugar (`runner`: `pi` ou `pc`). O Pi só pega as dele; o PC pede a próxima das dele a cada 10 s e recebe com ela um **contrato** (um código aleatório) que vai em todo pedido sobre ela. Se a busca for tirada do PC (passada para o Pi ou parada com o PC desligado), o contrato muda e os pedidos atrasados do PC recebem 409;
- a cada 2 s o PC manda o andamento, e a resposta diz se é para continuar, parar ou passar a vez. Para mudar de lugar no meio, quem está com a busca para no quadro seguinte e devolve para a fila; o outro continua de 10 s antes do último ponto analisado;
- cada pessoa vai num pedido só (multipart: os dados em JSON, as fotos e o vídeo), conferido no Pi (câmera da busca, horários, tamanhos, JPEG e MP4 de verdade). Uma pessoa repetida (a resposta anterior se perdeu) não duplica;
- o andamento que o PC informa nunca passa à frente das pessoas que ainda não chegaram ao Pi: se o PC sumir, quem continuar começa antes delas;
- o vídeo curto sai pelo ffmpeg, se ele estiver instalado, ou pelo PyAV (mesmo resultado, sem precisar instalar o ffmpeg no Windows);
- com o cartão do Pi sem a folga livre, o Pi responde 507 aos pedidos de pessoa: elas esperam no PC (até 20; depois a análise espera também) e vão quando liberar espaço. A janela do PC avisa uma vez.

Os modelos, de onde vieram e as licenças estão em [server/zoio/modelos/LEIA-ME.md](../server/zoio/modelos/LEIA-ME.md).

### API (só aparelhos administradores)

| Método e caminho | Para quê |
|---|---|
| `GET /api/pessoas` | buscas, pessoas cadastradas, situação do serviço do Pi e do PC de casa |
| `POST /api/pessoas/buscas` | nova busca: `{cameras, begin, end, min_stay, runner}` (`runner`: `pi`, o padrão, ou `pc`) |
| `POST /api/pessoas/buscas/{id}/onde` | passa a busca para o PC ou para o Pi: `{runner}` |
| `GET /api/pessoas/buscas/{id}` · `/linha` · `/passagens` | andamento (com `idle`: segundos sem avançar, `worker_online` e `disk`: espaço livre no cartão do Pi), linha do tempo e lista (`filtro`, `ordem`, `camera`, `limit`, `offset`) |
| `POST /api/pessoas/buscas/{id}/parar` · `/apagar` | cancela ou apaga a busca e os arquivos dela |
| `GET /api/pessoas/passagens/{id}` · `/video.mp4` · `/{recorte,quadro,rosto}.jpg` · `/parecidos` | uma passagem, o vídeo, as imagens e as parecidas |
| `POST /api/pessoas/passagens/{id}/procurada` | "Quem é?": cria a pessoa ou junta a uma existente |
| `POST /api/pessoas/procuradas` · `GET/POST /api/pessoas/procuradas/{id}` · `/apagar` | cadastrar, ver, renomear e apagar uma pessoa |
| `POST /api/pessoas/procuradas/{id}/fotos` · `GET .../momentos` | mandar uma foto (JPEG ou PNG, até 8 MB) e ver os momentos |
| `GET /api/pessoas/fotos/{id}.jpg` · `POST .../apagar` | ver ou apagar uma foto |

### API do PC da análise (só o aparelho com o papel `pc`)

O aparelho do PC se cadastra com `"role": "pc"` em `/api/devices/register` e, aprovado, só alcança estes pedidos (e os de entrar e sair). Os pedidos sobre uma busca levam o contrato no cabeçalho `X-Zoio-Lease`.

| Método e caminho | Para quê |
|---|---|
| `POST /api/pessoas/pc/pegar` | avisa que está ligado (`{version, threads, cpus, faces, system}`) e pega a próxima busca do PC: `{scan, lease, aspect}` ou `{scan: null}` |
| `POST /api/pessoas/pc/buscas/{id}/andamento` | `{progress, detail}`; responde `{state, runner}` (parar ou passar a vez) |
| `POST /api/pessoas/pc/buscas/{id}/passagens` | uma pessoa: multipart com `dados` (JSON) e depois `recorte`, `quadro`, `rosto` (JPEG) e `video` (MP4) |
| `POST /api/pessoas/pc/buscas/{id}/fim` | `{state, error, detail}`: pronta, erro, parada ou de volta para a fila |

## Configuração

No `/etc/zoio/zoio.env` (depois de mudar: `sudo systemctl restart zoio-pessoas`):

| Variável | Para quê | Padrão |
|---|---|---|
| `ZOIO_PESSOAS_THREADS` | Núcleos do processador que a análise usa | `3` |
| `ZOIO_PESSOAS_MAX_MB` | Espaço máximo dos vídeos das visitas; os das buscas mais antigas saem primeiro (as fotos ficam) | `3000` |
| `ZOIO_MIN_FREE_MB` | Folga que fica sempre livre no cartão; abaixo dela, a busca espera (veja [Cartão do Pi cheio](../README.md#cartão-do-pi-cheio)) | `1000` |

No PC, no `pc.env` (depois de mudar: feche e abra o atalho):

| Variável | Para quê | Padrão |
|---|---|---|
| `ZOIO_SERVIDOR` | Endereço do app (`https://...ts.net`); é o que liga o modo PC | obrigatória |
| `DVR_HOST`, `DVR_USER`, `DVR_PASS` | O DVR, como no Pi | obrigatórias |
| `ZOIO_PESSOAS_THREADS` | Núcleos para a análise | todos, até 8 |
| `ZOIO_DATA_DIR` | Pasta da chave do PC no Zóio e do modelo de rostos | `dados`, ao lado do `pc.env` |
| `ZOIO_MIN_FREE_MB` | Folga que fica sempre livre no disco do PC | `1000` |

Apagar uma busca no app apaga as fotos, os rostos e os vídeos dela. Apagar uma pessoa apaga as fotos que você mandou.

## Problemas comuns

| Sintoma | O que fazer |
|---|---|
| "O serviço de análise do Pi não está rodando" | `sudo systemctl status zoio-pessoas` e `journalctl -u zoio-pessoas -n 50`. Se o serviço não existe, atualize o Zóio (`cd ~/zoio && git pull && sudo ./deploy/install.sh`). |
| "Sem o modelo de rostos no Pi" | O instalador não conseguiu baixar o SFace. Rode `sudo ./deploy/install.sh` de novo com internet. |
| Câmera com "nenhuma gravação nesse período" | O DVR não gravou ali nesse horário (gravação só por movimento, HD cheio que já apagou, câmera desligada). Confira na aba Gravações. |
| Erros de download numa câmera | O Wi-Fi do Pi caiu ou o DVR recusou. A busca tenta de novo e segue para o próximo arquivo; o erro aparece no andamento. Rode a busca de novo só naquele horário. |
| Busca muito lenta no Pi | Normal no Pi 3: a análise é o gargalo. Use o [PC de casa](#analisar-no-pc-de-casa) (dá para passar a busca que está rodando). |
| "Sem avançar há..." na busca | Nada andou nesse tempo. Com 15 minutos, a análise recomeça sozinha de onde parou. Para ver o motivo: `journalctl -u zoio-pessoas -n 80` no Pi (procure "travou"), ou o `C:\zoio-pc\dados\travou.txt` no PC. |
| "Esperando espaço no cartão do Pi" na busca | O cartão do Pi está quase cheio e o Zóio já apagou as cópias de gravações. Apague buscas antigas na aba Pessoas ou libere espaço no Pi ([Cartão do Pi cheio](../README.md#cartão-do-pi-cheio)); a busca continua sozinha. |
| A janela do PC diz "O cartão do Pi está quase cheio" | As pessoas achadas esperam no PC até liberar espaço no Pi (mesma solução da linha de cima). Se a busca esperar no **disco do PC**, libere espaço no PC. |
| Busca muito lenta no PC | Aí o gargalo é o download do DVR. Veja o "download" na janela do PC; o cabo de rede no PC e no DVR ajuda. |
| "PC de casa desligado" no app | Abra o atalho **Zoio no PC**. A busca espera na fila; ou toque em **Passar para o Pi**. |
| A janela do PC diz "Sem contato com o Zóio" | O Tailscale do PC está desligado ou em outra conta. Abra o endereço do app no navegador do PC para conferir. |
| A janela do PC diz "Não consegui entrar no DVR" | O PC não está na rede de casa, ou o IP, o usuário ou a senha no `C:\zoio-pc\pc.env` estão errados. |
| A janela do PC diz "Este PC foi revogado" | Exclua o PC em **Ajustes › Aparelhos**, apague `C:\zoio-pc\dados\aparelho.json` e abra o atalho de novo para pedir outro código. |
| Nenhum rosto encontrado | A câmera está longe ou alta demais para rostos. Use **Parecidos** (roupa) e confira as fotos. |
