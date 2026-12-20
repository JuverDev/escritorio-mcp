"""MCP para ver y manejar el escritorio (Hyprland, Wayland) y dibujar encima.

Herramientas:
  ver_pantalla         captura de la pantalla, de una ventana o de una región
  ventanas             lista de ventanas abiertas y el escritorio activo
  abrir_app            lanza un programa y espera su ventana
  cerrar_ventana       cierra una ventana (cierre normal: la app puede preguntar)
  enfocar_ventana      la trae al frente (cambia de escritorio si hace falta)
  cambiar_escritorio   va a un escritorio
  mover_ventana        manda una ventana a otro escritorio
  clic / desplazar     ratón virtual por /dev/uinput
  escribir / teclas    teclado real por uinput (y portapapeles para texto)
  ubicar_texto / clic_en_texto   texto en pantalla con OCR (coordenadas exactas)
  notas_abiertas       qué notas hay abiertas en Obsidian (todas las bóvedas, pestañas, líneas visibles)
  nota_abierta         lee una nota (la abierta o cualquiera), por tramos y con números de línea
  ir_a_obsidian        enfoca (o abre) la ventana de una bóveda
  mostrar_en_nota      pone una parte de una nota en pantalla y la señala con un marco
  editar_nota          cambios quirúrgicos (fragmentos exactos) y los marca en pantalla
                       (con el plugin obsidian-puente/; sin él, lo básico por el título y el disco)
  dibujar / limpiar_dibujo   flechas, marcos, círculos, texto y foco sobre la pantalla

Las coordenadas son siempre las de Hyprland (píxeles lógicos del layout global,
las mismas de `hyprctl clients`). ver_pantalla explica cómo pasar de un píxel de
su imagen a una coordenada de pantalla.

El dibujo lo pinta la configuración de Quickshell `dibujo`
(~/.config/quickshell/dibujo), un proceso aparte de la shell: si no está
corriendo, `dibujar` la arranca.
"""

from __future__ import annotations

import fcntl
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

mcp = MCPServer(
    "escritorio",
    instructions=(
        "Ve y maneja el escritorio Hyprland del usuario. Empieza con `ventanas` o "
        "`ver_pantalla` para saber qué hay. Para señalarle algo al usuario usa "
        "`dibujar` (flechas, marcos, círculos, texto, foco) en coordenadas de pantalla. "
        "Para Obsidian usa `notas_abiertas`, `nota_abierta`, `mostrar_en_nota` y "
        "`editar_nota`, no la leas de la captura. Cerrar ventanas y escribir "
        "afectan el trabajo del usuario: hazlo solo cuando lo pida."
    ),
)


class EscritorioError(ToolError):
    pass


