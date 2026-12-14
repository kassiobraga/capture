"""Consultas ao servidor X11: foto da tela e janelas visiveis.

Usa python-xlib quando ele esta disponivel (e o caso do pacote Flatpak, que nao
tem maim, xprop nem xwininfo). Sem ele, cai nos programas externos.
"""
import ctypes
import functools
import importlib.util
import re
import subprocess
import sys
import time

_XLIB = None  # cache de (X, xdisplay, xauth) ou False se indisponivel
_TEM_XLIB = None

FAMILIA_QUALQUER = 0xFFFF  # FamilyWild do Xauthority


def _importa_xlib():
    """Carrega python-xlib sob demanda (evita ~30 submódulos no startup)."""
    global _XLIB, _TEM_XLIB
    if _XLIB is None:
        try:
            from Xlib import X, display as xdisplay, xauth
            _XLIB = (X, xdisplay, xauth)
            _TEM_XLIB = True
        except ImportError:  # sem python-xlib: so os programas externos
            _XLIB = False
            _TEM_XLIB = False
    return _XLIB or None


def _abre():
    """Conexao com o display X. Aceita cookies 'FamilyWild', que o python-xlib ignora."""
    xlib = _importa_xlib()
    if xlib is None:
        raise RuntimeError("python-xlib nao esta instalado")
    _X, xdisplay, xauth = xlib
    try:
        return xdisplay.Display()
    except Exception:
        original = xauth.Xauthority.get_best_auth

        def com_coringa(self, family, address, dispno, types=(b"MIT-MAGIC-COOKIE-1",)):
            try:
                return original(self, family, address, dispno, types)
            except Exception:
                for efam, _eaddr, enum, ename, edata in self.entries:
                    if efam == FAMILIA_QUALQUER and enum in (b"", dispno) and ename in types:
                        return ename, edata
                raise
        xauth.Xauthority.get_best_auth = com_coringa
        try:
            return xdisplay.Display()
        finally:
            xauth.Xauthority.get_best_auth = original


def tem_xlib():
    global _TEM_XLIB
    if _TEM_XLIB is None:
        _TEM_XLIB = importlib.util.find_spec("Xlib") is not None
    return _TEM_XLIB


def tem_captura():
    """Ha como fotografar a tela sem o maim (libX11 ou python-xlib)?"""
    if tem_xlib():
        return True
    try:
        _libx11()
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- rolagem por XTest

def rolar_roda(x, y, cliques=1, baixo=True, enviar=None):
    """Envia cliques da roda do mouse na posicao (x, y) via XTest."""
    if cliques < 1:
        raise ValueError("cliques deve ser >= 1")
    B = 5 if baixo else 4
    if enviar is not None:
        enviar("move", 0, x, y)
        for _ in range(cliques):
            enviar("press", B, x, y)
            enviar("release", B, x, y)
        return

    xlib = _importa_xlib()
    if xlib is None:
        raise RuntimeError("python-xlib nao esta instalado")
    X = xlib[0]
    try:
        from Xlib.ext import xtest as _xtest
    except ImportError:
        raise RuntimeError("python-xlib nao esta instalado")

    # Uma unica conexao X11 e um unico sync para todo o passo de rolagem
    d = _abre()
    try:
        _xtest.fake_input(d, X.MotionNotify, 0, x=x, y=y)
        for _ in range(cliques):
            _xtest.fake_input(d, X.ButtonPress, B, x=x, y=y)
            _xtest.fake_input(d, X.ButtonRelease, B, x=x, y=y)
        d.sync()
    finally:
        d.close()


# ---------------------------------------------------------------- foto da tela

class _XImage(ctypes.Structure):
    _fields_ = [("width", ctypes.c_int), ("height", ctypes.c_int), ("xoffset", ctypes.c_int),
                ("format", ctypes.c_int), ("data", ctypes.c_void_p), ("byte_order", ctypes.c_int),
                ("bitmap_unit", ctypes.c_int), ("bitmap_bit_order", ctypes.c_int),
                ("bitmap_pad", ctypes.c_int), ("depth", ctypes.c_int), ("bytes_per_line", ctypes.c_int),
                ("bits_per_pixel", ctypes.c_int), ("red_mask", ctypes.c_ulong),
                ("green_mask", ctypes.c_ulong), ("blue_mask", ctypes.c_ulong),
                ("obdata", ctypes.c_void_p), ("f", ctypes.c_void_p * 6)]


