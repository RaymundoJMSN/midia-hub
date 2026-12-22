"""Mídia Hub — janela (pywebview sobre o mesmo motor do midia.py).

pythonw app.py [arquivos...]   — abre com arquivos já na lista.
Instância única: se já houver janela aberta, a nova invocação só deposita o
arquivo em GUI_JOBS e sai; a janela aberta pega sozinha.
"""
import base64
import ctypes
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import webview
from webview.dom import DOMEventHandler

import midia

GUI_JOBS = Path(tempfile.gettempdir()) / "midia-hub-gui-jobs"
GUI_LOCK = Path(tempfile.gettempdir()) / "midia-hub-gui.lock"

BASE_MODELOS = "https://raw.githubusercontent.com/upscayl/custom-models/main/models/"
MODELOS_CURADOS = {
    "RealESRGAN_General_x4_v3": "Geral v3 — fotos e prints, equilibrado",
    "RealESRGAN_General_WDN_x4_v3": "Geral v3 WDN — remove mais ruído",
    "4x_NMKD-Superscale-SP_178000_G": "NMKD Superscale — fotos nítidas",
    "4x_NMKD-Siax_200k": "NMKD Siax — detalhe forte",
    "4xHFA2k": "HFA2k — anime moderno",
    "4xLSDIR": "LSDIR — foto realista",
    "uniscale_restore": "Uniscale Restore — restauração de imagem ruim",
}