def _completar_entorno() -> None:
    """Los clientes MCP suelen lanzar el servidor con un entorno mínimo: sin él
    hyprctl, grim, wtype y qs no encuentran la sesión gráfica."""
    run = Path(os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        vivas = [d for d in (run / "hypr").glob("*") if (d / ".socket.sock").exists()]
        if vivas:
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = max(vivas, key=lambda d: d.stat().st_mtime).name
    if not os.environ.get("WAYLAND_DISPLAY"):
        sockets = sorted(p.name for p in run.glob("wayland-[0-9]*") if not p.name.endswith(".lock"))
        if sockets:
            os.environ["WAYLAND_DISPLAY"] = sockets[0]


_completar_entorno()


# ---------------------------------------------------------------- Hyprland

def _hypr_json(que: str) -> Any:
    salida = subprocess.run(["hyprctl", que, "-j"], capture_output=True, text=True, timeout=5)
    if salida.returncode != 0:
        raise EscritorioError(f"hyprctl {que} falló: {salida.stderr.strip()}")
    return json.loads(salida.stdout or "null")


def _lua_str(texto: str) -> str:
    """Cadena literal de Lua que no necesita escapes."""
    n = 0
    while f"]{'=' * n}]" in texto:
        n += 1
    return f"[{'=' * n}[{texto}]{'=' * n}]"


def _dispatch(expr: str) -> None:
    """Ejecuta un dispatcher de la config Lua (hl.dsp.*)."""
    salida = subprocess.run(["hyprctl", "dispatch", expr], capture_output=True, text=True, timeout=5)
    texto = (salida.stdout + salida.stderr).strip()
    if salida.returncode != 0 or texto.startswith("error"):
        raise EscritorioError(f"Hyprland rechazó `{expr}`: {texto}")


def _resumen(c: dict[str, Any], activa: str | None) -> dict[str, Any]:
    return {
        "ventana": c["address"],
        "app": c["class"],
        "titulo": c["title"],
        "escritorio": c["workspace"]["name"],
        "x": c["at"][0], "y": c["at"][1], "ancho": c["size"][0], "alto": c["size"][1],
        "flotante": c["floating"],
        "activa": c["address"] == activa,
    }


def _buscar_ventana(sel: str) -> dict[str, Any]:
    """`sel`: dirección (0x…), "activa", o texto que aparece en la app o el título."""
    clientes = [c for c in _hypr_json("clients") if c.get("mapped", True)]
    sel = sel.strip()
    if sel.lower() == "activa":
        act = _hypr_json("activewindow") or {}
        sel = act.get("address") or ""
        if not sel:
            raise EscritorioError("No hay ventana activa.")
    if sel.startswith("0x"):
        for c in clientes:
            if c["address"] == sel:
                return c
        raise EscritorioError(f"No existe la ventana {sel}. Usa `ventanas` para ver las que hay.")
    m = re.fullmatch(r"\s*(\S+)\s+«(.+)»\s*", sel)     # formato del contexto: app «título»
    if m:
        por_titulo = [c for c in clientes if c["class"] == m[1] and c["title"] == m[2]]
        if len(por_titulo) == 1:
            return por_titulo[0]
        sel = m[2]
    s = sel.lower()
    exactas = [c for c in clientes if c["class"].lower() == s]
    hallazgos = exactas or [c for c in clientes if s in c["class"].lower() or s in c["title"].lower()]
    if len(hallazgos) == 1:
        return hallazgos[0]
    if not hallazgos:
        raise EscritorioError(f"Ninguna ventana coincide con «{sel}». Usa `ventanas`.")
    lista = "; ".join(f"{c['address']} {c['class']} «{c['title']}»" for c in hallazgos)
    raise EscritorioError(f"«{sel}» coincide con varias ventanas, usa la dirección: {lista}")


def _monitores() -> list[dict[str, Any]]:
    """Monitores con su tamaño lógico (escala y rotación aplicadas)."""
    res = []
    for m in _hypr_json("monitors"):
        ancho, alto = m["width"] / m["scale"], m["height"] / m["scale"]
        if m.get("transform", 0) % 2:
            ancho, alto = alto, ancho
        res.append({"nombre": m["name"], "x": m["x"], "y": m["y"],
                    "ancho": round(ancho), "alto": round(alto), "enfocado": m["focused"],
                    "escritorio": m["activeWorkspace"]["name"]})
    return res


# ---------------------------------------------------------------- herramientas: ver

@mcp.tool()
def ventanas() -> dict[str, Any]:
    """Ventanas abiertas (todas los escritorios), monitores y escritorio activo.

    Cada ventana trae su dirección (`ventana`, 0x…), que sirve en las demás
    herramientas, y su posición en coordenadas de pantalla.
    """
    activa = (_hypr_json("activewindow") or {}).get("address")
    clientes = [c for c in _hypr_json("clients") if c.get("mapped", True)]
    clientes.sort(key=lambda c: (str(c["workspace"]["id"]).zfill(4), c["at"][1], c["at"][0]))
    return {
        "escritorio_activo": _hypr_json("activeworkspace")["name"],
        "monitores": _monitores(),
        "ventanas": [_resumen(c, activa) for c in clientes],
    }


@mcp.tool(structured_output=False)
def ver_pantalla(
    ventana: str | None = None,
    region: list[int] | None = None,
    ancho_max: int = 1280,
) -> list[Any]:
    """Captura lo que se ve ahora en pantalla.

    ventana: dirección, "activa" o texto de la app/título: captura solo esa ventana
      (tiene que estar visible; si no, enfócala antes).
    region: [x, y, ancho, alto] en coordenadas de pantalla.
    Sin ninguno de los dos captura todos los monitores.
    ancho_max: la imagen se reduce a este ancho como máximo (menos tokens).

    Devuelve la imagen y la regla para convertir sus píxeles a coordenadas de
    pantalla (las que usan clic y dibujar).
    """
    if ventana and region:
        raise EscritorioError("Da `ventana` o `region`, no las dos.")
    if ventana:
        c = _buscar_ventana(ventana)
        x, y, w, h = c["at"][0], c["at"][1], c["size"][0], c["size"][1]
    elif region:
        if len(region) != 4 or region[2] <= 0 or region[3] <= 0:
            raise EscritorioError("region es [x, y, ancho, alto] con ancho y alto positivos.")
        x, y, w, h = region
    else:
        mons = _monitores()
        x = min(m["x"] for m in mons)
        y = min(m["y"] for m in mons)
        w = max(m["x"] + m["ancho"] for m in mons) - x
        h = max(m["y"] + m["alto"] for m in mons) - y
    escala = min(1.0, max(200, ancho_max) / w)
    salida = subprocess.run(
        ["grim", "-g", f"{x},{y} {w}x{h}", "-s", f"{escala:.4f}", "-t", "png", "-l", "1", "-"],
        capture_output=True, timeout=15,
    )
    if salida.returncode != 0:
        raise EscritorioError(f"grim falló: {salida.stderr.decode(errors='replace').strip()}")
    regla = (
        f"Imagen de la región x={x} y={y} {w}x{h} a escala {escala:.3f}. "
        f"Píxel (px, py) de la imagen = pantalla ({x} + px/{escala:.3f}, {y} + py/{escala:.3f})."
    )
    return [Image(data=salida.stdout, format="png"), regla]


# ---------------------------------------------------------------- herramientas: ventanas

_DIRS_APPS = [Path.home() / ".local/share/applications", Path("/usr/share/applications"),
              Path("/var/lib/flatpak/exports/share/applications"),
              Path.home() / ".local/share/flatpak/exports/share/applications"]


def _apps_por_nombre(nombre: str) -> list[tuple[str, str]]:
    """(desktop-id, Name) de las apps instaladas cuyo nombre visible coincide."""
    buscado = nombre.lower().strip()
    hallados: list[tuple[int, str, str]] = []
    vistos: set[str] = set()
    for d in _DIRS_APPS:
        for f in sorted(d.glob("*.desktop")) if d.is_dir() else []:
            if f.name in vistos:
                continue
            vistos.add(f.name)
            try:
                texto = f.read_text(errors="replace")
            except OSError:
                continue
            if re.search(r"^NoDisplay=true", texto, re.M) or re.search(r"^Hidden=true", texto, re.M):
                continue
            seccion = texto.split("\n[", 1)[0]   # solo [Desktop Entry], no las acciones
            m = re.search(r"^Name=(.+)$", seccion, re.M)
            if not m:
                continue
            visible = m.group(1).strip()
            nombres = [visible] + re.findall(r"^(?:Name\[es(?:_\w+)?\]|GenericName(?:\[es(?:_\w+)?\])?)=(.+)$", seccion, re.M)
            mejor = None
            for n in nombres:
                v = n.strip().lower()
                if v == buscado:
                    mejor = 0
                    break
                if buscado in v or (len(v) > 3 and v in buscado):
                    mejor = 1 if mejor is None else mejor
            if mejor is not None:
                hallados.append((mejor, f.stem, visible))
    hallados.sort()
    return [(i, n) for _, i, n in hallados]


@mcp.tool()
def abrir_app(comando: str, esperar_s: float = 6.0) -> dict[str, Any]:
    """Abre una app. `comando` puede ser su NOMBRE VISIBLE como en el lanzador
    ("ArtCraft Launcher", "Archivos", "Obsidian") o un comando ("kitty",
    "google-chrome-stable https://…", "nautilus ~/Documents").

    Espera hasta `esperar_s` segundos a que aparezca una ventana nueva y la devuelve.
    Si la app ya estaba abierta (instancia única), puede no aparecer ventana nueva:
    revisa `ventanas`.
    """
    antes = {c["address"] for c in _hypr_json("clients")}
    ejecutable = comando.split()[0] if comando.split() else ""
    lanzado = comando
    if not shutil.which(ejecutable):
        apps = _apps_por_nombre(comando)
        if not apps:
            raise EscritorioError(f"No hay comando ni app instalada llamada «{comando}».")
        desktop_id, visible = apps[0]
        # Si ya tiene ventana, se enfoca: muchas apps son de instancia única y lanzarlas
        # otra vez no abre nada nuevo.
        abiertas = [c for c in _hypr_json("clients") if c.get("mapped", True) and (
            c["class"].lower() == desktop_id.lower() or c["initialClass"].lower() == desktop_id.lower()
            or c["title"].lower() == visible.lower())]
        if abiertas:
            c = abiertas[0]
            _dispatch(f'hl.dsp.focus({{ window = "address:{c["address"]}" }})')
            activa = (_hypr_json("activewindow") or {}).get("address")
            return {"lanzado": None, "ya_estaba_abierta": _resumen(c, activa),
                    "nota": f"{visible} ya estaba abierta; la enfoqué (escritorio {c['workspace']['name']})."}
        lanzado = f"gtk-launch {desktop_id}"
        comando = f"{visible} ({desktop_id})"
    _dispatch(f"hl.dsp.exec_cmd({_lua_str(lanzado)})")
    limite = time.monotonic() + max(0.0, min(esperar_s, 30.0))
    while time.monotonic() < limite:
        time.sleep(0.25)
        nuevas = [c for c in _hypr_json("clients") if c["address"] not in antes and c.get("mapped", True)]
        if nuevas:
            activa = (_hypr_json("activewindow") or {}).get("address")
            return {"lanzado": comando, "ventanas_nuevas": [_resumen(c, activa) for c in nuevas]}
    return {"lanzado": comando, "ventanas_nuevas": [],
            "nota": "No apareció ventana nueva a tiempo (puede tardar, abrir en una ya existente o no tener ventana)."}


@mcp.tool()
def cerrar_ventana(ventana: str) -> str:
    """Cierra una ventana de forma normal (la app puede pedir confirmación si hay
    cambios sin guardar). `ventana`: dirección, "activa" o texto de la app/título."""
    c = _buscar_ventana(ventana)
    _dispatch(f'hl.dsp.window.close({{ window = "address:{c["address"]}" }})')
    time.sleep(0.4)
    sigue = any(x["address"] == c["address"] for x in _hypr_json("clients"))
    estado = "sigue abierta (quizá pide confirmación)" if sigue else "cerrada"
    return f"{c['class']} «{c['title']}»: {estado}."


@mcp.tool()
def enfocar_ventana(ventana: str) -> str:
    """Trae una ventana al frente y le da el foco, cambiando de escritorio si hace falta."""
    c = _buscar_ventana(ventana)
    _dispatch(f'hl.dsp.focus({{ window = "address:{c["address"]}" }})')
    return f"Enfocada {c['class']} «{c['title']}» en el escritorio {c['workspace']['name']}."


@mcp.tool()
def cambiar_escritorio(escritorio: str) -> str:
    """Va a un escritorio: número ("3"), relativo ("r+1", "r-1") o nombre."""
    if not re.fullmatch(r"[\w+\-:]{1,32}", escritorio):
        raise EscritorioError("Escritorio no válido.")
    _dispatch(f"hl.dsp.focus({{ workspace = {_lua_str(escritorio)} }})")
    return f"Escritorio activo: {_hypr_json('activeworkspace')['name']}."


@mcp.tool()
def mover_ventana(ventana: str, escritorio: str, seguirla: bool = False) -> str:
    """Manda una ventana a otro escritorio. Con seguirla=True también vas tú."""
    if not re.fullmatch(r"[\w+\-:]{1,32}", escritorio):
        raise EscritorioError("Escritorio no válido.")
    c = _buscar_ventana(ventana)
    silencio = "false" if seguirla else "true"
    _dispatch(
        f'hl.dsp.window.move({{ workspace = {_lua_str(escritorio)}, '
        f'window = "address:{c["address"]}", silent = {silencio} }})'
    )
    return f"{c['class']} «{c['title']}» movida al escritorio {escritorio}."


# ---------------------------------------------------------------- ratón (uinput)

_EV_SYN, _EV_KEY, _EV_REL = 0, 1, 2
_REL_X, _REL_Y, _REL_HWHEEL, _REL_WHEEL = 0, 1, 6, 8
_BOTONES = {"izquierdo": 0x110, "derecho": 0x111, "medio": 0x112}
_UI_SET_EVBIT, _UI_SET_KEYBIT, _UI_SET_RELBIT = 0x40045564, 0x40045565, 0x40045566
_UI_DEV_SETUP, _UI_DEV_CREATE = 0x405C5503, 0x5501


class _Raton:
    """Ratón virtual. Se crea una vez y se mantiene: el compositor tarda en
    reconocer un dispositivo nuevo."""

    def __init__(self) -> None:
        self.fd: int | None = None
        self.lock = threading.Lock()

    def _abrir(self) -> int:
        if self.fd is not None:
            return self.fd
        try:
            fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            raise EscritorioError(f"No se pudo abrir /dev/uinput: {e}") from e
        fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_KEY)
        fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_REL)
        for b in _BOTONES.values():
            fcntl.ioctl(fd, _UI_SET_KEYBIT, b)
        for k in range(1, 249):          # teclado completo (códigos evdev)
            fcntl.ioctl(fd, _UI_SET_KEYBIT, k)
        for r in (_REL_X, _REL_Y, _REL_WHEEL, _REL_HWHEEL):
            fcntl.ioctl(fd, _UI_SET_RELBIT, r)
        setup = struct.pack("HHHH80sI", 0x06, 0x1209, 0xE5C0, 2, b"escritorio-mcp entrada", 0)
        fcntl.ioctl(fd, _UI_DEV_SETUP, setup)
        fcntl.ioctl(fd, _UI_DEV_CREATE)
        self.fd = fd
        time.sleep(0.5)
        return fd

    def _ev(self, tipo: int, codigo: int, valor: int) -> None:
        os.write(self.fd, struct.pack("llHHi", 0, 0, tipo, codigo, valor))

    def _syn(self) -> None:
        self._ev(_EV_SYN, 0, 0)

    def ir(self, x: int, y: int) -> None:
        """Lleva el puntero a (x, y) y lo mueve un píxel ida y vuelta: sin un
        movimiento real las apps no se enteran del hover."""
        with self.lock:
            self._abrir()
            _dispatch(f"hl.dsp.cursor.move({{ x = {x}, y = {y} }})")
            self._ev(_EV_REL, _REL_X, 1); self._syn()
            time.sleep(0.02)
            self._ev(_EV_REL, _REL_X, -1); self._syn()
            time.sleep(0.02)
            _dispatch(f"hl.dsp.cursor.move({{ x = {x}, y = {y} }})")
            time.sleep(0.05)

    def clic(self, boton: str, veces: int) -> None:
        with self.lock:
            self._abrir()
            for _ in range(veces):
                self._ev(_EV_KEY, _BOTONES[boton], 1); self._syn()
                time.sleep(0.03)
                self._ev(_EV_KEY, _BOTONES[boton], 0); self._syn()
                time.sleep(0.08)

    def combo(self, codigos: list[int]) -> None:
        """Pulsa una combinación: modificadores abajo, tecla, y suelta en orden inverso."""
        with self.lock:
            self._abrir()
            for c in codigos:
                self._ev(_EV_KEY, c, 1); self._syn()
                time.sleep(0.015)
            time.sleep(0.03)
            for c in reversed(codigos):
                self._ev(_EV_KEY, c, 0); self._syn()
                time.sleep(0.015)

    def rueda(self, pasos: int, horizontal: bool) -> None:
        with self.lock:
            self._abrir()
            codigo = _REL_HWHEEL if horizontal else _REL_WHEEL
            paso = 1 if pasos > 0 else -1
            for _ in range(abs(pasos)):
                self._ev(_EV_REL, codigo, paso); self._syn()
                time.sleep(0.03)