_erro_x = []
_TRATA_ERRO = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(
    lambda _d, _e: _erro_x.append(1) or 0)  # sem isto, um erro do X encerraria o processo


@functools.lru_cache(maxsize=1)
def _libx11():
    try:
        x = ctypes.CDLL("libX11.so.6")
    except OSError:
        from ctypes import util as _cutil
        nome = _cutil.find_library("X11") or "libX11.so.6"
        x = ctypes.CDLL(nome)
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    for f in ("XDefaultScreen", "XCloseDisplay", "XSync", "XFlush", "XGrabServer", "XUngrabServer"):
        getattr(x, f).argtypes = [ctypes.c_void_p] + ([ctypes.c_int] if f == "XSync" else [])
    x.XRootWindow.restype = ctypes.c_ulong
    x.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x.XDisplayWidth.argtypes = x.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x.XGetImage.restype = ctypes.POINTER(_XImage)
    x.XGetImage.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                            ctypes.c_uint, ctypes.c_ulong, ctypes.c_int]
    x.XMoveWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int]
    x.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x.XSetErrorHandler.restype = ctypes.c_void_p
    x.XSetErrorHandler.argtypes = [ctypes.c_void_p]
    return x


def _para_cairo(dados, w, h, passo_origem):
    import cairo
    img = cairo.ImageSurface(cairo.FORMAT_RGB24, w, h)
    destino, passo = img.get_data(), img.get_stride()
    if passo == passo_origem:
        destino[:h * passo] = dados[:h * passo]
    else:
        n = w * 4
        for i in range(h):
            destino[i * passo:i * passo + n] = dados[i * passo_origem:i * passo_origem + n]
    img.mark_dirty()
    return img


def _combinar_quadros(q1, q2, q3, h, passo):
    """Remove faixas transientes do compositor (tearing/wallpaper) por consenso linha a linha."""
    if q1 == q2:
        return q1
    if q2 == q3:
        return q2
    if q1 == q3:
        return q1
    linhas = []
    for i in range(h):
        ini = i * passo
        fim = ini + passo
        l1 = q1[ini:fim]
        l2 = q2[ini:fim]
        if l1 == l2:
            linhas.append(l1)
        else:
            l3 = q3[ini:fim]
            if l2 == l3:
                linhas.append(l2)
            elif l1 == l3:
                linhas.append(l1)
            else:
                linhas.append(l3)
    return b"".join(linhas)


def _capturar_estavel(ler_quadro, intervalo=0.04, dormir=time.sleep):
    """Le 2 quadros (ou 3 se diferirem) e elimina faixas de 1 frame sem atrasar a captura."""
    q1, w, h, passo = ler_quadro()
    if intervalo > 0:
        dormir(intervalo)
    q2, w2, h2, passo2 = ler_quadro()
    if (w2, h2, passo2) != (w, h, passo):
        return q2, w2, h2, passo2
    if q1 == q2:
        return q1, w, h, passo
    if intervalo > 0:
        dormir(intervalo)
    q3, w3, h3, passo3 = ler_quadro()
    if (w3, h3, passo3) != (w, h, passo):
        return q3, w3, h3, passo3
    return _combinar_quadros(q1, q2, q3, h, passo), w, h, passo


def _foto_libx11():
    """Tela inteira com XGrabServer + consenso entre quadros pela libX11."""
    x = _libx11()
    d = x.XOpenDisplay(None)
    if not d:
        raise RuntimeError("nao foi possivel abrir o display X")
    anterior = x.XSetErrorHandler(ctypes.cast(_TRATA_ERRO, ctypes.c_void_p))
    try:
        tela = x.XDefaultScreen(d)
        raiz = x.XRootWindow(d, tela)

        def ler():
            w, h = x.XDisplayWidth(d, tela), x.XDisplayHeight(d, tela)
            del _erro_x[:]
            x.XGrabServer(d)
            try:
                x.XSync(d, 0)
                im = x.XGetImage(d, raiz, 0, 0, w, h, ctypes.c_ulong(-1).value, 2)  # ZPixmap
            finally:
                x.XUngrabServer(d)
                x.XFlush(d)
            if not im or _erro_x:
                raise RuntimeError("o servidor X recusou a captura")
            try:
                r = im.contents
                if r.bits_per_pixel != 32 or r.byte_order != 0 or r.depth not in (24, 32):
                    raise RuntimeError("formato de pixel nao suportado (%d bpp)" % r.bits_per_pixel)
                dados = ctypes.string_at(r.data, r.bytes_per_line * h)
                return dados, w, h, r.bytes_per_line
            finally:
                ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)(im.contents.f[1])(im)  # destroy_image

        dados, w, h, passo = _capturar_estavel(ler)
        return _para_cairo(dados, w, h, passo)
    finally:
        x.XSetErrorHandler(anterior)
        x.XCloseDisplay(d)


