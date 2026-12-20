/* Jacinto · puente — servidor HTTP local (127.0.0.1, con token) dentro de Obsidian.
 *
 * Una instancia por bóveda abierta. Se anuncia en $XDG_RUNTIME_DIR/jacinto-obsidian/<id>.json
 * ({boveda, ruta, puerto, token, pid}) y el MCP del escritorio (~/Herramientas/escritorio_mcp) la usa para:
 *   POST /estado   pestañas abiertas (todas las ventanas), cuál está activa, cursor y líneas visibles
 *   POST /leer     contenido de una nota (el del editor si está abierta: incluye lo no guardado)
 *   POST /mostrar  abre la nota (pestaña existente o nueva), centra un rango de líneas y devuelve dónde quedó
 *   POST /rangos   dónde se ven (px CSS de su ventana) varios rangos de líneas de una nota ya mostrada
 *   POST /editar   cambios exactos {buscar, reemplazar}: en el editor (Ctrl+Z los deshace) o en disco
 * Las líneas son 1-based en toda la API.
 */
const obsidian = require("obsidian");
const http = require("http");
const fs = require("fs");
const path = require("path");
const os = require("os");
const crypto = require("crypto");

const esperar = (ms) => new Promise((r) => setTimeout(r, ms));

class Puente extends obsidian.Plugin {
  async onload() {
    this.token = crypto.randomBytes(18).toString("hex");
    this.dir = path.join(process.env.XDG_RUNTIME_DIR || `/run/user/${os.userInfo().uid}`, "jacinto-obsidian");
    this.server = http.createServer((req, res) => this.atender(req, res));
    this.server.listen(0, "127.0.0.1", () => this.anunciar());
    // Si otra ventana (o un reinicio del runtime) borró el anuncio, lo rehace.
    this.registerInterval(window.setInterval(() => { if (!fs.existsSync(this.archivo || "")) this.anunciar(); }, 15000));
    // Marcas de Jacinto: se borran en cuanto Juver interactúa (scroll, tecla, clic o deja la ventana).
    this.armada = 0; this.gracia = 0;
    this.escuchar(window);
    this.registerEvent(this.app.workspace.on("window-open", (_w, win) => this.escuchar(win)));
  }

  escuchar(win) {
    const quitar = () => this.quitarMarcas();
    for (const ev of ["wheel", "keydown", "pointerdown"]) this.registerDomEvent(win, ev, quitar, { capture: true, passive: true });
    this.registerDomEvent(win, "blur", quitar);
  }

  quitarMarcas() {
    const ahora = Date.now();
    if (!this.armada || ahora < this.gracia) return;
    this.armada = 0;
    if (ahora > this.hasta) return;   // ya se borró sola
    require("child_process").execFile("qs", ["-c", "dibujo", "ipc", "call", "escena", "limpiar"], () => {});
  }

  onunload() {
    try { this.server && this.server.close(); } catch (e) {}
    try { this.archivo && fs.unlinkSync(this.archivo); } catch (e) {}
  }

  base() { return this.app.vault.adapter.basePath || this.app.vault.adapter.getBasePath?.() || ""; }

  anunciar() {
    if (!this.server || !this.server.address()) return;
    fs.mkdirSync(this.dir, { recursive: true, mode: 0o700 });
    const id = crypto.createHash("sha1").update(this.base()).digest("hex").slice(0, 12);
    this.archivo = path.join(this.dir, `${id}.json`);
    const datos = { boveda: this.app.vault.getName(), ruta: this.base(), puerto: this.server.address().port,
                    token: this.token, pid: process.pid, version: this.manifest.version };
    fs.writeFileSync(this.archivo, JSON.stringify(datos), { mode: 0o600 });
  }

  atender(req, res) {
    const responder = (codigo, obj) => {
      res.writeHead(codigo, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify(obj));
    };
    if (req.headers["x-token"] !== this.token) return responder(403, { error: "token" });
    let cuerpo = "";
    req.on("data", (c) => { cuerpo += c; if (cuerpo.length > 8e6) req.destroy(); });
    req.on("end", async () => {
      let args = {};
      try { args = cuerpo ? JSON.parse(cuerpo) : {}; } catch (e) { return responder(400, { error: "JSON inválido" }); }
      const rutas = { "/armar": this.armar, "/estado": this.estado, "/leer": this.leer, "/mostrar": this.mostrar, "/rangos": this.rangos, "/editar": this.editar };
      const fn = rutas[req.url.split("?")[0]];
      if (!fn) return responder(404, { error: "no existe" });
      try { responder(200, await fn.call(this, args)); }
      catch (e) { responder(200, { error: String(e && e.message || e) }); }
    });
  }