class Api:
    def __init__(self, iniciais, preset=None):
        self._pendentes = []          # vindos do menu de contexto com a janela aberta
        self.fila = []                # jobs: dict simples, serializável
        self.downloads = {}           # nome -> pct | "ok" | "erro: ..."
        self.atualizado = False       # git pull aplicado nesta sessão
        self._trava = threading.Lock()
        self._leves = 0               # imagens rodando em paralelo agora
        if preset:                    # menu de contexto: já entra processando
            self._iniciais = []
            self.adicionar(list(iniciais), preset)
        else:
            self._iniciais = list(iniciais)
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._vigiar_gui_jobs, daemon=True).start()
        threading.Thread(target=self._atualizar, daemon=True).start()

    def _atualizar(self):
        """Auto-update: git pull no repo; se veio coisa nova, reinstala o menu."""
        aqui = str(Path(__file__).resolve().parent)

        def git(*args):
            return subprocess.run(["git", "-C", aqui, *args], capture_output=True,
                                  text=True, timeout=60, creationflags=midia.FLAGS_SUB)
        try:
            if git("fetch", "--quiet").returncode != 0:
                return  # sem rede/sem git — segue a vida
            local = git("rev-parse", "HEAD").stdout.strip()
            remoto = git("rev-parse", "origin/main").stdout.strip()
            if local == remoto or not remoto:
                return
            if git("pull", "--ff-only", "--quiet").returncode == 0:
                subprocess.run(["pwsh", "-NoProfile", "-File",
                                str(Path(aqui) / "instalar.ps1")],
                               capture_output=True, timeout=120, creationflags=0x08000000)
                self.atualizado = True
        except Exception:
            pass  # atualização nunca pode derrubar o app

    # ------------------------------------------------ dados p/ a interface

    def dados_iniciais(self):
        presets = midia.carregar_presets()
        ini, self._iniciais = self._iniciais, []
        return {"presets": presets, "iniciais": ini,
                "modelos": self.modelos()}

    def modelos(self):
        instalados = sorted(p.stem for p in Path(midia.MODELOS).glob("*.param"))
        return {"instalados": instalados, "curados": MODELOS_CURADOS,
            "downloads": self.downloads}

    def pendentes_menu(self):
        with self._trava:
            p, self._pendentes = self._pendentes, []
        return p

    def identificar(self, caminhos):
        """Extensão pelo conteúdo de cada arquivo (a janela agrupa e filtra por ela)."""
        return [midia.ext_efetiva(c) for c in caminhos]

    def escolher_arquivos(self):
        r = webview.windows[0].create_file_dialog(webview.OPEN_DIALOG, allow_multiple=True)
        return list(r or [])

    # ------------------------------------------------ fila

    def adicionar(self, caminhos, preset, ajustes=None):
        """Enfileira; devolve os ids."""
        ids = []
        with self._trava:
            for c in caminhos:
                j = {"id": uuid.uuid4().hex[:8], "caminho": c, "nome": Path(c).name,
                     "preset": preset, "ajustes": ajustes or {}, "status": "fila",
                     "pct": 0, "antes": 0, "depois": 0, "saida": None, "erro": None}
                self.fila.append(j)
                ids.append(j["id"])
        return ids

    def estado(self):
        return {"fila": self.fila, "downloads": self.downloads,
                "atualizado": self.atualizado}

    def cancelar_job(self, id):
        with self._trava:
            for j in self.fila:
                if j["id"] == id and j["status"] == "fila":
                    j["status"] = "cancelado"
                elif j["id"] == id and j["status"] == "rodando":
                    j["cancelar"] = True
                    midia.cancelar_atual(j.get("thread"))

    def limpar_prontos(self):
        with self._trava:
            self.fila = [j for j in self.fila if j["status"] in ("fila", "rodando")]

    def _worker(self):
        """Um job pesado por vez; imagens vão várias juntas (cada uma usa 1 núcleo)."""
        pool = ThreadPoolExecutor(midia.PARALELAS)
        presets_cache = None
        while True:
            job = leve = None
            with self._trava:
                for j in self.fila:
                    if j["status"] == "fila":
                        presets_cache = presets_cache or midia.carregar_presets()
                        p = presets_cache.get(j["preset"])
                        leve = bool(p) and midia.leve(p)
                        # pesado espera as imagens acabarem; imagem espera vaga
                        if self._leves < (midia.PARALELAS if leve else 1):
                            j["status"] = "rodando"
                            job = j
                            self._leves += leve
                        break
                else:
                    if not self._leves:
                        presets_cache = None  # fila vazia: relê o presets.json na próxima
            if not job:
                time.sleep(0.2)
            elif leve:
                pool.submit(self._rodar, job, p, True)
            else:
                self._rodar(job, p, False)

    def _rodar(self, job, p, leve):
        try:
            if not p:
                job.update(status="erro", erro=f"preset {job['preset']} não existe")
                return
            job["thread"] = threading.get_ident()

            def pct(x):
                job["pct"] = round(x * 100)

            t0 = time.time()
            destino, erro, antes, depois = midia.processar(
                job["preset"], p, job["caminho"], ajustes=job["ajustes"], progresso=pct)
            job["antes"] = antes
            job["t"] = round(time.time() - t0)
            if job.get("cancelar"):
                job.update(status="cancelado", erro=None)
            elif erro:
                job.update(status="erro", erro=erro)
            else:
                job.update(status="ok", depois=depois, saida=str(destino), pct=100)
        except Exception as e:  # uma falha não pode travar a fila nem a contagem
            job.update(status="erro", erro=str(e))
        finally:
            if leve:
                with self._trava:
                    self._leves -= 1

    # ------------------------------------------------ menu de contexto -> janela aberta

    def _vigiar_gui_jobs(self):
        GUI_JOBS.mkdir(exist_ok=True)
        while True:
            achou = False
            for f in GUI_JOBS.glob("*.job"):
                try:
                    linhas = f.read_text(encoding="utf-8").strip().splitlines()
                    f.unlink()
                except OSError:
                    continue
                achou = True
                if len(linhas) == 2:      # "preset\ncaminho": processa direto
                    self.adicionar([linhas[1]], linhas[0])
                elif linhas:              # só caminho: vai pra lista de escolha
                    with self._trava:
                        self._pendentes.append(linhas[0])
            if achou:
                _trazer_pra_frente()
            time.sleep(1)

    # ------------------------------------------------ utilidades

    @staticmethod
    def _preview_imagem(caminho):
        """Imagem pelo Pillow (mais rápido que subir o ffmpeg); transparência vira xadrez.

        Devolve None se o Pillow não abrir (vídeo, formato exótico) — aí vai pro ffmpeg.
        """
        try:
            from PIL import Image
            im = Image.open(caminho)
            im.thumbnail((1000, 1000))
        except Exception:
            return None
        if "A" in im.getbands() or im.mode == "P" and "transparency" in im.info:
            im = im.convert("RGBA")
            w, h = im.size
            xadrez = Image.new("RGB", (w, h), (170, 170, 170))
            claro = Image.new("RGB", (16, 16), (220, 220, 220))
            for y in range(0, h, 16):
                for x in range(0, w, 16):
                    if (x // 16 + y // 16) % 2 == 0:
                        xadrez.paste(claro, (x, y))
            xadrez.paste(im, mask=im.getchannel("A"))
            im = xadrez
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=85)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

    def preview(self, caminho):
        """Miniatura base64 (máx 1000px) de imagem ou 1º frame de vídeo."""
        tmp = Path(tempfile.gettempdir()) / f"midia-hub-prev-{uuid.uuid4().hex[:8]}.jpg"
        try:
            prev = self._preview_imagem(caminho)
            if prev:
                return prev
            r = subprocess.run(
                [midia.FERRAMENTAS["ffmpeg"], "-hide_banner", "-loglevel", "error",
                 "-i", str(caminho), "-vf", "scale='min(1000,iw)':-2",
                 "-frames:v", "1", "-q:v", "4", "-y", str(tmp)],
                capture_output=True, timeout=30, creationflags=midia.FLAGS_SUB)
            if r.returncode != 0 or not tmp.exists():
                return None
            return "data:image/jpeg;base64," + base64.b64encode(tmp.read_bytes()).decode()
        except subprocess.TimeoutExpired:
            return None
        finally:
            tmp.unlink(missing_ok=True)

    def abrir_pasta(self, caminho):
        subprocess.Popen(["explorer", "/select,", str(Path(caminho))])

    def abrir_arquivo(self, caminho):
        os.startfile(caminho)

    def baixar_modelo(self, nome):
        if nome not in MODELOS_CURADOS or isinstance(self.downloads.get(nome), (int, float)):
            return
        self.downloads[nome] = 0
        threading.Thread(target=self._baixar, args=(nome,), daemon=True).start()

    def _baixar(self, nome):
        try:
            destino = Path(midia.MODELOS)
            for ext in (".param", ".bin"):
                url = BASE_MODELOS + urllib.parse.quote(nome + ext)
                tmp = destino / (nome + ext + ".baixando")
                with urllib.request.urlopen(url, timeout=60) as resp, open(tmp, "wb") as f:
                    total = int(resp.headers.get("Content-Length") or 0)
                    lido = 0
                    while True:
                        parte = resp.read(256 * 1024)
                        if not parte:
                            break
                        f.write(parte)
                        lido += len(parte)
                        if total and ext == ".bin":  # o .param é minúsculo
                            self.downloads[nome] = round(lido / total * 100)
                tmp.rename(destino / (nome + ext))
            self.downloads[nome] = "ok"
        except Exception as e:  # rede/disco: mostrar na UI em vez de morrer
            self.downloads[nome] = f"erro: {e}"