def tamanho_da_tela():
    """Devolve (largura, altura) da tela X11 sem fotografar a tela, ou None se indisponivel."""
    try:
        x = _libx11()
        d = x.XOpenDisplay(None)
        if d:
            try:
                tela = x.XDefaultScreen(d)
                return int(x.XDisplayWidth(d, tela)), int(x.XDisplayHeight(d, tela))
            finally:
                x.XCloseDisplay(d)
    except Exception:
        pass
    xlib = _importa_xlib()
    if xlib is not None:
        try:
            d = _abre()
            try:
                geo = d.screen().root.get_geometry()
                return int(geo.width), int(geo.height)
            finally:
                d.close()
        except Exception:
            pass
    return None


def _foto_xlib():
    """Mesma coisa pelo python-xlib: mais lento em telas grandes, usado se a libX11 falhar."""
    xlib = _importa_xlib()
    if xlib is None:
        raise RuntimeError("python-xlib nao esta instalado")
    X = xlib[0]
    d = _abre()
    try:
        raiz = d.screen().root

        def ler():
            geo = raiz.get_geometry()
            w, h = geo.width, geo.height
            bpp = {f.depth: f.bits_per_pixel for f in d.display.info.pixmap_formats}.get(geo.depth)
            if geo.depth not in (24, 32) or bpp != 32 or d.display.info.image_byte_order != X.LSBFirst:
                raise RuntimeError("formato de pixel nao suportado (profundidade %d)" % geo.depth)
            # Um unico pedido: o servidor copia a tela de uma vez (em faixas, cada faixa saia de
            # um instante diferente e um redesenho no meio deixava listras na captura).
            dados = raiz.get_image(0, 0, w, h, X.ZPixmap, 0xFFFFFFFF).data
            return (dados if isinstance(dados, bytes) else bytes(dados)), w, h, w * 4

        dados, w, h, passo = _capturar_estavel(ler)
        return _para_cairo(dados, w, h, passo)
    finally:
        d.close()


def foto_da_tela():
    """cairo.ImageSurface (RGB24) com todos os monitores, sem o cursor.

    Levanta excecao se nao for possivel; quem chama pode entao tentar o maim.
    """
    try:
        return _foto_libx11()
    except Exception as e:
        if not tem_xlib():
            raise
        print("libX11 nao capturou a tela (%s); usando python-xlib" % e, file=sys.stderr)
        return _foto_xlib()


# ---------------------------------------------------------------- janelas

def _ajusta(x, y, w, h, gtk, net):
    """Desconta a sombra do cliente (GTK) ou soma a moldura do gerenciador."""
    if gtk:  # sombra do cliente: encolhe
        l, r, t, b = gtk
        return x + l, y + t, w - l - r, h - t - b
    if net:  # moldura do gerenciador: inclui
        l, r, t, b = net
        return x - l, y - t, w + l + r, h + t + b
    return x, y, w, h


def _executa(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=2).stdout


def listar_janelas(executa=None):
    """Retangulos (x, y, w, h) das janelas visiveis, de baixo para cima.

    Sem `executa`, usa python-xlib se houver. `executa(args)` devolve a saida de
    texto de xprop/xwininfo; e o caminho sem python-xlib, trocavel nos testes.
    """
    if executa is None and tem_xlib():
        try:
            return _listar_xlib()
        except Exception:
            pass
    return _listar_comandos(executa or _executa)