  // ------------------------------------------------------------------ utilidades

  archivoDe(ruta) {
    const f = this.app.vault.getAbstractFileByPath(obsidian.normalizePath(ruta || ""));
    if (!f || !(f instanceof obsidian.TFile)) throw new Error(`No existe «${ruta}» en la bóveda ${this.app.vault.getName()}.`);
    return f;
  }

  hojas() {
    const salida = [];
    this.app.workspace.iterateAllLeaves((leaf) => { if (leaf.view && leaf.view.file) salida.push(leaf); });
    return salida;
  }

  visible(leaf) {
    const el = leaf.view.containerEl;
    return !!(el && el.isShown && el.isShown()) && el.getBoundingClientRect().width > 0;
  }

  ventana(leaf) {
    const w = leaf.view.containerEl.win || window;
    return { titulo: w.document.title, enfocada: w.document.hasFocus(), dpr: w.devicePixelRatio,
             ancho: w.innerWidth, alto: w.innerHeight, principal: w === window };
  }

  cm(leaf) {
    const v = leaf.view;
    if (!(v instanceof obsidian.MarkdownView) || v.getMode() !== "source") return null;
    return v.editor && v.editor.cm ? v.editor.cm : null;
  }

  lineasVisibles(leaf) {
    const v = leaf.view, cm = this.cm(leaf);
    if (cm) {
      const r = cm.scrollDOM.getBoundingClientRect();
      const a = cm.posAtCoords({ x: r.left + 40, y: r.top + 4 }, false);
      const b = cm.posAtCoords({ x: r.left + 40, y: r.bottom - 4 }, false);
      return [cm.state.doc.lineAt(a).number, cm.state.doc.lineAt(b).number];
    }
    if (v instanceof obsidian.MarkdownView && v.getMode() === "preview") {
      const secs = this.secciones(leaf), r = v.previewMode.containerEl.getBoundingClientRect();
      const vis = secs.filter((s) => { const q = s.el.getBoundingClientRect(); return q.height > 0 && q.bottom > r.top && q.top < r.bottom; });
      if (vis.length) return [vis[0].lineStart + 1, vis[vis.length - 1].lineEnd + 1];
    }
    return null;
  }

  secciones(leaf) {
    const pm = leaf.view.previewMode;
    return (pm && pm.renderer && pm.renderer.sections || []).filter((s) => s.el && s.el.isConnected);
  }

  info(leaf, activa) {
    const v = leaf.view, f = v.file;
    const d = { id: leaf.id, ruta: f.path, nombre: f.basename, extension: f.extension, tipo: v.getViewType(),
                activa: leaf === activa, visible: this.visible(leaf), ventana: this.ventana(leaf) };
    if (v instanceof obsidian.MarkdownView) {
      d.modo = v.getMode() === "preview" ? "lectura" : "edicion";
      if (v.editor) { const c = v.editor.getCursor(); d.cursor = c.line + 1; d.lineas = v.editor.lineCount(); }
      d.lineas_visibles = d.visible ? this.lineasVisibles(leaf) : null;
      const sel = v.editor && v.editor.getSelection();
      if (sel) d.seleccion = sel.slice(0, 2000);
    }
    return d;
  }

  activa() {
    const ws = this.app.workspace;
    return ws.getActiveViewOfType(obsidian.View) ? ws.activeLeaf : ws.getMostRecentLeaf();
  }

  // ------------------------------------------------------------------ API

  // Jacinto acaba de dibujar sobre una nota: la siguiente interacción de Juver lo borra.
  async armar({ segundos }) {
    const ahora = Date.now();
    this.armada = 1; this.gracia = ahora + 700; this.hasta = ahora + (Number(segundos) || 15) * 1000;
    return { ok: true };
  }

  async estado() {
    const act = this.activa();
    return { boveda: this.app.vault.getName(), ruta: this.base(), enfocada: document.hasFocus(),
             pestanas: this.hojas().map((l) => this.info(l, act)) };
  }

  async leer({ ruta }) {
    const f = ruta ? this.archivoDe(ruta) : (this.activa() && this.activa().view.file);
    if (!f) throw new Error("No hay ninguna nota activa.");
    const leaf = this.hojas().find((l) => l.view.file === f && l.view instanceof obsidian.MarkdownView);
    const texto = leaf && leaf.view.editor ? leaf.view.editor.getValue() : await this.app.vault.cachedRead(f);
    return { ruta: f.path, extension: f.extension, texto };
  }