def instancia_unica(arquivos, preset=None):
    """True = esta é a instância dona da janela.

    Lock ocupado mas SEM janela = dono travado/zumbi: derruba e assume, senão o
    app nunca mais abre (era o bug de "cliquei e não acontece nada").
    """
    GUI_JOBS.mkdir(exist_ok=True)
    if midia.pegar_lock(GUI_LOCK):
        return True
    if _trazer_pra_frente():
        for a in arquivos:
            corpo = f"{preset}\n{a}" if preset else a
            (GUI_JOBS / f"{uuid.uuid4().hex}.job").write_text(corpo, encoding="utf-8")
        return False
    try:
        pid = int(GUI_LOCK.read_text() or 0)
        if pid and pid != os.getpid():
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, creationflags=midia.FLAGS_SUB)
    except (OSError, ValueError):
        pass
    GUI_LOCK.unlink(missing_ok=True)
    return midia.pegar_lock(GUI_LOCK)


def _trazer_pra_frente():
    """Mostra a janela existente. False = não existe janela nenhuma."""
    u32 = ctypes.windll.user32
    hwnd = u32.FindWindowW(None, "Mídia Hub")
    if not hwnd:
        return False
    u32.ShowWindow(hwnd, 5)   # SW_SHOW — a janela pode estar oculta, não só minimizada
    u32.ShowWindow(hwnd, 9)   # SW_RESTORE
    u32.SetForegroundWindow(hwnd)  # se o Windows negar, pisca na barra
    return True


def _apos_start(janela, api):
    # ícone: pywebview no Windows não aceita — WM_SETICON direto na janela
    u32 = ctypes.windll.user32
    ico = str(Path(__file__).parent / "icone.ico")
    for _ in range(50):
        hwnd = u32.FindWindowW(None, "Mídia Hub")
        if hwnd:
            break
        time.sleep(0.1)
    else:
        return
    for tam, tipo in ((16, 0), (32, 1)):  # ICON_SMALL, ICON_BIG
        h = u32.LoadImageW(None, ico, 1, tam, tam, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
        if h:
            u32.SendMessageW(hwnd, 0x0080, tipo, h)  # WM_SETICON

    # drop com caminho real: só o evento DOM do lado Python traz pywebviewFullPath
    def _drop(e):
        arquivos = [f.get("pywebviewFullPath")
                    for f in e.get("dataTransfer", {}).get("files", [])]
        arquivos = [a for a in arquivos if a]
        if arquivos:
            with api._trava:
                api._pendentes.extend(arquivos)
    janela.dom.document.on("drop", DOMEventHandler(_drop, prevent_default=True))

    # fechar = processo morre. Sem isto o pywebview pode deixar a janela oculta
    # com o processo vivo segurando o lock, e o app nunca mais abre.
    def _fechou():
        GUI_LOCK.unlink(missing_ok=True)
        os._exit(0)
    janela.events.closed += _fechou


def main():
    argv = sys.argv[1:]
    preset = None
    if argv[:1] == ["--preset"] and len(argv) >= 3:
        preset = argv[1]
        argv = argv[2:]
    arquivos = [a for a in argv if Path(a).exists()]
    if not instancia_unica(arquivos, preset):
        return
    try:
        # identidade própria na barra de tarefas (senão agrupa como "Python")
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("RaymundoJMSN.MidiaHub")
    except Exception:
        pass
    try:
        api = Api(arquivos, preset)
        janela = webview.create_window(
            "Mídia Hub", str(Path(__file__).parent / "gui.html"),
            js_api=api, width=980, height=760, background_color="#14161a")
        webview.start(_apos_start, (janela, api))
    finally:
        GUI_LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
