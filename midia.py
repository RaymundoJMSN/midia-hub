"""Mídia Hub — comprime/converte/melhora imagem, vídeo, áudio, PDF e arquivos.

Uso:
    midia.py <preset> <arquivos...>      processa direto
    midia.py --spool <preset> <arquivo>  usado pelo menu de contexto (agrupa numa janela só)
    midia.py --listar                    lista presets
    midia.py --check                     valida ferramentas e presets

Saída sempre ao lado do original com sufixo _<preset>, nunca sobrescreve.
"""
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

AQUI = Path(__file__).resolve().parent
RAIZ_BIN = Path("X:/midia-hub/bin")
FERRAMENTAS = {
    "ffmpeg": shutil.which("ffmpeg") or "ffmpeg",
    "ffprobe": shutil.which("ffprobe") or "ffprobe",
    "7z": r"C:\Program Files\7-Zip\7z.exe",
    "gs": str(RAIZ_BIN / "gs/bin/gswin64c.exe"),
    "realesrgan": str(RAIZ_BIN / "realesrgan/realesrgan-ncnn-vulkan.exe"),
    "magick": str(RAIZ_BIN / "magick/magick.exe"),
    "pandoc": str(RAIZ_BIN / "pandoc/pandoc.exe"),
    "soffice": str(RAIZ_BIN / "libreoffice/program/soffice.exe"),
    "ebook": str(RAIZ_BIN / "calibre/PFiles64/Calibre2/ebook-convert.exe"),
    "birefnet": str(RAIZ_BIN / "birefnet/BiRefNet-general-epoch_244.onnx"),
}
NOMES_AMIGAVEIS = {"magick": "ImageMagick", "soffice": "LibreOffice",
                   "pandoc": "Pandoc", "ebook": "Calibre", "gs": "Ghostscript",
                   "birefnet": "modelo BiRefNet (remover fundo)"}
MODELOS = str(RAIZ_BIN / "realesrgan/models")
ORT_DML = RAIZ_BIN / "ort-dml"  # onnxruntime-directml isolado (pip --target), não clobra o do sistema
TMP = RAIZ_BIN.parent / "tmp"  # temporários no X: — o C: vive lotado
SPOOL_DIR = Path(tempfile.gettempdir()) / "midia-hub-jobs"
LOCK = Path(tempfile.gettempdir()) / "midia-hub.lock"

# Sem console (pythonw/GUI), cada filho de console (ffmpeg, 7z...) abriria uma
# janela de terminal própria — CREATE_NO_WINDOW corta isso. Com console (CLI),
# flag 0 pra saída continuar aparecendo nele.
FLAGS_SUB = 0x08000000 if ctypes.windll.kernel32.GetConsoleWindow() == 0 else 0


def carregar_presets():
    with open(AQUI / "presets.json", encoding="utf-8") as f:
        return json.load(f)


def fmt_tamanho(n):
    for unidade in ("B", "KB", "MB", "GB"):
        if n < 1024 or unidade == "GB":
            return f"{n} B" if unidade == "B" else f"{n:.1f} {unidade}"
        n /= 1024


def saida_para(caminho, preset_nome, preset, ext_real=None):
    """Caminho de saída único: <nome>_<preset><ext>, com (2), (3)... se existir.

    ext_real: extensão pelo conteúdo — preset sem saida_ext sai com a certa."""
    ext = "" if preset.get("saida_pasta") else (
        preset.get("saida_ext") or (ext_real if ext_real and ext_real[0] == "." else caminho.suffix))
    stem = caminho.name if caminho.is_dir() else caminho.stem
    destino = caminho.parent / f"{stem}_{preset_nome}{ext}"
    n = 2
    with _TRAVA_SAIDA:  # em paralelo, foto.jpg e foto.png disputariam o mesmo nome
        while destino.exists() or destino in _RESERVADOS:
            destino = caminho.parent / f"{stem}_{preset_nome} ({n}){ext}"
            n += 1
        _RESERVADOS.add(destino)
    return destino


_TRAVA_SAIDA = threading.Lock()
_RESERVADOS = set()
PROCS = {}  # thread -> processo em execução, p/ cancelar pela GUI
# imagem usa 1 núcleo por arquivo: várias de uma vez (medido: 8 já pega quase todo o ganho)
PARALELAS = min(8, os.cpu_count() or 2)


def leve(preset):
    """Preset que pode rodar em paralelo: imagem comum (nada de vídeo, GPU, LibreOffice)."""
    return preset["categoria"] == "imagem"


def rodar(cmd, progresso=None, dur=0, **kw):
    """subprocess.run com as chaves {ferramenta}/{in}/{out} expandidas.

    progresso: callback(0..1) — só funciona em comandos ffmpeg com dur conhecida.
    """
    eu = threading.get_ident()
    expandido = [c.format(**FERRAMENTAS, modelos=MODELOS, **kw) for c in cmd]
    if progresso and dur and expandido[0] == FERRAMENTAS["ffmpeg"]:
        expandido[1:1] = ["-progress", "pipe:1", "-nostats"]
        p = subprocess.Popen(expandido, stdout=subprocess.PIPE, creationflags=FLAGS_SUB,
                             text=True, encoding="utf-8", errors="replace")
        PROCS[eu] = p
        for linha in p.stdout:
            if linha.startswith("out_time_ms="):  # na verdade é microssegundo
                try:
                    progresso(min(0.99, int(linha.split("=")[1]) / 1e6 / dur))
                except ValueError:
                    pass
        cod = p.wait()
    else:
        p = subprocess.Popen(expandido, creationflags=FLAGS_SUB)
        PROCS[eu] = p
        cod = p.wait()
    PROCS.pop(eu, None)
    return cod


def cancelar_atual(thread=None):
    """Mata o processo da thread dada (ou todos)."""
    for p in ([PROCS.get(thread)] if thread else list(PROCS.values())):
        if p and p.poll() is None:
            p.kill()


def duracao_de(caminho):
    info = ffprobe_json(caminho, "-show_entries", "format=duration")
    return float(info.get("format", {}).get("duration", 0) or 0)