  async abrir(f, nuevaPestana) {
    const ws = this.app.workspace;
    let leaf = this.hojas().find((l) => l.view.file === f && this.visible(l)) || this.hojas().find((l) => l.view.file === f);
    if (!leaf) { leaf = ws.getLeaf(nuevaPestana === false ? false : "tab"); await leaf.openFile(f); }
    ws.setActiveLeaf(leaf, { focus: true });
    await ws.revealLeaf?.(leaf);
    return leaf;
  }

  async mostrar({ ruta, desde, hasta, nueva_pestana, editar_si_lectura }) {
    const f = ruta ? this.archivoDe(ruta) : (this.activa() && this.activa().view.file);
    if (!f) throw new Error("No hay ninguna nota activa.");
    const leaf = await this.abrir(f, nueva_pestana);
    const v = leaf.view;
    if (desde && v instanceof obsidian.MarkdownView) {
      if (v.getMode() === "preview" && editar_si_lectura !== false) {
        await leaf.setViewState({ ...leaf.getViewState(), state: { ...leaf.getViewState().state, mode: "source" } });
      }
      const n = v.editor.lineCount();
      const a = Math.max(0, Math.min(n - 1, desde - 1)), b = Math.max(a, Math.min(n - 1, (hasta || desde) - 1));
      if (v.getMode() === "source") {
        v.editor.setCursor({ line: a, ch: 0 });
        const cm = this.cm(leaf);
        if (cm) {
          // centra el rango (o su inicio si no cabe)
          const EV = cm.constructor;
          const doc = cm.state.doc, pa = doc.line(a + 1).from, pb = doc.line(b + 1).to;
          const alto = cm.scrollDOM.clientHeight;
          const cabe = (cm.lineBlockAt(pb).bottom - cm.lineBlockAt(pa).top) < alto * 0.8;
          cm.dispatch({ effects: EV.scrollIntoView(cabe ? pa : pa, { y: cabe ? "center" : "start", yMargin: 60 }) });
        } else {
          v.editor.scrollIntoView({ from: { line: a, ch: 0 }, to: { line: b, ch: 0 } }, true);
        }
      } else {
        v.previewMode.applyScroll(a);
      }
      await esperar(350);
      return { ruta: f.path, ...this.info(leaf, leaf), cajas: await this.rangos({ ruta: f.path, rangos: [[a + 1, b + 1]] }).then((r) => r.cajas) };
    }
    await esperar(200);
    return { ruta: f.path, ...this.info(leaf, leaf), cajas: [] };
  }

  // Cajas (px CSS relativos a la ventana de Obsidian) de cada rango de líneas, recortadas a lo visible.
  async rangos({ ruta, rangos }) {
    const f = this.archivoDe(ruta);
    const leaf = this.hojas().find((l) => l.view.file === f && this.visible(l));
    if (!leaf) throw new Error("La nota no está visible.");
    const cm = this.cm(leaf);
    const cajas = [];
    if (cm) {
      const doc = cm.state.doc, marco = cm.scrollDOM.getBoundingClientRect(), cont = cm.contentDOM.getBoundingClientRect();
      for (const [d, h] of rangos) {
        const a = Math.max(1, Math.min(doc.lines, d)), b = Math.max(a, Math.min(doc.lines, h || d));
        let top = Infinity, bottom = -Infinity, left = Infinity, right = -Infinity;
        for (let n = a; n <= b; n++) {
          const ln = doc.line(n);
          const p = cm.coordsAtPos(ln.from, 1), q = cm.coordsAtPos(ln.to, -1);
          if (!p && !q) continue;
          for (const c of [p, q]) if (c) { top = Math.min(top, c.top); bottom = Math.max(bottom, c.bottom); left = Math.min(left, c.left); right = Math.max(right, c.right); }
          // widgets (tablas, callouts) que se dibujan en otra caja
          const blk = cm.lineBlockAt(ln.from), y0 = blk.top + cm.documentTop, y1 = blk.bottom + cm.documentTop;
          top = Math.min(top, y0); bottom = Math.max(bottom, y1);
        }
        if (!isFinite(top)) { cajas.push(null); continue; }
        left = Math.min(left, cont.left); right = Math.max(right, Math.min(cont.right, Math.max(right, left + 200)));
        const t = Math.max(top, marco.top), btm = Math.min(bottom, marco.bottom);
        cajas.push(btm <= t ? null : { x: left, y: t, ancho: right - left, alto: btm - t, recortada: t > top || btm < bottom, lineas: [a, b] });
      }
    } else if (leaf.view instanceof obsidian.MarkdownView) {
      const secs = this.secciones(leaf), marco = leaf.view.previewMode.containerEl.getBoundingClientRect();
      for (const [d, h] of rangos) {
        const a = d - 1, b = (h || d) - 1;
        const els = secs.filter((s) => s.lineEnd >= a && s.lineStart <= b).map((s) => s.el.getBoundingClientRect()).filter((r) => r.height > 0);
        if (!els.length) { cajas.push(null); continue; }
        const top = Math.max(marco.top, Math.min(...els.map((r) => r.top))), bottom = Math.min(marco.bottom, Math.max(...els.map((r) => r.bottom)));
        const left = Math.min(...els.map((r) => r.left)), right = Math.max(...els.map((r) => r.right));
        cajas.push(bottom <= top ? null : { x: left, y: top, ancho: right - left, alto: bottom - top, aproximada: true, lineas: [d, h || d] });
      }
    } else throw new Error("Esa pestaña no muestra texto.");
    return { ruta, ventana: this.ventana(leaf), cajas };
  }