def _listar_xlib():
    xlib = _importa_xlib()
    if xlib is None:
        return []
    X = xlib[0]
    d = _abre()
    try:
        raiz = d.screen().root
        # Resolve todos os atomos uma unica vez fora do loop (evita ~6 roundtrips por janela)
        a_lista = d.intern_atom("_NET_CLIENT_LIST_STACKING")
        a_atual = d.intern_atom("_NET_CURRENT_DESKTOP")
        a_estado = d.intern_atom("_NET_WM_STATE")
        a_escondida = d.intern_atom("_NET_WM_STATE_HIDDEN")
        a_mesa = d.intern_atom("_NET_WM_DESKTOP")
        a_gtk = d.intern_atom("_GTK_FRAME_EXTENTS")
        a_net = d.intern_atom("_NET_FRAME_EXTENTS")

        def prop(jan, atomo):
            p = jan.get_full_property(atomo, X.AnyPropertyType)
            return list(p.value) if p is not None else None

        ids = prop(raiz, a_lista) or []
        atual = (prop(raiz, a_atual) or [None])[0]
        res = []
        for wid in ids:
            try:
                jan = d.create_resource_object("window", wid)
                if jan.get_attributes().map_state != X.IsViewable:
                    continue
                if a_escondida in (prop(jan, a_estado) or []):
                    continue
                mesa = prop(jan, a_mesa)
                if mesa and atual is not None and mesa[0] not in (atual, 0xFFFFFFFF):
                    continue
                geo = jan.get_geometry()
                pos = raiz.translate_coords(jan, 0, 0)
                gtk = prop(jan, a_gtk)
                net = prop(jan, a_net)
            except Exception:  # a janela pode sumir no meio da consulta
                continue
            x, y, w, h = _ajusta(pos.x, pos.y, geo.width, geo.height,
                                 gtk if gtk and len(gtk) == 4 else None,
                                 net if net and len(net) == 4 else None)
            if w > 20 and h > 20:
                res.append((x, y, w, h))
        return res
    finally:
        d.close()


def _listar_comandos(executa):
    try:
        raiz = executa(["xprop", "-root", "_NET_CLIENT_LIST_STACKING", "_NET_CURRENT_DESKTOP"])
    except Exception:
        return []
    ids, atual = [], None
    for ln in raiz.splitlines():
        if ln.startswith("_NET_CLIENT_LIST_STACKING"):
            ids = re.findall(r"0x[0-9a-fA-F]+", ln)
        elif ln.startswith("_NET_CURRENT_DESKTOP"):
            m = re.search(r"= (\d+)", ln)
            atual = int(m.group(1)) if m else None
    res = []
    for wid in ids:
        try:
            info = executa(["xwininfo", "-id", wid])
            prop = executa(["xprop", "-id", wid, "_NET_WM_DESKTOP", "_GTK_FRAME_EXTENTS",
                            "_NET_FRAME_EXTENTS", "_NET_WM_STATE"])
        except Exception:
            continue
        if "IsViewable" not in info or "_NET_WM_STATE_HIDDEN" in prop:
            continue

        def num(rot, txt=info):
            m = re.search(rot + r"\s*(-?\d+)", txt)
            return int(m.group(1)) if m else 0

        m = re.search(r"_NET_WM_DESKTOP\(CARDINAL\) = (\d+)", prop)
        if m and atual is not None and int(m.group(1)) not in (atual, 0xFFFFFFFF):
            continue
        g = re.search(r"_GTK_FRAME_EXTENTS\(CARDINAL\) = (\d+), (\d+), (\d+), (\d+)", prop)
        n = re.search(r"_NET_FRAME_EXTENTS\(CARDINAL\) = (\d+), (\d+), (\d+), (\d+)", prop)
        x, y, w, h = _ajusta(num("Absolute upper-left X:"), num("Absolute upper-left Y:"),
                             num("Width:"), num("Height:"),
                             tuple(map(int, g.groups())) if g else None,
                             tuple(map(int, n.groups())) if n else None)
        if w > 20 and h > 20:
            res.append((x, y, w, h))
    return res


# ---------------------------------------------------------------- gravacao e barra

def _limita_na_raiz(x, y, w, h, tw, th):
    """Prende o retangulo (x, y, w, h) dentro de (0, 0, tw, th)."""
    x0 = max(0, min(int(x), tw - 1))
    y0 = max(0, min(int(y), th - 1))
    x1 = max(x0 + 1, min(int(x) + max(1, int(w)), tw))
    y1 = max(y0 + 1, min(int(y) + max(1, int(h)), th))
    return x0, y0, x1 - x0, y1 - y0


