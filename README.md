# Mídia Hub

Um lugar só pra comprimir, converter e melhorar **imagem, vídeo, áudio, PDF e arquivos**
no Windows — menu de botão direito + janela com fila, tudo sobre o mesmo motor.
Substitui os .bat espalhados (comprimir imagem, Real-ESRGAN, comprimir vídeo).

## O que faz

**97 presets em 3 modos**, aceitando **154 extensões**. Nomes de gente — o resultado
está no nome, não o parâmetro ("Comprimir muito (bem menor, perde um pouco)", não "crf30"):

### 🗜 Comprimir
| Tipo | Presets |
|---|---|
| Imagem | pouco / recomendado / muito, sem perda nenhuma, menor possível (AVIF), diminuir p/ tela 1920 ou zap 1280 |
| Vídeo | pouco / recomendado / muito, rápido pela placa de vídeo, guardar no mínimo (AV1), caber em 25 MB (Discord) / 15 MB (WhatsApp) |
| Áudio | Opus (menor) ou MP3 (compatível) |
| PDF | leitura / só tela / qualidade de impressão |
| Qualquer coisa | 7z máximo, ZIP compatível, 7z em partes de 1 GB |

### 🔄 Converter
| Tipo | Vira |
|---|---|
| Imagem | JPG, PNG, WEBP, AVIF, GIF, BMP, TIFF, **ICO**, PDF — entrando até de PSD, HEIC, RAW de câmera, SVG, JXL |
| Vídeo | MP4, MKV, WEBM, MOV, AVI, **GIF animado**, só o som (6 formatos), sem som, quadro a quadro |
| Áudio | MP3, WAV, FLAC, OGG, OPUS, M4A |
| Documento | PDF, DOCX, ODT, RTF, TXT, HTML, EPUB, Markdown |
| Planilha | XLSX, ODS, CSV, PDF, HTML |
| Apresentação | PPTX, ODP, PDF |
| E-book | EPUB, MOBI, AZW3, PDF, TXT, DOCX |
| PDF | DOCX editável, TXT, EPUB, imagem de cada página |
| Compactado | extrair aqui (zip, **rar**, 7z, tar, iso, cab…), reempacotar em 7z ou ZIP |

### ✨ Aprimorar
| Tipo | Presets |
|---|---|
| IA (GPU) | aumentar 2x / 4x / 4x anime, melhorar sem aumentar, aumentar vídeo 2x |
| Imagem | corrigir luz e contraste, mais nitidez, tirar granulado, endireitar digitalizado, girar certo |
| Áudio | nivelar volume, tirar chiado, deixar a voz clara |
| Vídeo | estabilizar tremor, corrigir luz e contraste |

Na janela, o ajuste fino é um slider único **"arquivo menor ⟵⟶ mais qualidade"**
(a direção é sempre essa, independente do formato por trás). Tudo em
[presets.json](presets.json) — editável na mão; reinstalar o menu atualiza.

## Usar

- **Botão direito** num arquivo → `Mídia ▸ Comprimir/Converter/Aprimorar ▸ preset`
  (Win11: em "Mostrar mais opções"). Vários arquivos viram uma fila numa janela só.
- **Janela** (Menu Iniciar → "Mídia Hub", ou `Mídia ▸ Abrir no Mídia Hub…`): arrastar
  arquivos, escolher preset, **slider de qualidade**, **MB alvo livre**, **modelo de IA**
  (com download de modelos extras), fila com %, comparação antes/depois, abrir pasta.
- **Linha de comando**: `python midia.py <preset> <arquivos...>` · `--listar` · `--check`

Saída sempre ao lado do original com sufixo `_<preset>`; nunca sobrescreve.

## Instalar (PC novo)

Pré-requisitos manuais: Python 3.x, 7-Zip e ffmpeg no PATH (`winget install ffmpeg`).
O resto o instalador resolve:

```bash
git clone https://github.com/RaymundoJMSN/midia-hub && cd midia-hub && pwsh -File instalar.ps1
```

O `instalar.ps1` é idempotente: instala pywebview via pip, baixa pro `X:\midia-hub\bin\`
o que faltar — **Ghostscript** (PDF), **Real-ESRGAN** (IA), **ImageMagick** (200+ formatos
de imagem), **Pandoc** (markdown/html/docx), **LibreOffice** (Word/Excel/PowerPoint) e
**Calibre** (e-books) — tudo portátil, sem instalar nada no sistema (os dois MSI entram por
`msiexec /a`, que só extrai). Registra o menu de contexto (HKCU, sem
UAC) e cria o atalho no Menu Iniciar. `-Desinstalar` remove menu e atalho.

## Atualização automática

Ao abrir a janela, o app faz `git fetch` em background; se o GitHub tiver versão mais
nova, faz `pull --ff-only`, reinstala o menu sozinho e avisa na interface ("feche e abra
pra aplicar"). Sem rede ou sem novidade, não faz nada.

## Decisões que importam

- **"Sem perda" antigo era mentira**: o .bat usava WebP `-quality 90` (lossy).
  Aqui `webp-sem-perda` usa `-lossless 1` de verdade.
- **AV1 pela GPU** (av1_amf, RX 9070 XT): `-rc qvbr` — com `hqvbr` o
  `qvbr_quality_level` é ignorado, e nível MAIOR = mais qualidade (o contrário do crf).
  Precisa de `-pix_fmt yuv420p`: sem ele vídeo de 10 bits falha.
- **Placa de vídeo quase nunca compensa** (medido em 22/12/2026 em 6 vídeos, tabelas na
  nota do projeto): em gravação de tela e em vídeo de celular o x264 `medium` dá arquivo
  menor, mais bonito e em geral mais rápido; a placa só ganhou num filme 4K de 10 bits a
  60 qps. Por isso não há escolha automática: o recomendado é x264 `medium` (mesma
  qualidade medida do `slow`, 33 a 48% mais rápido, 4% maior) e a placa é uma opção
  com a troca escrita no rótulo.
- **Imagens rodam 8 de cada vez** (`PARALELAS`, `leve()` no `midia.py`; na janela e na
  linha de comando): cada codificador de imagem usa 1 núcleo. 32 imagens: 21 s -> 3,5 s.
  Vídeo, IA e documento continuam um por vez.
- **Arquivo é reconhecido pelo conteúdo** (`identificar`/`ext_efetiva` no `midia.py`):
  extensão errada ou ausente é corrigida, e imagem animada (WebP, GIF, APNG, AVIF) entra
  como vídeo — os presets que aceitam têm `~animacao` em `exts`. A animação vira antes um
  vídeo sem perda temporário (o ffmpeg não lê WebP animado, quem lê é o Pillow; e o H.264
  recusa largura/altura ímpar). Transparência é mantida quando o destino guarda (GIF,
  WEBM, quadros em PNG) e vira preto nos outros. No botão direito, `.webp`/`.png`/`.avif`
  também têm "→ MP4" (o motor recusa se a imagem for parada).
- **Menu de contexto chama 1 processo por arquivo** (limitação de verbo estático):
  o `--spool` junta tudo numa janela worker via lock + pasta de jobs.
- **`os.kill(pid, 0)` no Windows MATA o processo** — liveness é via
  `OpenProcess`/`GetExitCodeProcess` (`_pid_vivo`).
- Upscale de vídeo usa temp no **X:** (C: sem espaço) e limpa ao final.
- Restaurar rosto (GFPGAN) ficou de fora de propósito — ver [spec.md](spec.md).

## Testes

`python midia.py --check` valida ferramentas, presets e modelos, testa o reconhecimento
de arquivo com amostras de cada tipo e converte um WebP animado em MP4 de verdade.