  // Cambios exactos. Cada `buscar` debe aparecer UNA vez en el texto original; no pueden solaparse.
  async editar({ ruta, cambios }) {
    if (!Array.isArray(cambios) || !cambios.length) throw new Error("cambios vacío.");
    const f = ruta ? this.archivoDe(ruta) : (this.activa() && this.activa().view.file);
    if (!f) throw new Error("No hay ninguna nota activa.");
    if (f.extension !== "md") throw new Error(`${f.name} no es una nota de texto.`);
    const leaf = this.hojas().find((l) => l.view.file === f && l.view instanceof obsidian.MarkdownView && l.view.editor);
    const texto = leaf ? leaf.view.editor.getValue() : await this.app.vault.read(f);
    const ops = cambios.map((c, i) => {
      const buscar = c.buscar ?? "", nuevo = c.reemplazar ?? "";
      if (c.al_final) return { i, desde: texto.length, hasta: texto.length, nuevo: (texto.endsWith("\n") ? "" : "\n") + nuevo };
      if (c.despues_de !== undefined) {
        const k = contar(texto, c.despues_de);
        if (k !== 1) throw new Error(`cambio ${i + 1}: el ancla aparece ${k} veces (debe ser 1): «${c.despues_de.slice(0, 80)}»`);
        const p = texto.indexOf(c.despues_de) + c.despues_de.length;
        return { i, desde: p, hasta: p, nuevo };
      }
      if (!buscar) throw new Error(`cambio ${i + 1}: buscar vacío (usa despues_de o al_final para insertar).`);
      const k = contar(texto, buscar);
      if (k !== 1) throw new Error(`cambio ${i + 1}: el texto aparece ${k} veces (debe ser 1; cópialo tal cual y más largo): «${buscar.slice(0, 80)}»`);
      const p = texto.indexOf(buscar);
      return { i, desde: p, hasta: p + buscar.length, nuevo };
    }).sort((a, b) => a.desde - b.desde);
    for (let k = 1; k < ops.length; k++) if (ops[k].desde < ops[k - 1].hasta) throw new Error("Dos cambios se solapan: júntalos en uno.");
    // texto resultante y dónde queda cada cambio
    let res = "", cursor = 0;
    const lugares = [];
    for (const o of ops) {
      res += texto.slice(cursor, o.desde);
      const ini = res.length;
      res += o.nuevo;
      lugares.push({ i: o.i, ini, fin: res.length, antes: texto.slice(o.desde, o.hasta) });
      cursor = o.hasta;
    }
    res += texto.slice(cursor);
    if (leaf) {
      const ed = leaf.view.editor;
      ed.transaction({ changes: ops.map((o) => ({ from: ed.offsetToPos(o.desde), to: ed.offsetToPos(o.hasta), text: o.nuevo })) });
      await leaf.view.save?.();
    } else {
      await this.app.vault.process(f, (actual) => { if (actual !== texto) throw new Error("La nota cambió mientras tanto; vuelve a intentarlo."); return res; });
    }
    const linea = (off) => res.slice(0, off).split("\n").length;
    const resultado = lugares.sort((a, b) => a.i - b.i).map((l) => {
      const borrado = l.fin === l.ini;
      return { cambio: l.i + 1, desde: linea(l.ini), hasta: borrado ? linea(l.ini) : linea(Math.max(l.ini, l.fin - 1)), borrado, antes: l.antes.slice(0, 300), despues: res.slice(l.ini, l.fin).slice(0, 300) };
    });
    return { ruta: f.path, en_editor: !!leaf, caracteres: [texto.length, res.length], cambios: resultado };
  }
}

function contar(t, s) { if (!s) return 0; let n = 0, i = 0; while ((i = t.indexOf(s, i)) !== -1) { n++; i += s.length; } return n; }

module.exports = Puente;
