# Modelos da busca de pessoas

Usados só pelo serviço `zoio-pessoas` (veja [docs/pessoas.md](../../../docs/pessoas.md)), com o ONNX Runtime na CPU do Pi.

| Arquivo | Para quê | Origem | Licença |
|---|---|---|---|
| `yolo26n.onnx` | acha pessoas na imagem (classe 0 do COCO) | [Ultralytics YOLO26n](https://docs.ultralytics.com), exportado aqui | AGPL-3.0 |
| `yunet.onnx` | acha rostos e 5 pontos (olhos, nariz, cantos da boca) | [OpenCV Zoo: YuNet 2023mar](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet), com tamanho de entrada livre | MIT |
| `sface.onnx` | transforma um rosto em 128 números para comparar | [OpenCV Zoo: SFace 2021dec](https://github.com/opencv/opencv_zoo/tree/main/models/face_recognition_sface) | Apache-2.0 |

O SFace tem cerca de 39 MB e não fica no repositório: o `deploy/install.sh` baixa para `/opt/zoio/modelos/` e confere o SHA-256. Sem ele, a busca continua achando pessoas e comparando pela roupa, só não compara rostos.

## Conferência

```
4f508a89ec425eba15c464179d8680a5436c483ab7da6ed6c276af8727a922e8  yolo26n.onnx
e87ad7e143a0699150110d6a14d6f2ea630bf1538f3b5e6b841194c75f875c2c  yunet.onnx
0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79  sface.onnx  (face_recognition_sface_2021dec.onnx, sem mudança)
```

## Como foram gerados

**YOLO26n** (Ultralytics 8.4.231), saída fim a fim `1x100x6` (x1, y1, x2, y2, confiança, classe), sem NMS à parte, entrada `1x3x384x640`:

```bash
pip install ultralytics onnx onnxslim
yolo export model=yolo26n.pt format=onnx imgsz=384,640 opset=17 simplify=True
```

**YuNet**: o original (`face_detection_yunet_2023mar.onnx`, SHA-256 `8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4`) tem a entrada fixa em 640x640. Só os tamanhos declarados mudam; pesos e operações ficam iguais:

```python
import onnx
m = onnx.load("face_detection_yunet_2023mar.onnx")
dims = m.graph.input[0].type.tensor_type.shape.dim
dims[2].dim_param, dims[3].dim_param = "H", "W"
for out in m.graph.output:
    out.type.tensor_type.shape.dim[1].dim_param = "N_" + out.name.split("_")[1]
del m.graph.value_info[:]
onnx.save(m, "yunet.onnx")
```

## Licença do YOLO26n

Os pesos do YOLO26n são da Ultralytics sob AGPL-3.0 (https://ultralytics.com/license). O caso aqui é uso pessoal, em casa. Se o Zóio for distribuído ou oferecido a outras pessoas, leia a licença antes: o AGPL pede que o código fique aberto nas mesmas condições, ou uma licença comercial da Ultralytics. Trocar por um detector de licença mais livre só mexe em `visao.PersonDetector`.