_raton = _Raton()


def _comprobar_objetivo(sel: str, x: int, y: int) -> dict[str, Any]:
    """Comprueba, en este instante, que el punto (x, y) cae sobre la ventana
    `sel` y que esa ventana se ve ahí: su escritorio está a la vista en su
    monitor y ninguna otra ventana del mismo escritorio la tapa en ese punto.
    Si el usuario cambió de escritorio o movió algo, falla en vez de hacer clic
    sobre otra cosa."""
    c = _buscar_ventana(sel)
    nombre = f"{c['class']} «{c['title']}»"
    if c.get("hidden") or not c.get("mapped", True):
        raise EscritorioError(f"{nombre} está oculta: no hago clic.")
    ws = c["workspace"]["id"]
    visible = any(
        m["id"] == c["monitor"] and ws in (m["activeWorkspace"]["id"], (m.get("specialWorkspace") or {}).get("id"))
        for m in _hypr_json("monitors")
    )
    if not visible:
        raise EscritorioError(
            f"{nombre} está en el escritorio {c['workspace']['name']}, que no se ve ahora "
            "(¿el usuario cambió de escritorio?). No hago clic; enfócala primero si toca."
        )
    (wx, wy), (ww, wh) = c["at"], c["size"]
    if not (wx <= x < wx + ww and wy <= y < wy + wh):
        raise EscritorioError(f"({x}, {y}) cae fuera de {nombre} ({wx},{wy} {ww}x{wh}). No hago clic.")

    # Qué ventana queda arriba en ese punto: pantalla completa > flotantes
    # (la usada más recientemente encima) > mosaico.
    def capa(v: dict[str, Any]) -> tuple[int, int]:
        return (0 if v.get("fullscreen") else 1 if v["floating"] or v.get("pinned") else 2,
                v.get("focusHistoryID", 999))

    encima = [
        v for v in _hypr_json("clients")
        if v.get("mapped", True) and not v.get("hidden")
        and (v["workspace"]["id"] == ws or v.get("pinned"))
        and v["at"][0] <= x < v["at"][0] + v["size"][0]
        and v["at"][1] <= y < v["at"][1] + v["size"][1]
    ]
    arriba = min(encima, key=capa) if encima else None
    if arriba is None or arriba["address"] != c["address"]:
        otra = f"{arriba['class']} «{arriba['title']}»" if arriba else "nada"
        raise EscritorioError(f"En ({x}, {y}) lo que se ve es {otra}, no {nombre}. No hago clic.")
    return c


@mcp.tool()
def clic(
    x: int,
    y: int,
    ventana: str | None = None,
    boton: str = "izquierdo",
    veces: int = 1,
    sin_comprobar: bool = False,
) -> str:
    """Mueve el puntero a (x, y) en coordenadas de pantalla y hace clic.

    ventana: la ventana donde debe caer el clic (dirección, "activa" o texto de
      la app/título). Obligatoria: justo antes de cada pulsación se comprueba que
      esa ventana se ve en ese punto; si el usuario cambió de escritorio o algo
      la tapa, no se hace clic y se devuelve un error. Vuelve a mirar la
      pantalla antes de reintentar.
    sin_comprobar: True solo para clics fuera de ventanas (barra, escritorio).
    boton: "izquierdo", "derecho" o "medio". veces: 2 para doble clic.
    Con veces=0 solo mueve el puntero (hover).
    """
    if boton not in _BOTONES:
        raise EscritorioError('boton es "izquierdo", "derecho" o "medio".')
    if not 0 <= veces <= 3:
        raise EscritorioError("veces va de 0 a 3.")
    if not ventana and not sin_comprobar:
        raise EscritorioError("Indica `ventana` (donde debe caer el clic), o sin_comprobar=True si es fuera de ventanas.")
    c = _comprobar_objetivo(ventana, x, y) if ventana else None

    def accion():
        _raton.ir(x, y)
        for _ in range(veces):
            if ventana:   # otra vez: pudo cambiar mientras el puntero viajaba
                _comprobar_objetivo(ventana, x, y)
            _raton.clic(boton, 1)

    if c is None or veces == 0:
        accion()
        efecto = ""
    else:
        efecto = " " + _con_medicion(c, accion)
    destino = f" en {ventana}" if ventana else ""
    return f"Puntero en ({x}, {y})" + (f", {veces} clic {boton}{destino}." if veces else ".") + efecto


@mcp.tool()
def desplazar(
    pasos: int,
    x: int,
    y: int,
    ventana: str | None = None,
    horizontal: bool = False,
    sin_comprobar: bool = False,
) -> str:
    """Gira la rueda del ratón sobre el punto (x, y). pasos > 0 sube (o va a la
    izquierda), < 0 baja. `ventana` como en `clic`: se comprueba que se ve ahí."""
    if not -50 <= pasos <= 50 or pasos == 0:
        raise EscritorioError("pasos va de -50 a 50 y no puede ser 0.")
    if not ventana and not sin_comprobar:
        raise EscritorioError("Indica `ventana`, o sin_comprobar=True.")
    if ventana:
        _comprobar_objetivo(ventana, x, y)
    _raton.ir(x, y)
    if ventana:
        _comprobar_objetivo(ventana, x, y)
    _raton.rueda(pasos if not horizontal else -pasos, horizontal)
    return f"Rueda {pasos} pasos{' en horizontal' if horizontal else ''}."


# ---------------------------------------------------------------- teclado (uinput) y cambios en pantalla

_CODIGOS = {
    "esc": 1, "escape": 1, "minus": 12, "equal": 13, "backspace": 14, "tab": 15, "return": 28, "enter": 28,
    "ctrl": 29, "control": 29, "shift": 42, "mayus": 42, "alt": 56, "space": 57, "espacio": 57,
    "capslock": 58, "super": 125, "logo": 125, "win": 125, "meta": 125, "altgr": 100,
    "home": 102, "inicio": 102, "up": 103, "arriba": 103, "pageup": 104, "page_up": 104, "prior": 104,
    "left": 105, "izquierda": 105, "right": 106, "derecha": 106, "end": 107, "fin": 107,
    "down": 108, "abajo": 108, "pagedown": 109, "page_down": 109, "next": 109,
    "insert": 110, "delete": 111, "supr": 111, "print": 99, "menu": 127,
    "comma": 51, "period": 52, "dot": 52, "slash": 53, "semicolon": 39, "apostrophe": 40,
    "grave": 41, "backslash": 43, "bracketleft": 26, "bracketright": 27,
}
for _i, _l in enumerate("qwertyuiop"):
    _CODIGOS[_l] = 16 + _i
for _i, _l in enumerate("asdfghjkl"):
    _CODIGOS[_l] = 30 + _i
for _i, _l in enumerate("zxcvbnm"):
    _CODIGOS[_l] = 44 + _i
for _i, _d in enumerate("1234567890"):
    _CODIGOS[_d] = 2 + _i
for _i in range(1, 11):
    _CODIGOS[f"f{_i}"] = 58 + _i
_CODIGOS["f11"], _CODIGOS["f12"] = 87, 88
_MODIFICADORES = {29, 42, 56, 100, 125}
_TERMINALES = {"kitty", "foot", "alacritty", "org.wezfurlong.wezterm", "tabby", "konsole",
               "org.gnome.ptyxis", "com.mitchellh.ghostty", "xterm"}


def _codigos(combo: str) -> list[int]:
    partes = [p for p in combo.split("+") if p]
    if not partes:
        raise EscritorioError(f"Combinación vacía: «{combo}»")
    codigos = []
    for p in partes:
        c = _CODIGOS.get(p.lower())
        if c is None:
            raise EscritorioError(f"Tecla desconocida: «{p}». Usa nombres como Return, Escape, Tab, Up, "
                                  "Delete, F5, letras y números, con ctrl/shift/alt/super.")
        codigos.append(c)
    if all(c in _MODIFICADORES for c in codigos) and len(codigos) > 1:
        raise EscritorioError(f"«{combo}» solo tiene modificadores: falta la tecla.")
    return codigos