class CapturadorRegiao:
    """Mantem uma conexao X11 aberta para ler quadros BGR0 seguidos de uma regiao."""

    def __init__(self, x, y, w, h):
        self._lib = None
        self._d_lib = None
        self._raiz_lib = 0
        self._d_xlib = None
        self._raiz_xlib = None
        self._fechado = False
        try:
            lib = _libx11()
            d = lib.XOpenDisplay(None)
            if not d:
                raise RuntimeError("nao foi possivel abrir o display X")
            tela = lib.XDefaultScreen(d)
            tw, th = lib.XDisplayWidth(d, tela), lib.XDisplayHeight(d, tela)
            self.x, self.y, self.w, self.h = _limita_na_raiz(x, y, w, h, tw, th)
            self._lib = lib
            self._d_lib = d
            self._raiz_lib = lib.XRootWindow(d, tela)
            return
        except Exception:
            if self._d_lib and self._lib:
                self._lib.XCloseDisplay(self._d_lib)
                self._d_lib = None
            if not tem_xlib():
                raise
        self._x_const = _importa_xlib()[0]
        d = _abre()
        raiz = d.screen().root
        geo = raiz.get_geometry()
        self.x, self.y, self.w, self.h = _limita_na_raiz(x, y, w, h, geo.width, geo.height)
        self._d_xlib = d
        self._raiz_xlib = raiz

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.fechar()

    def quadro(self):
        """Devolve bytes BGR0 (w * h * 4) do retangulo na tela."""
        if self._fechado:
            raise RuntimeError("capturador ja foi fechado")
        w, h = self.w, self.h
        linha = w * 4
        if self._d_lib is not None:
            im = self._lib.XGetImage(self._d_lib, self._raiz_lib, self.x, self.y,
                                     w, h, ctypes.c_ulong(-1).value, 2)
            if not im:
                raise RuntimeError("o servidor X recusou o quadro")
            try:
                r = im.contents
                if r.bits_per_pixel != 32 or r.byte_order != 0 or r.depth not in (24, 32):
                    raise RuntimeError("formato de pixel nao suportado (%d bpp)" % r.bits_per_pixel)
                passo = r.bytes_per_line
                bruto = ctypes.string_at(r.data, passo * h)
                if passo == linha:
                    return bruto
                return b"".join(bruto[i * passo:i * passo + linha] for i in range(h))
            finally:
                ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)(im.contents.f[1])(im)
        dados = self._raiz_xlib.get_image(self.x, self.y, w, h, self._x_const.ZPixmap, 0xFFFFFFFF).data
        return dados if isinstance(dados, bytes) else bytes(dados)

    def para_superficie(self, dados):
        """Converte um quadro BGR0 em cairo.ImageSurface (RGB24)."""
        return _para_cairo(dados, self.w, self.h, self.w * 4)

    def fechar(self):
        if self._fechado:
            return
        self._fechado = True
        if self._d_lib is not None:
            self._lib.XCloseDisplay(self._d_lib)
            self._d_lib = None
        if self._d_xlib is not None:
            self._d_xlib.close()
            self._d_xlib = None


def posicionar_janela_x11(xid, x, y, acima=True):
    """Move a janela `xid` para (x, y) na raiz X11 e a mantem no topo."""
    if not xid:
        return False
    px, py = int(round(x)), int(round(y))
    xlib = _importa_xlib()
    if xlib is not None:
        X = xlib[0]
        try:
            from Xlib.protocol import event
            d = _abre()
            try:
                raiz = d.screen().root
                jan = d.create_resource_object("window", int(xid))
                jan.configure(x=px, y=py, stack_mode=X.Above)
                if acima:
                    st = d.intern_atom("_NET_WM_STATE")
                    ab = d.intern_atom("_NET_WM_STATE_ABOVE")
                    sk = d.intern_atom("_NET_WM_STATE_STICKY")
                    ev = event.ClientMessage(window=jan, client_type=st, data=(32, [1, ab, sk, 1, 0]))
                    raiz.send_event(ev, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
                d.sync()
                return True
            finally:
                d.close()
        except Exception:
            pass
    try:
        lib = _libx11()
        d = lib.XOpenDisplay(None)
        if d:
            try:
                lib.XMoveWindow(d, int(xid), px, py)
                if acima:
                    lib.XRaiseWindow(d, int(xid))
                lib.XFlush(d)
                return True
            finally:
                lib.XCloseDisplay(d)
    except Exception:
        pass
    return False