def ffprobe_json(caminho, *args):
    r = subprocess.run(
        [FERRAMENTAS["ffprobe"], "-v", "error", "-of", "json", *args, str(caminho)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=FLAGS_SUB)
    return json.loads(r.stdout) if r.returncode == 0 else {}


# ---------------------------------------------------------------- identificação

# Famílias de extensão que compartilham a mesma assinatura: dentro da família a
# extensão do arquivo vale (um .docx É um zip); fora dela vale o conteúdo.
FAMILIAS = [
    {".jpg", ".jpeg", ".jfif"}, {".png", ".apng"}, {".gif"}, {".webp"}, {".bmp"},
    {".avif"}, {".heic", ".heif"}, {".pdf"}, {".7z"}, {".rar"}, {".flac"}, {".mp3"},
    {".wav"}, {".avi", ".divx"}, {".flv"}, {".wmv", ".wma", ".asf"},
    {".ogg", ".opus", ".oga", ".ogv"}, {".mkv", ".webm", ".mka"},
    {".mp4", ".m4v", ".mov", ".m4a", ".m4b", ".3gp", ".f4v", ".alac"},
    {".zip", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub", ".cbz"},
]
ANIMACAO = "~animacao"  # pseudo-extensão nos presets que aceitam imagem animada
_EXTS_CONHECIDAS = None


def _gif_animado(f):
    """True se o GIF tem mais de uma imagem (anda pelos blocos, sem decodificar)."""
    def pular_subblocos():
        while (n := f.read(1)) and n[0]:
            f.seek(n[0], 1)
    f.seek(10)
    flags = f.read(1)[0]
    f.seek(13 + (3 * 2 ** ((flags & 7) + 1) if flags & 0x80 else 0))
    imagens = 0
    while (b := f.read(1)):
        if b == b"\x2c":
            imagens += 1
            if imagens > 1:
                return True
            flags = f.read(9)[8]
            f.seek((3 * 2 ** ((flags & 7) + 1) if flags & 0x80 else 0) + 1, 1)
            pular_subblocos()
        elif b == b"\x21":
            f.seek(1, 1)
            pular_subblocos()
        else:
            break
    return False


def _png_animado(f):
    """APNG = chunk acTL antes do primeiro IDAT."""
    f.seek(8)
    while len(cab := f.read(8)) == 8:
        if cab[4:] == b"acTL":
            return True
        if cab[4:] == b"IDAT":
            break
        f.seek(int.from_bytes(cab[:4], "big") + 4, 1)
    return False


def identificar(caminho):
    """(extensão real, animado) pelo conteúdo. Extensão "" = não reconheci."""
    try:
        with open(caminho, "rb") as f:
            c = f.read(64)
            if c[:3] == b"\xff\xd8\xff":
                return ".jpg", False
            if c[:8] == b"\x89PNG\r\n\x1a\n":
                return ".png", _png_animado(f)
            if c[:6] in (b"GIF87a", b"GIF89a"):
                return ".gif", _gif_animado(f)
            if c[:4] == b"RIFF":
                if c[8:12] == b"WEBP":  # VP8X: bit 2 das flags = animação
                    return ".webp", c[12:16] == b"VP8X" and bool(c[20] & 2)
                return {b"AVI ": ".avi", b"WAVE": ".wav"}.get(c[8:12], ""), False
            if c[4:8] == b"ftyp":
                marcas = c[8:12] + c[16:int.from_bytes(c[:4], "big")]
                if b"avis" in marcas:
                    return ".avif", True
                if c[8:12] in (b"avif", b"heic", b"heix", b"mif1"):
                    return (".avif" if b"avif" in marcas else ".heic"), False
                return {b"qt  ": ".mov", b"M4A ": ".m4a"}.get(c[8:12], ".mp4"), False
            for assinatura, ext in ((b"%PDF", ".pdf"), (b"\x1a\x45\xdf\xa3", ".mkv"),
                                    (b"PK\x03\x04", ".zip"), (b"7z\xbc\xaf\x27\x1c", ".7z"),
                                    (b"Rar!\x1a\x07", ".rar"), (b"fLaC", ".flac"),
                                    (b"OggS", ".ogg"), (b"ID3", ".mp3"), (b"FLV\x01", ".flv"),
                                    (b"\x30\x26\xb2\x75\x8e\x66\xcf\x11", ".wmv")):
                if c.startswith(assinatura):
                    return ext, False
            if c[:2] == b"BM" and c[6:10] == b"\0\0\0\0":
                return ".bmp", False
    except (OSError, IndexError):
        pass
    return "", False


def ext_efetiva(caminho, presets=None):
    """Extensão que vale para escolher preset: a do nome, salvo quando o conteúdo
    é de outra família ou o nome não diz nada. Imagem animada vira ANIMACAO."""
    global _EXTS_CONHECIDAS
    if _EXTS_CONHECIDAS is None:
        _EXTS_CONHECIDAS = {e for p in (presets or carregar_presets()).values()
                            for e in p["exts"]}
    nome = Path(caminho).suffix.lower()
    real, animado = identificar(caminho)
    if animado:
        return ANIMACAO
    if not real:
        return nome
    familia = next((f for f in FAMILIAS if real in f), {real})
    if nome in familia:
        return nome
    if nome not in _EXTS_CONHECIDAS or any(nome in f for f in FAMILIAS):
        return real
    return nome  # ex.: .cr2 tem assinatura de TIFF, .apk de zip — o nome sabe mais


def _animacao_para_video(caminho, tmp, alfa=False):
    """Imagem animada -> vídeo sem perda (ffv1) que qualquer preset de vídeo lê.

    Resolve duas coisas: o ffmpeg não decodifica WebP animado (aí os quadros vêm
    do Pillow) e largura/altura ímpar, que o H.264 recusa. Transparência vira preto,
    salvo alfa=True (destino que guarda transparência: GIF, WEBM, quadros em PNG).
    """
    par = "pad=ceil(iw/2)*2:ceil(ih/2)*2" + (":color=black@0" if alfa else "")
    saida = ["-c:v", "ffv1", "-y", str(tmp)]
    base = [FERRAMENTAS["ffmpeg"], "-hide_banner", "-loglevel", "error"]
    if identificar(caminho)[0] != ".webp":
        r = subprocess.run(base + ["-i", str(caminho), "-vf",
                                   "format=rgba," + (f"{par},format=bgra" if alfa else
                                                    f"premultiply=inplace=1,{par},format=bgr0"),
                                   "-fps_mode", "passthrough"] + saida,
                           capture_output=True, creationflags=FLAGS_SUB)
        return None if r.returncode == 0 else "não consegui ler a animação"
    try:
        from PIL import Image
    except ImportError:
        return "falta o pacote pillow — rode instalar.ps1"
    im = Image.open(caminho)
    duracoes = []
    for i in range(im.n_frames):
        im.seek(i)
        im.load()  # o Pillow só preenche a duração do quadro depois de decodificar
        d = im.info.get("duration", 0)
        duracoes.append(d if d > 10 else 100)  # 0 = "o mais rápido": navegador usa 100 ms
    # taxa fixa: cada quadro é repetido o bastante para durar o que durava
    fps = min(60, 1000 / min(duracoes))
    alfa = alfa and im.mode == "RGBA"
    p = subprocess.Popen(base + ["-f", "rawvideo", "-pix_fmt", "rgba" if alfa else "rgb24", "-s",
                                 f"{im.width}x{im.height}", "-r", f"{fps:.3f}", "-i", "-",
                                 "-vf", par] + saida,
                         stdin=subprocess.PIPE, creationflags=FLAGS_SUB)
    fundo = Image.new("RGBA", im.size, (0, 0, 0, 255))
    escritos, tempo = 0, 0
    try:
        for i, d in enumerate(duracoes):
            im.seek(i)
            quadro = (im.convert("RGBA") if alfa else Image.alpha_composite(
                fundo, im.convert("RGBA")).convert("RGB")).tobytes()
            tempo += d
            vezes = max(1, round(tempo * fps / 1000) - escritos)
            escritos += vezes
            for _ in range(vezes):
                p.stdin.write(quadro)
        p.stdin.close()
    except OSError:
        pass
    return None if p.wait() == 0 else "não consegui converter a animação"


# ---------------------------------------------------------------- handlers

def h_restaurar(caminho, destino, preset, ajustes):
    """Upscale 4x e volta ao tamanho original — limpa artefatos de compressão."""
    info = ffprobe_json(caminho, "-select_streams", "v:0", "-show_entries", "stream=width,height")
    streams = info.get("streams") or []
    if not streams:
        return "não consegui ler as dimensões"
    w, h = streams[0]["width"], streams[0]["height"]
    modelo = ajustes.get("modelo") or "realesrgan-x4plus"
    tmp = destino.with_name(destino.stem + "_tmp4x.png")
    try:
        if rodar(["{realesrgan}", "-i", "{in}", "-o", "{out}", "-n", modelo,
                  "-m", "{modelos}"], **{"in": str(caminho), "out": str(tmp)}) != 0:
            return "upscale falhou"
        if rodar(["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-i", "{in}",
                  "-vf", f"scale={w}:{h}:flags=lanczos", "-y", "{out}"],
                 **{"in": str(tmp), "out": str(destino)}) != 0:
            return "downscale falhou"
    finally:
        tmp.unlink(missing_ok=True)
    return None


_BIREFNET = None


def h_remover_fundo(caminho, destino, preset, ajustes):
    """Recorta o fundo com BiRefNet (o mesmo modelo 'birefnet-general' do rembg).

    Pré/pós-processamento copiado do rembg: 1024², normalização ImageNet, sigmoid,
    min-max, máscara redimensionada vira o alfa. Sem rembg: ele puxa pooch/pymatting/
    scipy e não roda no Python 3.14 — numpy/Pillow/onnxruntime já estão aqui.
    """
    try:
        import numpy as np
        from PIL import Image
        if ORT_DML.exists() and str(ORT_DML) not in sys.path:
            sys.path.insert(0, str(ORT_DML))
        import onnxruntime as ort
    except ImportError as e:
        return f"falta o pacote {e.name} — rode instalar.ps1"
    img = Image.open(caminho)
    img.load()
    rgb = img.convert("RGB")
    x = np.asarray(rgb.resize((1024, 1024), Image.LANCZOS), dtype=np.float32) / 255
    x = (x - (0.485, 0.456, 0.406)) / (0.229, 0.224, 0.225)
    x = x.transpose(2, 0, 1)[None].astype(np.float32)
    # sessão cacheada no processo: carga 7 s + 1ª inferência 10 s (compila shaders),
    # as seguintes ~4 s na GPU (DirectML) contra 13 s na CPU
    global _BIREFNET
    if _BIREFNET is None:
        _BIREFNET = ort.InferenceSession(FERRAMENTAS["birefnet"],
                                         providers=["DmlExecutionProvider", "CPUExecutionProvider"]
                                         if "DmlExecutionProvider" in ort.get_available_providers()
                                         else ["CPUExecutionProvider"])
    sess = _BIREFNET
    pred = sess.run(None, {sess.get_inputs()[0].name: x})[0][0, 0]
    pred = 1 / (1 + np.exp(-pred))
    pred = (pred - pred.min()) / max(pred.max() - pred.min(), 1e-6)
    mascara = Image.fromarray((pred * 255).astype("uint8"), "L").resize(rgb.size, Image.LANCZOS)
    saida = img.convert("RGBA")
    if "A" in img.getbands():  # respeita transparência que já existia
        from PIL import ImageChops
        mascara = ImageChops.multiply(mascara, saida.getchannel("A"))
    saida.putalpha(mascara)
    saida.save(destino)
    return None


def h_video_alvo(caminho, destino, preset, ajustes):
    """2-pass libx264 com tamanho alvo em MB (preset ou ajuste da GUI)."""
    alvo_mb = float(ajustes.get("alvo_mb") or preset.get("alvo_mb") or 25)
    if caminho.stat().st_size <= alvo_mb * 1024 * 1024:
        return f"já cabe em {alvo_mb:g} MB, nada a fazer"
    info = ffprobe_json(caminho, "-show_entries", "format=duration")
    dur = float(info.get("format", {}).get("duration", 0) or 0)
    if not dur:
        return "não consegui ler a duração"
    alvo_bits = alvo_mb * 1024 * 1024 * 0.97 * 8
    audio_bps = 96_000
    video_bps = int(alvo_bits / dur - audio_bps)
    if video_bps < 150_000:
        video_bps = 150_000
        print(f"  aviso: vídeo longo demais p/ {alvo_mb:g} MB, usando bitrate mínimo (vai passar do limite)")
    with tempfile.TemporaryDirectory() as td:
        plog = os.path.join(td, "2pass")
        base = ["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-stats", "-i", "{in}",
                "-c:v", "libx264", "-b:v", str(video_bps), "-preset", "medium",
                "-pix_fmt", "yuv420p", "-passlogfile", plog]
        if rodar(base + ["-pass", "1", "-an", "-f", "null", "-y", "NUL"],
                 **{"in": str(caminho)}) != 0:
            return "passada 1 falhou"
        if rodar(base + ["-pass", "2", "-c:a", "aac", "-b:a", "96k", "-y", "{out}"],
                 **{"in": str(caminho), "out": str(destino)}) != 0:
            return "passada 2 falhou"
    return None


# reencode por extensão ao normalizar (mantém a família do codec original)
CODEC_POR_EXT = {
    ".mp3": ["-c:a", "libmp3lame", "-q:a", "0"],
    ".flac": ["-c:a", "flac"],
    ".wav": ["-c:a", "pcm_s16le"],
    ".m4a": ["-c:a", "aac", "-b:a", "192k"],
    ".aac": ["-c:a", "aac", "-b:a", "192k"],
    ".ogg": ["-c:a", "libopus", "-b:a", "160k"],
    ".opus": ["-c:a", "libopus", "-b:a", "160k"],
}


def h_normalizar(caminho, destino, preset, ajustes):
    """loudnorm 2-pass (EBU R128, I=-16)."""
    alvo = "I=-16:TP=-1.5:LRA=11"
    r = subprocess.run(
        [FERRAMENTAS["ffmpeg"], "-hide_banner", "-i", str(caminho),
         "-af", f"loudnorm={alvo}:print_format=json", "-f", "null", "NUL"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=FLAGS_SUB)
    ini = r.stderr.rfind("{")
    if r.returncode != 0 or ini == -1:
        return "medição loudnorm falhou"
    m = json.loads(r.stderr[ini:r.stderr.rfind("}") + 1])
    filtro = (f"loudnorm={alvo}:measured_I={m['input_i']}:measured_TP={m['input_tp']}"
              f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
              f":offset={m['target_offset']}:linear=true")
    codec = CODEC_POR_EXT.get(caminho.suffix.lower(), ["-c:a", "aac", "-b:a", "192k"])
    if rodar(["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-i", "{in}",
              "-af", filtro, *codec, "-y", "{out}"],
             **{"in": str(caminho), "out": str(destino)}) != 0:
        return "reencode falhou"
    return None


def h_compactar(caminho, destino, preset, ajustes):
    """7z/zip de arquivo ou pasta; "partes" divide em volumes (.7z.001, .002...)."""
    formato = "-tzip" if destino.suffix == ".zip" else "-t7z"
    nivel = "-mx9" if destino.suffix == ".7z" else "-mx5"
    cmd = [FERRAMENTAS["7z"], "a", formato, nivel]
    if preset.get("partes"):
        cmd.append(f"-v{preset['partes']}")
    r = subprocess.run(cmd + [str(destino), str(caminho)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=FLAGS_SUB)
    return None if r.returncode == 0 else "7z falhou: " + (r.stderr or r.stdout).strip()[:200]


def h_video_upscale(caminho, destino, preset, ajustes):
    """Upscale 2x de vídeo: frames -> realesr-animevideov3 -> remonta com o áudio.

    Lento e usa bastante disco temporário (no X:). Pensado p/ vídeos curtos.
    """
    import shutil as _shutil
    info = ffprobe_json(caminho, "-select_streams", "v:0",
                        "-show_entries", "stream=r_frame_rate")
    streams = info.get("streams") or []
    if not streams:
        return "não consegui ler o vídeo"
    fps = streams[0]["r_frame_rate"]
    tem_audio = bool(ffprobe_json(caminho, "-select_streams", "a",
                                  "-show_entries", "stream=index").get("streams"))
    raiz_tmp = RAIZ_BIN.parent / "tmp"  # disco X: — o C: não tem espaço p/ frames
    raiz_tmp.mkdir(exist_ok=True)
    td = raiz_tmp / f"upscale-{uuid.uuid4().hex[:8]}"
    (td / "in").mkdir(parents=True)
    (td / "out").mkdir()
    try:
        if rodar(["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-stats", "-i", "{in}",
                  "-fps_mode", "passthrough", "{out}"],
                 **{"in": str(caminho), "out": str(td / "in" / "%08d.png")}) != 0:
            return "extração de frames falhou"
        n = len(list((td / "in").glob("*.png")))
        print(f"  {n} frames, subindo 2x na GPU...")
        if rodar(["{realesrgan}", "-i", str(td / "in"), "-o", str(td / "out"),
                  "-n", "realesr-animevideov3-x2", "-s", "2", "-m", "{modelos}"]) != 0:
            return "upscale dos frames falhou"
        if len(list((td / "out").glob("*.png"))) != n:
            return "upscale não gerou todos os frames"
        cmd = ["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-stats",
               "-framerate", fps, "-i", str(td / "out" / "%08d.png")]
        if tem_audio:
            cmd += ["-i", "{in}", "-map", "0:v", "-map", "1:a", "-c:a", "copy"]
        cmd += ["-c:v", "libx264", "-crf", "18", "-preset", "medium",
                "-pix_fmt", "yuv420p", "-shortest", "-y", "{out}"]
        if rodar(cmd, **{"in": str(caminho), "out": str(destino)}) != 0:
            return "remontagem falhou"
    finally:
        _shutil.rmtree(td, ignore_errors=True)
    return None


def h_filtro_audio(caminho, destino, preset, ajustes):
    """Aplica um filtro de áudio mantendo a família do codec original.

    Sem o codec explícito o ffmpeg sai em float depois do filtro e um WAV
    quadruplica de tamanho.
    """
    codec = CODEC_POR_EXT.get(caminho.suffix.lower(), ["-c:a", "aac", "-b:a", "192k"])
    # loudnorm reamostra pra 192 kHz por dentro e o arquivo quadruplica: volta à taxa
    info = ffprobe_json(caminho, "-select_streams", "a:0", "-show_entries",
                        "stream=sample_rate")
    streams = info.get("streams") or [{}]
    taxa = streams[0].get("sample_rate")
    if taxa:
        codec = codec + ["-ar", str(taxa)]
    if rodar(["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-i", "{in}",
              "-af", preset["filtro"], *codec, "-y", "{out}"],
             **{"in": str(caminho), "out": str(destino)}) != 0:
        return "não consegui aplicar o efeito"
    return None


def h_conv_imagem(caminho, destino, preset, ajustes):
    """ImageMagick (200+ formatos, inclusive psd/heic/raw); ffmpeg de reserva."""
    # animação para formato parado: só o 1º quadro (senão o magick cospe um arquivo por quadro)
    parado = identificar(caminho)[1] and destino.suffix.lower() not in (".gif", ".webp")
    cmd = ["{magick}", "{in}[0]" if parado else "{in}"]
    if destino.suffix.lower() == ".ico":  # ícone bom = vários tamanhos dentro
        cmd += ["-define", "icon:auto-resize=256,128,64,48,32,16"]
    if ajustes.get("qualidade"):
        cmd += ["-quality", str(ajustes["qualidade"])]
    alvo = {"in": str(caminho), "out": str(destino)}
    if rodar(cmd + ["{out}"], **alvo) == 0 and destino.exists():
        return None
    destino.unlink(missing_ok=True)
    if rodar(["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-i", "{in}",
              "-y", "{out}"], **alvo) == 0 and destino.exists():
        return None
    return "nenhuma das ferramentas deu conta deste formato de imagem"


# codec por recipiente: nem todo container aceita qualquer codec
CODECS_CONTAINER = {
    ".mp4": ["-c:v", "libx264", "-crf", "22", "-preset", "medium", "-pix_fmt",
             "yuv420p", "-c:a", "aac", "-b:a", "160k"],
    ".mkv": ["-c:v", "libx264", "-crf", "22", "-preset", "medium", "-pix_fmt",
             "yuv420p", "-c:a", "aac", "-b:a", "160k"],
    ".mov": ["-c:v", "libx264", "-crf", "22", "-preset", "medium", "-pix_fmt",
             "yuv420p", "-c:a", "aac", "-b:a", "160k"],
    ".webm": ["-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0", "-row-mt", "1",
              "-c:a", "libopus", "-b:a", "128k"],
    ".avi": ["-c:v", "mpeg4", "-vtag", "xvid", "-qscale:v", "4",
             "-c:a", "libmp3lame", "-q:a", "3"],
}


def h_conv_video(caminho, destino, preset, ajustes):
    """Troca o recipiente sem reencodar quando dá; senão converte de verdade."""
    alvo = {"in": str(caminho), "out": str(destino)}
    ext = destino.suffix.lower()
    if (ext in (".mp4", ".mkv", ".mov") and not ajustes.get("qualidade")
            and not ajustes.get("reencodar")):
        if (rodar(["{ffmpeg}", "-hide_banner", "-loglevel", "error", "-i", "{in}",
                   "-c", "copy", "-y", "{out}"], **alvo) == 0
                and destino.exists() and destino.stat().st_size > 1024):
            return None
        destino.unlink(missing_ok=True)
    cod = list(CODECS_CONTAINER.get(ext, CODECS_CONTAINER[".mp4"]))
    if ajustes.get("qualidade") and "-crf" in cod:
        cod[cod.index("-crf") + 1] = str(ajustes["qualidade"])
    if ajustes.get("alfa") and ext == ".webm":  # animação transparente continua transparente
        cod += ["-pix_fmt", "yuva420p", "-auto-alt-ref", "0"]
    if rodar(["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-stats", "-i", "{in}"]
             + cod + ["-y", "{out}"], **alvo) != 0:
        return "conversão de vídeo falhou"
    return None


def h_libreoffice(caminho, destino, preset, ajustes):
    """LibreOffice só escreve na pasta que mandamos — convertemos e movemos."""
    # perfil fixo: com perfil novo a cada arquivo o LibreOffice refaz o setup
    # inicial e cada conversão custa ~16s em vez de ~4s. A fila é sequencial.
    TMP.mkdir(parents=True, exist_ok=True)
    perfil = (TMP / "lo-perfil").as_uri()
    with tempfile.TemporaryDirectory(dir=str(TMP)) as td:
        cmd = ["{soffice}", "--headless", "--norestore", "--nolockcheck", "--nodefault",
               f"-env:UserInstallation={perfil}"]
        if preset.get("infiltro"):  # PDF só entra no Writer com filtro explícito
            cmd.append("--infilter=" + preset["infiltro"])
        cod = rodar(cmd + ["--convert-to", destino.suffix[1:], "--outdir", td, "{in}"],
                    **{"in": str(caminho)})
        gerados = [p for p in Path(td).iterdir() if p.is_file()] if cod == 0 else []
        if not gerados:
            return "LibreOffice não converteu este arquivo"
        shutil.move(str(gerados[0]), str(destino))
    return None


def h_pdf_imagens(caminho, destino, preset, ajustes):
    """Uma imagem por página, numa pasta."""
    destino.mkdir(parents=True, exist_ok=True)
    cod = rodar(["{gs}", "-sDEVICE=jpeg", "-r150", "-dJPEGQ=92", "-dNOPAUSE", "-dBATCH",
                 "-dQUIET", "-sOutputFile=" + str(destino / "pagina-%03d.jpg"), "{in}"],
                **{"in": str(caminho)})
    if cod != 0 or not any(destino.iterdir()):
        shutil.rmtree(destino, ignore_errors=True)
        return "não consegui gerar as páginas"
    return None


def h_video_frames(caminho, destino, preset, ajustes):
    """Um PNG por quadro — só para trechos curtos, senão enche o disco."""
    dur = duracao_de(caminho)
    if dur > 120:
        return f"vídeo de {dur / 60:.0f} min geraria milhares de imagens — corte um trecho antes"
    destino.mkdir(parents=True, exist_ok=True)
    if rodar(["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-stats", "-i", "{in}",
              "-y", "{out}"],
             **{"in": str(caminho), "out": str(destino / "quadro-%06d.png")}) != 0:
        shutil.rmtree(destino, ignore_errors=True)
        return "não consegui extrair os quadros"
    return None


def _sete_zip(*args):
    return subprocess.run([FERRAMENTAS["7z"], *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", creationflags=FLAGS_SUB)


def h_extrair(caminho, destino, preset, ajustes):
    """zip/rar/7z/tar/iso/cab... → pasta."""
    destino.mkdir(parents=True, exist_ok=True)
    r = _sete_zip("x", str(caminho), "-o" + str(destino), "-y")
    if r.returncode != 0:
        shutil.rmtree(destino, ignore_errors=True)
        return "não consegui extrair: " + (r.stdout or r.stderr).strip()[-160:]
    return None


def h_reempacotar(caminho, destino, preset, ajustes):
    """Troca o formato do arquivo compactado (rar→7z, zip→7z...)."""
    TMP.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(TMP)) as td:
        r = _sete_zip("x", str(caminho), "-o" + td, "-y")
        if r.returncode != 0:
            return "não consegui abrir: " + (r.stdout or r.stderr).strip()[-160:]
        formato = "-tzip" if destino.suffix == ".zip" else "-t7z"
        nivel = "-mx9" if destino.suffix == ".7z" else "-mx5"
        r = _sete_zip("a", formato, nivel, str(destino), os.path.join(td, "*"))
        if r.returncode != 0:
            return "não consegui recompactar: " + (r.stdout or r.stderr).strip()[-160:]
    return None


def h_estabilizar(caminho, destino, preset, ajustes):
    """vidstab 2 passos: analisa o tremor, depois corrige."""
    TMP.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(TMP)) as td:
        trf = os.path.join(td, "tremor.trf")
        # dentro de filtro do ffmpeg o ":" do drive precisa de escape
        trf_ff = trf.replace("\\", "/").replace(":", "\\:")
        base = ["{ffmpeg}", "-hide_banner", "-loglevel", "warning", "-stats", "-i", "{in}"]
        if rodar(base + ["-vf", f"vidstabdetect=shakiness=8:accuracy=15:result={trf_ff}",
                         "-f", "null", "-y", "NUL"], **{"in": str(caminho)}) != 0:
            return "análise do tremor falhou"
        if rodar(base + ["-vf", f"vidstabtransform=input={trf_ff}:smoothing=30,"
                                "unsharp=5:5:0.8:3:3:0.4",
                         "-c:v", "libx264", "-crf", "20", "-preset", "medium",
                         "-pix_fmt", "yuv420p", "-c:a", "copy", "-y", "{out}"],
                 **{"in": str(caminho), "out": str(destino)}) != 0:
            return "estabilização falhou"
    return None


HANDLERS = {
    "restaurar": h_restaurar,
    "video_alvo": h_video_alvo,
    "video_upscale": h_video_upscale,
    "normalizar": h_normalizar,
    "compactar": h_compactar,
    "filtro_audio": h_filtro_audio,
    "conv_imagem": h_conv_imagem,
    "conv_video": h_conv_video,
    "libreoffice": h_libreoffice,
    "pdf_imagens": h_pdf_imagens,
    "video_frames": h_video_frames,
    "extrair": h_extrair,
    "reempacotar": h_reempacotar,
    "estabilizar": h_estabilizar,
    "remover_fundo": h_remover_fundo,
}

# ferramenta que cada handler exige (o cmd declara sozinho pelos {placeholders})
FERRAMENTA_DO_HANDLER = {
    "conv_imagem": "magick", "libreoffice": "soffice", "pdf_imagens": "gs",
    "extrair": "7z", "reempacotar": "7z", "compactar": "7z",
    "restaurar": "realesrgan", "video_upscale": "realesrgan",
    "remover_fundo": "birefnet",
}


def ferramenta_faltando(preset):
    """Nome amigável da ferramenta ausente, ou None — erro claro antes de rodar."""
    alvos = [c[1:-1] for c in preset.get("cmd", [])
             if c.startswith("{") and c.endswith("}") and c[1:-1] in FERRAMENTAS]
    if preset.get("handler") in FERRAMENTA_DO_HANDLER:
        alvos.append(FERRAMENTA_DO_HANDLER[preset["handler"]])
    for a in alvos:
        caminho = FERRAMENTAS.get(a, "")
        if caminho and not (Path(caminho).exists() or shutil.which(caminho)):
            return NOMES_AMIGAVEIS.get(a, a)
    return None


# ---------------------------------------------------------------- núcleo

def tamanho_de(caminho):
    if caminho.is_dir():
        return sum(f.stat().st_size for f in caminho.rglob("*") if f.is_file())
    return caminho.stat().st_size


def processar(preset_nome, preset, caminho, ajustes=None, progresso=None):
    """Devolve (destino|None, erro|None, antes, depois).

    ajustes: {"qualidade": int, "modelo": str} — sobrescreve o valor do preset (GUI).
    progresso: callback(0..1) p/ vídeo (GUI).
    """
    caminho = Path(caminho)
    if not caminho.exists():
        return None, "não existe", 0, 0
    exts = preset["exts"]
    ext = caminho.suffix.lower()
    if caminho.is_dir():
        if preset.get("handler") != "compactar":
            return None, "preset não aceita pasta", 0, 0
    elif "*" not in exts:
        ext = ext_efetiva(caminho)
        if ext == ANIMACAO and ANIMACAO not in exts:
            if preset.get("cmd", [""])[0] == "{ffmpeg}":
                return None, "este arquivo é uma animação: escolha uma opção de vídeo", 0, 0
            ext = identificar(caminho)[0]  # conversão de imagem: sai o 1º quadro
        if ext not in exts:
            if ANIMACAO in exts and ext in (".webp", ".png", ".avif", ".gif"):
                return None, "esta imagem não é animada, não dá para tratar como vídeo", 0, 0
            return None, f"este arquivo é {ext or 'de um tipo desconhecido'} e este preset não aceita", 0, 0

    antes = tamanho_de(caminho)
    falta = ferramenta_faltando(preset)
    if falta:
        return None, f"{falta} não está instalado — rode instalar.ps1", antes, 0
    destino = saida_para(caminho, preset_nome, preset, ext)
    temporario = None
    if ext == ANIMACAO or (caminho.is_file() and ext != caminho.suffix.lower()):
        # entrada de trabalho: a animação vira vídeo; extensão errada ganha a certa
        # (ImageMagick, LibreOffice e 7-Zip decidem o formato pelo nome)
        TMP.mkdir(parents=True, exist_ok=True)
        temporario = TMP / f"entrada-{uuid.uuid4().hex[:8]}{'.mkv' if ext == ANIMACAO else ext}"
        if ext == ANIMACAO:
            ajustes = {**(ajustes or {}), "reencodar": True}  # ffv1 não pode ir de cópia
            alfa = (destino.suffix.lower() in (".gif", ".webm")
                    or preset.get("handler") == "video_frames")
            ajustes["alfa"] = alfa
            erro = _animacao_para_video(caminho, temporario, alfa)
            if erro:
                temporario.unlink(missing_ok=True)
                return None, erro, antes, 0
        else:
            try:
                os.link(caminho, temporario)  # mesmo disco: instantâneo
            except OSError:
                shutil.copy2(caminho, temporario)
        caminho = temporario
    try:
        return _processar(preset_nome, preset, caminho, destino, antes, ajustes, progresso)
    finally:
        if temporario:
            temporario.unlink(missing_ok=True)


def _processar(preset_nome, preset, caminho, destino, antes, ajustes, progresso):
    if "handler" in preset:
        erro = HANDLERS[preset["handler"]](caminho, destino, preset, ajustes or {})
    else:
        cmd = list(preset["cmd"])
        if ajustes:
            if ajustes.get("modelo") and "-n" in cmd:
                cmd[cmd.index("-n") + 1] = ajustes["modelo"]
            q = ajustes.get("qualidade")
            if q is not None:
                for flag in ("-quality", "-crf", "-qvbr_quality_level"):
                    if flag in cmd:
                        cmd[cmd.index(flag) + 1] = str(q)
                        break
        dur = duracao_de(caminho) if progresso and preset["categoria"] == "video" else 0
        cod = rodar(cmd, progresso=progresso, dur=dur,
                    **{"in": str(caminho), "out": str(destino)})
        erro = None if cod == 0 else f"ferramenta saiu com código {cod}"
    if erro is None and not destino.exists():
        # 7z com volumes gera destino.001, .002...
        volumes = sorted(destino.parent.glob(destino.name + ".0*"))
        if volumes:
            return volumes[0], None, antes, sum(v.stat().st_size for v in volumes)
        erro = "ferramenta não gerou a saída"
    if erro:
        destino.unlink(missing_ok=True)
        return None, erro, antes, 0
    return destino, None, antes, tamanho_de(destino)  # pasta soma o conteúdo


def executar_fila(fila):
    """fila = [(preset_nome, caminho)]; devolve lista de (caminho, erro|None, antes, depois)."""
    presets = carregar_presets()

    def um(i, pnome, caminho):
        cab = f"\n[{i}/{len(fila)}] {pnome}: {Path(caminho).name}\n"  # sai junto do resultado
        if pnome not in presets:
            print(f"{cab}  ERRO: preset '{pnome}' não existe")
            return caminho, f"preset '{pnome}' não existe", 0, 0
        t0 = time.time()
        destino, erro, antes, depois = processar(pnome, presets[pnome], caminho)
        if erro:
            print(f"{cab}  ERRO: {erro}")
            return caminho, erro, antes, 0
        econ = (1 - depois / antes) * 100 if antes else 0
        rumo = "menor" if econ >= 0 else "maior"
        print(f"{cab}  ok em {time.time() - t0:.0f}s: {fmt_tamanho(antes)} -> "
              f"{fmt_tamanho(depois)} ({abs(econ):.0f}% {rumo}) -> {destino.name}")
        return caminho, None, antes, depois

    resultados = [None] * len(fila)
    leves = [i for i, (pnome, _) in enumerate(fila) if pnome in presets and leve(presets[pnome])]
    with ThreadPoolExecutor(PARALELAS) as pool:
        for i, r in zip(leves, pool.map(lambda i: um(i + 1, *fila[i]), leves)):
            resultados[i] = r
    for i, (pnome, caminho) in enumerate(fila):
        if resultados[i] is None:
            resultados[i] = um(i + 1, pnome, caminho)
    return resultados


def resumir(resultados, pausa):
    falhas = [r for r in resultados if r[1]]
    print(f"\n{'-' * 50}\n{len(resultados) - len(falhas)} ok, {len(falhas)} falha(s)")
    for caminho, erro, *_ in falhas:
        print(f"  FALHOU {Path(caminho).name}: {erro}")
    if pausa:
        if falhas:
            input("\nEnter para fechar...")
        else:
            print("fechando em 3s...")
            time.sleep(3)
    return 1 if falhas else 0


# ---------------------------------------------------------------- spool (menu de contexto)

def _pid_vivo(pid):
    """os.kill(pid, 0) no Windows MATA o processo — checar via OpenProcess."""
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        codigo = ctypes.c_ulong()
        k32.GetExitCodeProcess(h, ctypes.byref(codigo))
        return codigo.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def pegar_lock(lock=LOCK):
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if _pid_vivo(int(lock.read_text() or 0)):
                    return False
                lock.unlink(missing_ok=True)  # lock órfão de processo morto
            except (OSError, ValueError):
                return False
    return False


def spool(preset_nome, caminho):
    SPOOL_DIR.mkdir(exist_ok=True)
    (SPOOL_DIR / f"{uuid.uuid4().hex}.job").write_text(
        f"{preset_nome}\n{caminho}", encoding="utf-8")
    if not pegar_lock():
        return 0  # outra janela já é o worker e vai pegar este job
    try:
        print("Mídia Hub — juntando arquivos selecionados...")
        resultados = []
        while True:
            time.sleep(1.2)  # espera os irmãos da mesma seleção depositarem
            jobs = sorted(SPOOL_DIR.glob("*.job"))
            if not jobs:
                break
            fila = []
            for j in jobs:
                linhas = j.read_text(encoding="utf-8").splitlines()
                j.unlink()
                if len(linhas) == 2:
                    fila.append((linhas[0], linhas[1]))
            resultados += executar_fila(fila)
        return resumir(resultados, pausa=True)
    finally:
        LOCK.unlink(missing_ok=True)


# ---------------------------------------------------------------- check / listar

def check():
    ok = True
    for nome, caminho in FERRAMENTAS.items():
        existe = bool(caminho and (Path(caminho).exists() or shutil.which(caminho)))
        print(f"  {'ok   ' if existe else 'FALTA'} {nome}: {caminho}")
        ok = ok and existe
    presets = carregar_presets()
    modelos = {p.stem for p in Path(MODELOS).glob("*.param")}
    for nome, p in presets.items():
        problemas = []
        if "handler" in p and p["handler"] not in HANDLERS:
            problemas.append(f"handler '{p['handler']}' não existe")
        if "handler" not in p and "cmd" not in p:
            problemas.append("sem cmd nem handler")
        cmd = p.get("cmd", [])
        if "-n" in cmd and cmd[cmd.index("-n") + 1] not in modelos:
            problemas.append(f"modelo {cmd[cmd.index('-n') + 1]} não está em {MODELOS}")
        if problemas:
            ok = False
            print(f"  PRESET {nome}: {'; '.join(problemas)}")
    try:
        autoteste_identificar()
        print("  ok    reconhecimento de arquivo pelo conteúdo")
    except AssertionError as e:
        ok = False
        print(f"  FALHA reconhecimento de arquivo: {e}")
    print(f"\n{len(presets)} presets. " + ("Tudo certo." if ok else "Tem problema acima."))
    return 0 if ok else 1


def autoteste_identificar():
    """Amostras mínimas de cada assinatura + WebP animado virando MP4 de verdade."""
    gif = (b"GIF89a\x01\0\x01\0\x80\0\0\0\0\0\xff\xff\xff"
           + b"\x21\xf9\x04\0\x05\0\0\0" + b"\x2c\0\0\0\0\x01\0\x01\0\0\x02\x02D\x01\0")
    png = b"\x89PNG\r\n\x1a\n" + b"\0\0\0\x0dIHDR" + bytes(17)
    amostras = {
        "foto.jpg": (b"\xff\xd8\xff\xe0" + bytes(60), ".jpg"),
        "foto.jpeg": (b"\xff\xd8\xff\xe0" + bytes(60), ".jpeg"),      # mesma família: o nome fica
        "print.jpg": (png + b"\0\0\0\0IDAT", ".png"),                 # extensão errada
        "apng.png": (png + b"\0\0\0\x08acTL" + bytes(12) + b"\0\0\0\0IDAT", ANIMACAO),
        "parado.gif": (gif + b";", ".gif"),
        "animado.gif": (gif + gif[19:] + b";", ANIMACAO),
        "parada.webp": (b"RIFF\x20\0\0\0WEBPVP8X\x0a\0\0\0\x10" + bytes(40), ".webp"),
        "figurinha.webp": (b"RIFF\x20\0\0\0WEBPVP8X\x0a\0\0\0\x12" + bytes(40), ANIMACAO),
        "seq.avif": (b"\0\0\0\x1cftypavis\0\0\0\0avifavismsf1" + bytes(36), ANIMACAO),
        "foto.avif": (b"\0\0\0\x18ftypavif\0\0\0\0avifmif1" + bytes(40), ".avif"),
        "sem_extensao": (b"%PDF-1.7" + bytes(56), ".pdf"),
        "video.dat": (b"\0\0\0\x18ftypisom\0\0\0\0isommp41" + bytes(40), ".mp4"),
        "trabalho.docx": (b"PK\x03\x04" + bytes(60), ".docx"),          # docx É um zip
        "camera.cr2": (b"II*\0" + bytes(60), ".cr2"),                    # assinatura que não conheço
        "musica.wav": (b"ID3\x04" + bytes(60), ".mp3"),
        "notas.txt": (b"oi", ".txt"),
    }
    TMP.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(TMP)) as td:
        for nome, (conteudo, esperado) in amostras.items():
            arq = Path(td) / nome
            arq.write_bytes(conteudo)
            achado = ext_efetiva(arq)
            assert achado == esperado, f"{nome}: esperava {esperado}, veio {achado}"
        try:
            from PIL import Image
        except ImportError:
            return  # sem Pillow não há como gerar (nem converter) WebP animado
        # dimensões ímpares e tempos diferentes por quadro, de propósito
        quadros = [Image.new("RGBA", (65, 49), (i * 40, 0, 0, 255)) for i in range(6)]
        webp = Path(td) / "animado.webp"
        quadros[0].save(webp, save_all=True, append_images=quadros[1:],
                        duration=[50, 50, 50, 150, 150, 150], lossless=True)
        assert ext_efetiva(webp) == ANIMACAO, "WebP animado não foi reconhecido"
        destino, erro, *_ = processar("video-para-mp4", carregar_presets()["video-para-mp4"], webp)
        assert not erro, f"WebP animado -> MP4: {erro}"
        s = ffprobe_json(destino, "-select_streams", "v:0", "-show_entries",
                         "stream=codec_name,width,height:format=duration")
        v, dur = s["streams"][0], float(s["format"]["duration"])
        assert (v["codec_name"], v["width"], v["height"]) == ("h264", 66, 50), f"saída estranha: {v}"
        assert abs(dur - 0.6) < 0.06, f"duração {dur} s, esperava 0,6 s"


def listar():
    presets = carregar_presets()
    for modo in ("comprimir", "converter", "aprimorar"):
        doModo = [(n, p) for n, p in presets.items() if p.get("modo", "comprimir") == modo]
        print(f"\n=== {modo.upper()} ({len(doModo)}) ===")
        cat_atual = None
        for nome, p in doModo:
            if p["categoria"] != cat_atual:
                cat_atual = p["categoria"]
                print(f"  [{cat_atual}]")
            print(f"    {nome:<22} {p['rotulo']}")
    return 0


# ---------------------------------------------------------------- main

def main(argv):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if argv[0] == "--check":
        return check()
    if argv[0] == "--listar":
        return listar()
    if argv[0] == "--spool":
        if len(argv) != 3:
            print("uso: midia.py --spool <preset> <arquivo>")
            return 2
        return spool(argv[1], argv[2])
    pausa = False
    if argv[0] == "--pausa":
        pausa = True
        argv = argv[1:]
    if len(argv) < 2:
        print("uso: midia.py [--pausa] <preset> <arquivos...>   (--listar para ver presets)")
        return 2
    return resumir(executar_fila([(argv[0], c) for c in argv[1:]]), pausa)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