def _enfocar_para_teclear(ventana: str | None) -> dict[str, Any]:
    """La ventana que recibirá el teclado. Si se da una, la enfoca y espera el foco."""
    if not ventana:
        act = _hypr_json("activewindow") or {}
        if not act.get("address"):
            raise EscritorioError("No hay ventana con el foco.")
        return act
    c = _buscar_ventana(ventana)
    if (_hypr_json("activewindow") or {}).get("address") != c["address"]:
        _dispatch(f'hl.dsp.focus({{ window = "address:{c["address"]}" }})')
        for _ in range(20):
            time.sleep(0.05)
            if (_hypr_json("activewindow") or {}).get("address") == c["address"]:
                break
        else:
            raise EscritorioError(f"No pude darle el foco a {c['class']} «{c['title']}»; no tecleo nada.")
        time.sleep(0.12)
    return c


def _miniatura(c: dict[str, Any]) -> bytes | None:
    """Píxeles RGB de la ventana a 1/4 de tamaño (para saber si algo cambió)."""
    (x, y), (w, h) = c["at"], c["size"]
    r = subprocess.run(["grim", "-g", f"{x},{y} {w}x{h}", "-s", "0.25", "-t", "ppm", "-"],
                       capture_output=True, timeout=10)
    if r.returncode != 0:
        return None
    datos = r.stdout
    # cabecera P6: "P6\n<ancho> <alto>\n255\n"
    campos, pos = [], 0
    while len(campos) < 4:
        while datos[pos:pos + 1].isspace():
            pos += 1
        fin_ = pos
        while not datos[fin_:fin_ + 1].isspace():
            fin_ += 1
        campos.append(datos[pos:fin_])
        pos = fin_
    return datos[pos + 1:]


def _cambio(antes: bytes | None, despues: bytes | None) -> str:
    if not antes or not despues or len(antes) != len(despues):
        return "No pude medir si la ventana cambió."
    distintos = sum(1 for i in range(0, len(antes) - 2, 3)
                    if abs(antes[i] - despues[i]) + abs(antes[i + 1] - despues[i + 1]) + abs(antes[i + 2] - despues[i + 2]) > 40)
    pct = 100 * distintos / max(1, len(antes) // 3)
    if pct < 0.05:
        return "La ventana NO cambió nada visible: probablemente la acción no tuvo efecto. Verifica con mirar_pantalla."
    return f"La ventana cambió un {pct:.1f} % (confirma con mirar_pantalla si importa el resultado exacto)."


def _con_medicion(c: dict[str, Any], accion) -> str:
    antes = _miniatura(c)
    accion()
    time.sleep(0.4)
    actual = next((v for v in _hypr_json("clients") if v["address"] == c["address"]), None)
    if actual is None:
        return "La ventana se cerró."
    if actual["size"] != c["size"] or actual["at"] != c["at"]:
        return "La ventana cambió de tamaño o de lugar."
    return _cambio(antes, _miniatura(actual))


def _portapapeles() -> tuple[str | None, bytes | None]:
    tipos = subprocess.run(["wl-paste", "-l"], capture_output=True, text=True, timeout=3).stdout.split()
    if not tipos:
        return None, None
    tipo = next((t for t in tipos if t.startswith("text/plain")), tipos[0])
    return tipo, subprocess.run(["wl-paste", "-n", "-t", tipo], capture_output=True, timeout=3).stdout


@mcp.tool()
def escribir(texto: str, ventana: str | None = None) -> str:
    """Escribe texto en una ventana. ventana: dónde escribir (dirección, app o título);
    se enfoca antes. Sin ventana escribe en la que tenga el foco. En terminales teclea;
    en las demás apps pega el texto (respetando acentos y signos) y restaura el
    portapapeles. Devuelve si la ventana cambió."""
    if not texto:
        raise EscritorioError("texto vacío.")
    c = _enfocar_para_teclear(ventana)
    destino = f"{c['class']} «{c['title']}»"
    if c["class"].lower() in _TERMINALES:
        def accion():
            r = subprocess.run(["wtype", "-d", "4", "--", texto], capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise EscritorioError(f"wtype falló: {r.stderr.strip()}")
    else:
        def accion():
            tipo, previo = _portapapeles()
            subprocess.run(["wl-copy", "--", texto], timeout=5)
            time.sleep(0.08)
            _raton.combo([_CODIGOS["ctrl"], _CODIGOS["v"]])
            time.sleep(0.25)
            if previo is not None:
                subprocess.run(["wl-copy", "-t", tipo], input=previo, timeout=5)
    efecto = _con_medicion(c, accion)
    return f"Escritos {len(texto)} caracteres en {destino}. {efecto}"


@mcp.tool()
def teclas(combinacion: str, ventana: str | None = None) -> str:
    """Pulsa teclas o atajos con un teclado real (los entiende cualquier app y Hyprland):
    "Return", "Escape", "Tab", "ctrl+a", "ctrl+shift+t", "alt+F4", "super+a", "Down".
    Varias seguidas separadas por espacio: "ctrl+a Delete".
    ventana: a qué ventana mandarlas (se enfoca antes); sin ella, a la que tenga el foco.
    Los atajos con super los atiende Hyprland. Devuelve si la ventana cambió."""
    combos = [_codigos(x) for x in combinacion.split()]
    if not combos:
        raise EscritorioError("Sin teclas.")
    c = _enfocar_para_teclear(ventana)

    def accion():
        for cods in combos:
            _raton.combo(cods)
            time.sleep(0.06)

    efecto = _con_medicion(c, accion)
    return f"Pulsado {combinacion} en {c['class']} «{c['title']}». {efecto}"


# ---------------------------------------------------------------- texto en pantalla (OCR)

def _normal(t: str) -> str:
    t = unicodedata.normalize("NFKD", t.lower())
    return "".join(ch for ch in t if ch.isalnum() or ch.isspace()).strip()


def _ocr_tsv(png: bytes) -> str:
    return subprocess.run(["tesseract", "stdin", "stdout", "-l", "spa+eng" if _OCR_ESP else "eng", "--psm", "11", "tsv"],
                          input=png, capture_output=True, timeout=30,
                          env={**os.environ, "OMP_THREAD_LIMIT": "1"}).stdout.decode(errors="replace")


_FASES_OCR = [
    # 1: grises, e invertida y binarizada (texto claro de botones oscuros con borde)
    [["-colorspace", "Gray"], ["-colorspace", "Gray", "-negate", "-threshold", "50%"]],
    # 2: solo si la 1 no encontró lo buscado
    [["-colorspace", "Gray", "-negate", "-threshold", "40%"], ["-colorspace", "Gray", "-threshold", "50%"]],
]


def _palabras_ocr(x: int, y: int, w: int, h: int, fase: int = 0, png: bytes | None = None) -> list[dict[str, Any]]:
    """Palabras con su caja en coordenadas de PANTALLA.

    La captura (ampliada x2) se lee cuatro veces en paralelo con distinto
    preprocesado y las palabras se juntan sin duplicar."""
    if png is None:
        png = subprocess.run(["grim", "-g", f"{x},{y} {w}x{h}", "-s", "2", "-t", "png", "-"],
                             capture_output=True, timeout=15).stdout
    trabajos = [(0, extra) for extra in _FASES_OCR[fase]]

    def leer(trabajo):
        arriba, extra = trabajo
        img = subprocess.run(["magick", "png:-", *extra, "png:-"], input=png, capture_output=True, timeout=20).stdout
        return arriba, _ocr_tsv(img)

    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
        lecturas = list(pool.map(leer, trabajos))

    palabras: list[dict[str, Any]] = []
    for n, (arriba, tsv) in enumerate(lecturas):
        for fila in tsv.splitlines()[1:]:
            c = fila.split("\t")
            if len(c) < 12 or not c[11].strip() or float(c[10]) < 30:
                continue
            izq, arr, an, al = (int(v) for v in c[6:10])
            for trozo in re.findall(r"[^\s\[\]()|]+", c[11]):     # "][No" → "No"
                if not _normal(trozo):
                    continue
                desplaz = c[11].find(trozo) / max(1, len(c[11]))
                p = {"texto": trozo, "x": x + (izq + an * desplaz) / 2, "y": y + (arr + arriba) / 2,
                     "w": an * len(trozo) / max(1, len(c[11])) / 2, "h": al / 2,
                     "linea": (n, c[2], c[3], c[4])}
                if not any(abs(q["x"] - p["x"]) < 6 and abs(q["y"] - p["y"]) < 6 and _normal(q["texto"]) == _normal(p["texto"])
                           for q in palabras):
                    palabras.append(p)
    return palabras


_OCR_ESP = "spa" in subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True).stdout \
    if shutil.which("tesseract") else False


def _visible(c: dict[str, Any]) -> bool:
    ws = c["workspace"]["id"]
    return not c.get("hidden") and any(
        m["id"] == c["monitor"] and ws in (m["activeWorkspace"]["id"], (m.get("specialWorkspace") or {}).get("id"))
        for m in _hypr_json("monitors"))


def _region(ventana: str | None) -> tuple[int, int, int, int, str]:
    if ventana:
        c = _buscar_ventana(ventana)
        if not _visible(c):
            raise EscritorioError(f"{c['class']} «{c['title']}» está en el escritorio {c['workspace']['name']}, "
                                  "que no se ve: enfócala antes de leerla.")
        return c["at"][0], c["at"][1], c["size"][0], c["size"][1], f"{c['class']} «{c['title']}»"
    m = next((m for m in _monitores() if m["enfocado"]), _monitores()[0])
    return m["x"], m["y"], m["ancho"], m["alto"], f"monitor {m['nombre']}"


def _buscar_texto(texto: str, ventana: str | None) -> tuple[list[dict[str, Any]], str]:
    if not shutil.which("tesseract"):
        raise EscritorioError("tesseract no está instalado.")
    x, y, w, h, donde = _region(ventana)
    buscado = _normal(texto).split()
    if not buscado:
        raise EscritorioError("texto vacío.")
    png = subprocess.run(["grim", "-g", f"{x},{y} {w}x{h}", "-s", "2", "-t", "png", "-"],
                         capture_output=True, timeout=15).stdout
    palabras: list[dict[str, Any]] = []
    for fase in range(len(_FASES_OCR)):
        palabras += _palabras_ocr(x, y, w, h, fase, png)
        hallados = _encadenar(palabras, buscado)
        if hallados:
            break
    return hallados, donde


def _encadenar(palabras: list[dict[str, Any]], buscado: list[str]) -> list[dict[str, Any]]:
    """Apariciones de la frase `buscado` entre las palabras leídas, encadenadas por posición."""
    def parecida(a: str, b: str) -> bool:
        return a == b or (len(b) > 3 and len(a) > 2 and (b in a or a in b))

    def siguiente(actual: dict[str, Any], palabra: str) -> dict[str, Any] | None:
        """La palabra que sigue a `actual` en la misma línea, justo a su derecha."""
        fin_x, centro_y = actual["x"] + actual["w"], actual["y"] + actual["h"] / 2
        candidatas = [q for q in palabras
                      if parecida(_normal(q["texto"]), palabra)
                      and abs(q["y"] + q["h"] / 2 - centro_y) <= max(q["h"], actual["h"]) * 0.6
                      and -2 <= q["x"] - fin_x <= max(q["h"], actual["h"]) * 2.5]
        return min(candidatas, key=lambda q: q["x"] - fin_x) if candidatas else None

    hallados = []
    for p in palabras:
        if not parecida(_normal(p["texto"]), buscado[0]):
            continue
        cadena = [p]
        for palabra in buscado[1:]:
            q = siguiente(cadena[-1], palabra)
            if q is None:
                break
            cadena.append(q)
        if len(cadena) < len(buscado):
            continue
        x0 = min(q["x"] for q in cadena); y0 = min(q["y"] for q in cadena)
        x1 = max(q["x"] + q["w"] for q in cadena); y1 = max(q["y"] + q["h"] for q in cadena)
        centro = (round((x0 + x1) / 2), round((y0 + y1) / 2))
        if any(abs(m["x"] - centro[0]) < 8 and abs(m["y"] - centro[1]) < 8 for m in hallados):
            continue
        exacto = all(_normal(q["texto"]) == b for q, b in zip(cadena, buscado))
        hallados.append({"texto": " ".join(q["texto"] for q in cadena), "x": centro[0], "y": centro[1],
                         "caja": [round(x0), round(y0), round(x1 - x0), round(y1 - y0)], "exacto": exacto})
    hallados.sort(key=lambda m: not m["exacto"])
    return hallados


@mcp.tool()
def ubicar_texto(texto: str, ventana: str | None = None) -> dict[str, Any]:
    """Encuentra un texto visible en pantalla (o en una ventana) con OCR y devuelve sus
    coordenadas EXACTAS de pantalla: centro (x, y) y caja [x, y, ancho, alto] de cada
    aparición. Úsalo antes de hacer clic o de señalar algo con dibujar; es mucho más
    preciso que estimar coordenadas a ojo."""
    hallados, donde = _buscar_texto(texto, ventana)
    if not hallados:
        return {"encontrado": False, "donde": donde,
                "nota": "No lo leí. Prueba con menos palabras, otra ventana, o usa mirar_pantalla."}
    return {"encontrado": True, "donde": donde, "apariciones": hallados[:6]}


@mcp.tool()
def clic_en_texto(texto: str, ventana: str, aparicion: int = 1, boton: str = "izquierdo", veces: int = 1) -> str:
    """Hace clic sobre un texto visible (un botón, enlace, opción de menú) ubicado con OCR
    dentro de una ventana. aparicion: cuál, si el texto sale varias veces (1 = la primera).
    Devuelve si la ventana cambió tras el clic."""
    objetivo = _buscar_ventana(ventana)
    if objetivo["class"].lower() in _TERMINALES:
        raise EscritorioError("Es una terminal: los menús de programas de terminal (como Claude Code) no se "
                              "manejan con clics sino con teclas (Down, Up, Return, números). Usa teclas.")
    hallados, donde = _buscar_texto(texto, ventana)
    if not hallados:
        raise EscritorioError(f"No encontré «{texto}» en {donde}. Revisa con mirar_pantalla.")
    if not 1 <= aparicion <= len(hallados):
        raise EscritorioError(f"Solo hay {len(hallados)} apariciones de «{texto}».")
    m = hallados[aparicion - 1]
    c = _comprobar_objetivo(ventana, m["x"], m["y"])
    resultado = {}

    def accion():
        _raton.ir(m["x"], m["y"])
        _comprobar_objetivo(ventana, m["x"], m["y"])
        _raton.clic(boton, veces)

    efecto = _con_medicion(c, accion)
    return f"Clic en «{m['texto']}» ({m['x']}, {m['y']}) de {donde}. {efecto}"


# ---------------------------------------------------------------- Obsidian
#
# Con el plugin «jacinto-puente» (obsidian-puente/, una instancia por bóveda abierta) se sabe qué pestañas
# hay en cada bóveda, cuál está activa, qué líneas se ven, se lleva una nota a una línea, se sabe en qué
# píxeles de la pantalla quedó cada línea (para dibujar encima) y se edita por el editor (Ctrl+Z deshace).
# Sin el plugin queda lo mínimo: el título de la ventana dice la nota y se edita en disco.

import difflib
import urllib.error
import urllib.parse
import urllib.request

_OBSIDIAN_CONF = Path.home() / ".config/obsidian/obsidian.json"
_SUFIJO_OBSIDIAN = re.compile(r" - Obsidian [\d.]+$")
_PUENTES = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "jacinto-obsidian"
_ALIAS_BOVEDA = {"juverlab": "obsidian-vault", "baul": "obsidian-vault", "negocio": "obsidian-vault",
                 "trabajo": "obsidian-vault", "agencia": "obsidian-vault", "personal": "vault-personal"}
_TEXTO_EXT = {"md", "txt", "canvas", "base", "csv", "json"}
_COLOR_VER, _COLOR_CAMBIO, _COLOR_BORRADO = "#ffcc00", "#22c55e", "#ff3b5c"


def _bovedas_conocidas() -> list[Path]:
    try:
        return [Path(v["path"]) for v in json.loads(_OBSIDIAN_CONF.read_text())["vaults"].values()]
    except (OSError, ValueError, KeyError):
        return []


def _norm_boveda(sel: str) -> str:
    s = _normal(sel).replace(" ", "")
    return _normal(_ALIAS_BOVEDA.get(s, s)).replace(" ", "")


def _puentes() -> list[dict[str, Any]]:
    """Bóvedas con el puente vivo: {boveda, ruta, puerto, token, pid}."""
    vivos = []
    for f in sorted(_PUENTES.glob("*.json")):
        try:
            d = json.loads(f.read_text())
            os.kill(int(d["pid"]), 0)
        except (OSError, ValueError, KeyError):
            continue
        vivos.append(d)
    return vivos


def _llamar(p: dict[str, Any], que: str, args: dict[str, Any] | None = None, timeout: float = 8) -> dict[str, Any]:
    req = urllib.request.Request(f"http://127.0.0.1:{p['puerto']}/{que}", method="POST",
                                 data=json.dumps(args or {}).encode(),
                                 headers={"x-token": p["token"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode())
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise EscritorioError(f"El puente de Obsidian ({p['boveda']}) no respondió: {e}") from e
    if isinstance(d, dict) and d.get("error"):
        raise EscritorioError(d["error"])
    return d


def _ventanas_obsidian() -> list[dict[str, Any]]:
    return [c for c in _hypr_json("clients") if c["class"] == "md.obsidian.Obsidian" and c.get("mapped", True)]


def _boveda_de_titulo(titulo: str, nombres: list[str]) -> tuple[str, str] | None:
    """«<nota> - <bóveda> - Obsidian 1.x» → (bóveda, nota). Los nombres pueden llevar guiones."""
    t = _SUFIJO_OBSIDIAN.sub("", titulo)
    for n in sorted(nombres, key=len, reverse=True):
        if t == n:
            return n, ""
        if t.endswith(f" - {n}"):
            return n, t[: -len(f" - {n}")]
    return None


def _ventana_de_boveda(nombre: str, titulo: str | None = None) -> dict[str, Any] | None:
    obs = _ventanas_obsidian()
    if titulo:
        for c in obs:
            if c["title"] == titulo:
                return c
    nombres = [b.name for b in _bovedas_conocidas()] + [nombre]
    propias = [c for c in obs if (_boveda_de_titulo(c["title"], nombres) or ("",))[0] == nombre]
    return min(propias, key=lambda c: c.get("focusHistoryID", 99)) if propias else None


def _boveda_reciente() -> str | None:
    """La bóveda de la ventana de Obsidian que Juver usó por última vez (aunque ahora esté en otra app)."""
    obs = sorted(_ventanas_obsidian(), key=lambda c: c.get("focusHistoryID", 99))
    nombres = [b.name for b in _bovedas_conocidas()]
    for c in obs:
        r = _boveda_de_titulo(c["title"], nombres)
        if r:
            return r[0]
    return None


def _puente(boveda: str) -> dict[str, Any] | None:
    b = _norm_boveda(boveda)
    for p in _puentes():
        if _norm_boveda(p["boveda"]) == b or Path(p["ruta"]).name == boveda:
            return p
    return None


def _raiz_boveda(boveda: str) -> Path | None:
    b = _norm_boveda(boveda)
    return next((r for r in _bovedas_conocidas() if _norm_boveda(r.name) == b), None)


def _archivos(raiz: Path):
    for q in raiz.rglob("*"):
        if q.is_file() and not ({".obsidian", ".trash", ".git", "node_modules"} & set(q.relative_to(raiz).parts)):
            yield q


def _resolver(nota: str) -> tuple[str, str | None]:
    """→ (bóveda, ruta relativa). nota vacía = la activa de la última ventana de Obsidian usada (ruta None).
    Acepta «juverlab:ruta», «personal:ruta», ruta absoluta, ruta relativa o nombre de la nota."""
    nota = (nota or "").strip()
    if not nota:
        b = _boveda_reciente()
        if not b:
            raise EscritorioError("Obsidian no está abierto.")
        return b, None
    raices = _bovedas_conocidas()
    if ":" in nota and not nota.startswith("/"):
        pre, resto = nota.split(":", 1)
        r = _raiz_boveda(pre)
        if r:
            raices, nota = [r], resto.strip().lstrip("/")
    p = Path(nota).expanduser()
    if p.is_absolute():
        for r in _bovedas_conocidas():
            if p.resolve().is_relative_to(r.resolve()):
                return r.name, p.resolve().relative_to(r.resolve()).as_posix()
        raise EscritorioError(f"{p} no está en ninguna bóveda.")
    for r in raices:
        for cand in (nota, nota + ".md"):
            if (r / cand).is_file():
                return r.name, cand
    if "/" in nota.strip("/"):
        # Una RUTA (con carpetas) que no existe no es «cualquier nota con ese nombre»: antes, pedir
        # TOSTA/Facturas/Estado devolvía la Estado de HIJOS-DEL-MAIZ que estaba abierta. Solo vale un final de ruta exacto.
        fin = "/" + nota.strip("/").removesuffix(".md").lower()
        coinciden = [(r, q) for r in raices for q in _archivos(r)
                     if ("/" + q.relative_to(r).with_suffix("").as_posix().lower()).endswith(fin)]
        if len(coinciden) == 1:
            r, q = coinciden[0]
            return r.name, q.relative_to(r).as_posix()
        if not coinciden:
            raise EscritorioError(f"No existe la nota «{nota}» (ninguna nota con esa ruta). Revisa la ruta o créala con crear_nota.")
        raise EscritorioError(f"«{nota}» coincide con varias: " + ", ".join(f"{r.name}:{q.relative_to(r).as_posix()}" for r, q in coinciden[:6]))
    # por nombre: primero las pestañas abiertas, luego el disco (la más reciente)
    buscado = _normal(Path(nota).stem if Path(nota).suffix in (".md", ".png", ".jpg", ".pdf") else nota)
    for r in raices:
        p_ = _puente(r.name)
        if p_:
            for t in _llamar(p_, "estado").get("pestanas", []):
                if _normal(Path(t["ruta"]).stem) == buscado:
                    return r.name, t["ruta"]
    exactos, parecidos = [], []
    for r in raices:
        for q in _archivos(r):
            n = _normal(q.stem)
            if n == buscado:
                exactos.append((r, q))
            elif buscado and buscado in n:
                parecidos.append((r, q))
    for grupo in (exactos, parecidos):
        if grupo:
            r, q = max(grupo, key=lambda t: (t[1].suffix == ".md", t[1].stat().st_mtime))
            return r.name, q.relative_to(r).as_posix()
    raise EscritorioError(f"No encontré la nota «{nota}».")


def _enfocar(c: dict[str, Any] | None) -> None:
    if c:
        _dispatch(f'hl.dsp.focus({{ window = "address:{c["address"]}" }})')


def _a_pantalla(c: dict[str, Any], ventana: dict[str, Any], caja: dict[str, Any]) -> dict[str, int]:
    """Caja en px CSS de la ventana de Obsidian → coordenadas de pantalla de Hyprland."""
    escala = next((m["scale"] for m in _hypr_json("monitors") if m["id"] == c["monitor"]), 1.0)
    f = float(ventana.get("dpr") or 1) / float(escala or 1)
    offx = max(0.0, (c["size"][0] - ventana["ancho"] * f) / 2)
    offy = max(0.0, c["size"][1] - ventana["alto"] * f)
    return {"x": round(c["at"][0] + offx + caja["x"] * f), "y": round(c["at"][1] + offy + caja["y"] * f),
            "ancho": round(caja["ancho"] * f), "alto": round(caja["alto"] * f)}


def _rango_de(texto: str, que: str, seccion: bool) -> tuple[int, int, str]:
    """Líneas (1-based) donde está `que`: fragmento exacto, o una línea que lo contenga, o la más parecida."""
    lineas = texto.split("\n")
    como = "exacto"
    i = texto.find(que.strip()) if que.strip() else -1
    if i >= 0:
        a = texto.count("\n", 0, i) + 1
        b = a + que.strip().count("\n")
    else:
        q = _normal(que)
        idx = [n for n, l in enumerate(lineas) if q and q in _normal(l)]
        if not idx:   # todas las palabras en la misma línea
            pal = [w for w in q.split() if len(w) > 2]
            idx = [n for n, l in enumerate(lineas) if pal and all(w in _normal(l) for w in pal)]
        if idx:
            # prefiere un encabezado
            n = next((n for n in idx if lineas[n].lstrip().startswith("#")), idx[0])
            a = b = n + 1
            como = "contiene"
        else:
            mejores = difflib.get_close_matches(q, [_normal(l) for l in lineas], n=1, cutoff=0.7) if len(q) >= 15 else []
            if not mejores:
                raise EscritorioError(f"No encontré «{que[:80]}» en la nota. Léela con nota_abierta y copia el texto tal cual.")
            n = [_normal(l) for l in lineas].index(mejores[0])
            a = b = n + 1
            como = "parecido"
    if seccion:
        l = lineas[a - 1].lstrip()
        if l.startswith("#"):
            nivel = len(l) - len(l.lstrip("#"))
            b = len(lineas)
            for n in range(a, len(lineas)):
                t = lineas[n].lstrip()
                if t.startswith("#") and len(t) - len(t.lstrip("#")) <= nivel:
                    b = n
                    break
            while b > a and not lineas[b - 1].strip():
                b -= 1
    return a, b, como


def _dibujar_cajas(c: dict[str, Any], ventana: dict[str, Any], cajas: list[tuple[dict | None, str, str]],
                   segundos: float, puente: dict[str, Any] | None = None) -> int:
    segundos = min(60.0, max(5.0, float(segundos or 15)))   # nunca se queda pegado en la pantalla
    formas = []
    for caja, etiqueta, color in cajas:
        if not caja:
            continue
        r = _a_pantalla(c, ventana, caja)
        pad = 6
        formas.append({"tipo": "rect", "x": r["x"] - pad, "y": r["y"] - pad, "ancho": r["ancho"] + 2 * pad,
                       "alto": max(r["alto"], 18) + 2 * pad, "color": color, "grosor": 4})
        if etiqueta:
            et = etiqueta[:60]
            ancho_et = len(et) * 10 + 24
            derecha = r["x"] + r["ancho"] + pad + 8
            if derecha + ancho_et <= c["at"][0] + c["size"][0] - 8:     # a la derecha del marco, sin tapar texto
                x, y = derecha, r["y"] - pad
            else:                                                       # arriba, si no cabe
                x, y = r["x"] - pad, max(c["at"][1] + 4, r["y"] - pad - 34)
            formas.append({"tipo": "texto", "x": x, "y": y, "texto": et, "tam": 18, "color": color})
    if formas:
        _escena("mostrar", json.dumps({"formas": formas, "segundos": segundos}, ensure_ascii=False))
        if puente:   # la siguiente interacción de Juver en Obsidian (scroll, tecla, clic, cambiar de ventana) lo borra
            try:
                _llamar(puente, "armar", {"segundos": segundos}, timeout=3)
            except EscritorioError:
                pass
    return sum(1 for caja, _, _ in cajas if caja)


def _sin_puente(boveda: str) -> str:
    return (f"El puente de Obsidian no está activo en «{boveda}»: en esa ventana Juver debe activar el plugin "
            "«Jacinto · puente» (Ajustes → Complementos de la comunidad) o recargar Obsidian (Ctrl+P → Reload app without saving).")


def _titulo_viejo() -> tuple[Path, Path]:
    """Sin puente: la nota según el título de la ventana de Obsidian usada más recientemente."""
    obs = sorted(_ventanas_obsidian(), key=lambda c: c.get("focusHistoryID", 99))
    raices = _bovedas_conocidas()
    for c in obs:
        r = _boveda_de_titulo(c["title"], [b.name for b in raices])
        if not r or not r[1]:
            continue
        raiz = next(b for b in raices if b.name == r[0])
        cands = sorted((q for q in _archivos(raiz) if q.stem == r[1] or q.name == r[1]),
                       key=lambda q: q.stat().st_mtime, reverse=True)
        if cands:
            return raiz, cands[0]
    raise EscritorioError("No pude saber qué nota muestra Obsidian.")


@mcp.tool()
def notas_abiertas() -> dict[str, Any]:
    """Qué tiene abierto Juver en Obsidian, en TODAS las bóvedas y ventanas (aunque esté usando otra app):
    por bóveda, su ventana (escritorio, si está a la izquierda/derecha) y sus pestañas con la ruta, cuál está
    activa, cuál se ve, modo, línea del cursor y qué líneas se ven ahora. «la_que_usa» = la nota activa de la
    ventana de Obsidian que usó por última vez: es «la nota que tengo abierta»."""
    salida: dict[str, Any] = {"bovedas": []}
    reciente = _boveda_reciente()
    nombres = [b.name for b in _bovedas_conocidas()]
    for c in sorted(_ventanas_obsidian(), key=lambda c: c.get("focusHistoryID", 99)):
        r = _boveda_de_titulo(c["title"], nombres)
        if not r:
            continue
        mon = next((m for m in _monitores() if m["x"] <= c["at"][0] < m["x"] + m["ancho"]), None)
        lado = ""
        if mon:
            centro = c["at"][0] + c["size"][0] / 2 - mon["x"]
            lado = "izquierda" if centro < mon["ancho"] * 0.4 else "derecha" if centro > mon["ancho"] * 0.6 else "centro"
        b = {"boveda": r[0], "escritorio": c["workspace"]["name"], "lado": lado, "ventana": c["address"],
             "titulo": c["title"]}
        p = _puente(r[0])
        if p:
            est = _llamar(p, "estado")
            b["pestanas"] = [{k: t.get(k) for k in ("ruta", "activa", "visible", "modo", "cursor", "lineas_visibles",
                                                     "lineas", "extension") if t.get(k) is not None}
                             for t in est["pestanas"]]
        else:
            b["pestanas"] = [{"ruta": r[1], "activa": True}]
            b["aviso"] = _sin_puente(r[0])
        if any(x["boveda"] == r[0] for x in salida["bovedas"]):
            continue
        salida["bovedas"].append(b)
        if r[0] == reciente and "la_que_usa" not in salida:
            act = next((t for t in b["pestanas"] if t.get("activa")), None)
            if act:
                salida["la_que_usa"] = f"{r[0]}:{act['ruta']}"
    if not salida["bovedas"]:
        raise EscritorioError("Obsidian no está abierto.")
    return salida


@mcp.tool()
def nota_abierta(nota: str = "", desde_linea: int = 0, hasta_linea: int = 0, numerar: bool = False,
                 max_caracteres: int = 60000) -> dict[str, Any]:
    """Lee una nota de Obsidian (lo que dice el editor, incluso sin guardar). nota vacía = la que Juver tiene
    abierta (la activa de la última ventana de Obsidian que usó). Si no, «juverlab:ruta», «personal:ruta», ruta o
    nombre de una nota (abierta o no). desde_linea/hasta_linea: solo ese tramo. numerar: antepone «N│ » a cada
    línea (para ubicar; para editar copia el texto SIN ese prefijo). Si es una imagen o PDF devuelve solo su ruta:
    léela con leer_imagen / leer_archivo."""
    boveda, rel = _resolver(nota)
    p = _puente(boveda)
    raiz = _raiz_boveda(boveda) or Path()
    if p:
        if rel is None:
            est = _llamar(p, "estado")
            act = next((t for t in est["pestanas"] if t["activa"]), None)
            if not act:
                raise EscritorioError(f"No hay ninguna nota activa en {boveda}.")
            rel = act["ruta"]
        ext = Path(rel).suffix.lstrip(".").lower()
        if ext not in _TEXTO_EXT:
            return {"boveda": boveda, "ruta": str(raiz / rel), "relativa": rel, "tipo": ext,
                    "nota": "No es texto: para leer o transcribir una imagen usa leer_imagen(ruta); un PDF, leer_archivo."}
        texto = _llamar(p, "leer", {"ruta": rel})["texto"]
    else:
        if rel is None:
            raiz, archivo = _titulo_viejo()
            rel = archivo.relative_to(raiz).as_posix()
        ext = Path(rel).suffix.lstrip(".").lower()
        if ext not in _TEXTO_EXT:
            return {"boveda": boveda, "ruta": str(raiz / rel), "relativa": rel, "tipo": ext,
                    "nota": "No es texto: para leer o transcribir una imagen usa leer_imagen(ruta); un PDF, leer_archivo."}
        texto = (raiz / rel).read_text(errors="replace")
    lineas = texto.split("\n")
    a = max(1, desde_linea or 1)
    b = min(len(lineas), hasta_linea or len(lineas))
    tramo = lineas[a - 1:b]
    contenido = "\n".join(f"{n}│ {l}" for n, l in enumerate(tramo, a)) if numerar else "\n".join(tramo)
    return {"boveda": boveda, "ruta": str(raiz / rel), "relativa": rel, "lineas": len(lineas),
            "tramo": [a, b], "recortada": len(contenido) > max_caracteres, "contenido": contenido[:max_caracteres],
            **({} if p else {"aviso": _sin_puente(boveda)})}


@mcp.tool()
def ir_a_obsidian(boveda: str = "") -> str:
    """Lleva a Juver a su Obsidian: enfoca la ventana de esa bóveda (cambia de escritorio si hace falta) y, si no
    está abierta, la abre. boveda: "juverlab" (= «el baúl», obsidian-vault), "personal" (vault-personal) o vacío
    (la última que usó)."""
    nombre = (_raiz_boveda(boveda).name if boveda and _raiz_boveda(boveda) else boveda) or _boveda_reciente() or ""
    if not nombre:
        raise EscritorioError("Obsidian no está abierto; dime qué bóveda abro.")
    c = _ventana_de_boveda(nombre)
    if c is None:
        subprocess.Popen(["xdg-open", f"obsidian://open?vault={urllib.parse.quote(nombre)}"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(40):
            time.sleep(0.25)
            c = _ventana_de_boveda(nombre)
            if c:
                break
        if c is None:
            return f"Pedí abrir la bóveda {nombre}, pero su ventana no apareció aún."
    _enfocar(c)
    return f"En pantalla: Obsidian, bóveda {nombre} (escritorio {c['workspace']['name']}), nota «{_SUFIJO_OBSIDIAN.sub('', c['title'])}»."


@mcp.tool()
def mostrar_en_nota(que: str = "", nota: str = "", desde_linea: int = 0, hasta_linea: int = 0,
                    seccion: bool = False, etiqueta: str = "", segundos: float = 15.0) -> str:
    """Pone en la pantalla de Juver una parte de una nota y la SEÑALA dibujando un marco encima. Hace todo en una
    llamada: enfoca la ventana de esa bóveda (cambia de escritorio), abre la nota (en su pestaña si ya estaba, o en
    una nueva), la desplaza para centrar esa parte y la marca.
    que: lo que hay que mostrar: el texto tal cual de la nota (una o varias líneas copiadas de nota_abierta), o un
    encabezado o palabras que estén en UNA línea («Preguntas para Lilian»). O bien desde_linea/hasta_linea.
    seccion=true: si `que` es un encabezado, marca la sección entera (hasta el siguiente encabezado del mismo nivel).
    nota: vacía = la que tiene abierta; si no, «juverlab:ruta», ruta o nombre. Sin `que` ni líneas solo la abre.
    etiqueta: texto corto junto al marco. segundos: cuánto se queda el marco (5 a 60). Se borra antes si Juver
    hace scroll, pulsa una tecla, hace clic o cambia de ventana."""
    boveda, rel = _resolver(nota)
    p = _puente(boveda)
    if not p:
        raise EscritorioError(_sin_puente(boveda))
    if rel is None:
        act = next((t for t in _llamar(p, "estado")["pestanas"] if t["activa"]), None)
        if not act:
            raise EscritorioError(f"No hay ninguna nota activa en {boveda}.")
        rel = act["ruta"]
    _enfocar(_ventana_de_boveda(p["boveda"]))
    a = b = 0
    como = ""
    if que.strip() and Path(rel).suffix == ".md":
        a, b, como = _rango_de(_llamar(p, "leer", {"ruta": rel})["texto"], que, seccion)
    elif desde_linea:
        a, b = desde_linea, max(desde_linea, hasta_linea or desde_linea)
    r = _llamar(p, "mostrar", {"ruta": rel, "desde": a or None, "hasta": b or None}, timeout=12)
    if not a:
        return f"Abrí {boveda}:{rel} en pantalla."
    c = _ventana_de_boveda(p["boveda"], r["ventana"]["titulo"])
    if c is None:
        return f"Llevé {boveda}:{rel} a las líneas {a}–{b}, pero no encontré su ventana para señalarla."
    time.sleep(0.15)
    n = _dibujar_cajas(c, r["ventana"], [(k, etiqueta, _COLOR_VER) for k in r.get("cajas", [])], segundos, p)
    aviso = {"contiene": " (encontré la línea que lo contiene)", "parecido": " (no estaba tal cual: marqué la línea más parecida; confírmalo)"}.get(como, "")
    recorte = " La parte es más alta que la pantalla: se ve y marca el inicio." if any(k and k.get("recortada") for k in r.get("cajas", [])) else ""
    return (f"En pantalla {boveda}:{rel}, líneas {a}–{b}{aviso}; " + ("señalado con un marco." if n else "no pude calcular dónde quedó para marcarlo.") + recorte)


@mcp.tool()
def editar_nota(cambios: list[dict[str, Any]], nota: str = "", mostrar: bool = True, segundos: float = 20.0) -> str:
    """Cambio QUIRÚRGICO en una nota de Obsidian: toca solo los fragmentos indicados y nada más (ni formato, ni
    otras secciones). Si la nota está abierta se hace en su editor (Juver lo deshace con Ctrl+Z).
    cambios: lista de
      {"buscar": "texto exacto actual", "reemplazar": "texto nuevo"}   (reemplazar "" = borrar ese fragmento)
      {"despues_de": "texto exacto actual", "insertar": "texto nuevo"}  (insertar justo después; incluye el \\n)
      {"al_final": true, "insertar": "texto nuevo"}
    Cada «buscar»/«despues_de» debe aparecer UNA sola vez: cópialo tal cual de nota_abierta (sin el «N│ »), y
    alárgalo si se repite. Usa el fragmento más pequeño que haga el cambio.
    nota: vacía = la que tiene abierta; si no, «juverlab:ruta», ruta o nombre.
    mostrar: pone la nota en pantalla en lo que cambió y marca cada cambio con un marco verde numerado."""
    if not cambios:
        raise EscritorioError("cambios vacío.")
    ops = []
    for i, cb in enumerate(cambios, 1):
        if not isinstance(cb, dict):
            raise EscritorioError(f"cambio {i}: debe ser un objeto.")
        if cb.get("al_final"):
            ops.append({"al_final": True, "reemplazar": cb.get("insertar", cb.get("reemplazar", ""))})
        elif "despues_de" in cb:
            ops.append({"despues_de": cb["despues_de"], "reemplazar": cb.get("insertar", cb.get("reemplazar", ""))})
        elif cb.get("buscar"):
            ops.append({"buscar": cb["buscar"], "reemplazar": cb.get("reemplazar", "")})
        else:
            raise EscritorioError(f"cambio {i}: falta buscar, despues_de o al_final.")
    boveda, rel = _resolver(nota)
    p = _puente(boveda)
    if not p:
        # sin puente: en disco, con la misma regla de fragmentos únicos y respaldo
        raiz = _raiz_boveda(boveda)
        if rel is None:
            raiz, archivo = _titulo_viejo()
        else:
            archivo = raiz / rel
        texto = archivo.read_text()
        nuevo = texto
        for i, o in enumerate(ops, 1):
            if o.get("al_final"):
                nuevo = nuevo + ("" if nuevo.endswith("\n") else "\n") + o["reemplazar"]
                continue
            ancla = o.get("buscar") or o.get("despues_de")
            k = nuevo.count(ancla)
            if k != 1:
                raise EscritorioError(f"cambio {i}: el texto aparece {k} veces (debe ser 1).")
            nuevo = nuevo.replace(ancla, o["reemplazar"] if "buscar" in o else ancla + o["reemplazar"], 1)
        respaldos = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "escritorio-mcp/respaldos"
        respaldos.mkdir(parents=True, exist_ok=True)
        (respaldos / f"{time.strftime('%Y%m%d-%H%M%S')}-{archivo.name}").write_text(texto)
        tmp = archivo.with_name(f".{archivo.name}.escritorio-mcp.tmp")
        tmp.write_text(nuevo)
        os.replace(tmp, archivo)
        return f"Editada {archivo.name} en disco ({len(ops)} cambio(s)); no pude señalarlo: {_sin_puente(boveda)}"
    if rel is None:
        act = next((t for t in _llamar(p, "estado")["pestanas"] if t["activa"]), None)
        if not act:
            raise EscritorioError(f"No hay ninguna nota activa en {boveda}.")
        rel = act["ruta"]
    r = _llamar(p, "editar", {"ruta": rel, "cambios": ops}, timeout=12)
    hechos = r["cambios"]
    resumen = "; ".join(f"{h['cambio']}: línea {h['desde']}" + (f"–{h['hasta']}" if h["hasta"] != h["desde"] else "")
                        + (" (borrado)" if h["borrado"] else "") for h in hechos)
    texto = (f"Hecho en {boveda}:{rel}{' (en el editor: Ctrl+Z lo deshace)' if r['en_editor'] else ''}. "
             f"{len(hechos)} cambio(s): {resumen}.")
    if not mostrar:
        return texto
    try:
        _enfocar(_ventana_de_boveda(p["boveda"]))
        primero = min(hechos, key=lambda h: h["desde"])
        ultimo = max(hechos, key=lambda h: h["hasta"])
        m = _llamar(p, "mostrar", {"ruta": rel, "desde": primero["desde"], "hasta": ultimo["hasta"]}, timeout=12)
        cajas = _llamar(p, "rangos", {"ruta": rel, "rangos": [[h["desde"], h["hasta"]] for h in hechos]})
        c = _ventana_de_boveda(p["boveda"], cajas["ventana"]["titulo"]) or _ventana_de_boveda(p["boveda"])
        time.sleep(0.15)
        n = _dibujar_cajas(c, cajas["ventana"], [
            (k, (f"{h['cambio']} · borrado" if h["borrado"] else (str(h["cambio"]) if len(hechos) > 1 else "cambio")),
             _COLOR_BORRADO if h["borrado"] else _COLOR_CAMBIO)
            for k, h in zip(cajas["cajas"], hechos)], segundos, p) if c else 0
        fuera = len(hechos) - n
        texto += " Lo puse en pantalla y marqué los cambios en verde." if n else " Lo puse en pantalla, pero no pude marcarlo."
        if n and fuera:
            texto += f" {fuera} cambio(s) quedan fuera de la vista (más abajo/arriba)."
        del m
    except EscritorioError as e:
        texto += f" (No pude mostrarlo: {e})"
    return texto


# ---------------------------------------------------------------- dibujo

_TIPOS = {"flecha", "rect", "circulo", "trazo", "texto", "foco"}


def _qs_ipc(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["qs", "-c", "dibujo", "ipc", "call", "escena", *args],
                          capture_output=True, text=True, timeout=5)


def _escena(*args: str) -> None:
    salida = _qs_ipc(*args)
    if salida.returncode != 0 or "No running instances" in salida.stderr:
        if not shutil.which("qs"):
            raise EscritorioError("Quickshell (qs) no está instalado.")
        subprocess.Popen(["qs", "-c", "dibujo", "-d"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(20):
            time.sleep(0.25)
            salida = _qs_ipc(*args)
            if salida.returncode == 0 and "No running instances" not in salida.stderr:
                break
        else:
            raise EscritorioError(f"La capa de dibujo no responde: {salida.stderr.strip()}")
    if salida.stdout.strip().startswith("error"):
        raise EscritorioError(salida.stdout.strip())


@mcp.tool()
def dibujar(formas: list[dict[str, Any]], segundos: float = 8.0) -> str:
    """Dibuja encima de la pantalla para señalarle algo al usuario. No bloquea el
    ratón ni el teclado. Reemplaza lo que hubiera dibujado antes.

    Coordenadas de pantalla (las de `ventanas`/`ver_pantalla`). Tipos:
      {"tipo": "flecha", "desde": [x, y], "hasta": [x, y]}
      {"tipo": "rect", "x": .., "y": .., "ancho": .., "alto": ..}
      {"tipo": "circulo", "x": cx, "y": cy, "r": radio}
      {"tipo": "trazo", "puntos": [[x, y], [x, y], ...]}     (subrayar, tachar, unir)
      {"tipo": "texto", "x": .., "y": .., "texto": "...", "tam": 22}   (etiqueta con fondo)
      {"tipo": "foco", "x": .., "y": .., "ancho": .., "alto": ..}  (oscurece todo menos eso)
    Opcionales en todas: "color" (CSS, por defecto rojo "#ff3b5c"), "grosor" (px, 5).

    segundos: cuánto se queda; 0 = hasta `limpiar_dibujo`.
    """
    if not formas:
        raise EscritorioError("formas vacío.")
    if len(formas) > 60:
        raise EscritorioError("Máximo 60 formas.")
    for i, f in enumerate(formas):
        if f.get("tipo") not in _TIPOS:
            raise EscritorioError(f"forma {i}: tipo debe ser uno de {sorted(_TIPOS)}.")
    if not 0 <= segundos <= 600:
        raise EscritorioError("segundos va de 0 a 600.")
    _escena("mostrar", json.dumps({"formas": formas, "segundos": segundos}, ensure_ascii=False))
    duracion = "hasta limpiar_dibujo" if segundos == 0 else f"{segundos:g} s"
    return f"Dibujadas {len(formas)} formas ({duracion})."


@mcp.tool()
def limpiar_dibujo() -> str:
    """Borra lo que esté dibujado sobre la pantalla."""
    _escena("limpiar")
    return "Pantalla limpia."


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
