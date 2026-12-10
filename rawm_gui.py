#!/usr/bin/env python3
"""RAWM Hub para Linux - interface GTK4/libadwaita sobre o rawm.py."""
import copy
import json
import os
import queue
import select
import shlex
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Gdk  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rawm as R  # noqa: E402
import keytables as K  # noqa: E402

APP_ID = "io.github.gustavtperes.RawmHub"
DEBUG = "--debug" in sys.argv


def log(*a):
    if DEBUG:
        print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


# =====================================================================  backend
class Conn:
    """Um hidraw aberto. Para receptor, o mouse fica no canal 0."""

    def __init__(self, path, pid):
        self.path, self.pid = path, pid
        self.model = R.model_for(pid) or {}
        self.is_rx = bool(self.model.get("receiver"))
        self.link = R.Link(path, DEBUG)
        self.info = {}           # ch -> dict (None = receptor/cabo direto, 0 = mouse via receptor)
        self.cfg = {}            # ch -> {perfil: [mensagens cruas]}
        self.cfg_prof = {}       # ch -> perfil sendo recebido
        self.last_rx = {}        # ch -> momento da ultima mensagem
        self.last_q = {}         # ch -> momento do ultimo query
        self.pending = {}        # ch -> query sem resposta (momento do envio)


class Backend(threading.Thread):
    """Dono de todos os hidraw. A interface fala com ele por fila; ele responde por GLib.idle_add."""

    def __init__(self, post):
        super().__init__(daemon=True)
        self.post = post
        self.q = queue.Queue()
        self.conns = {}
        self.last_scan = 0

    # ---- chamado pela interface (qualquer thread)
    def call(self, fn, *a):
        self.q.put((fn, a))

    # ---- laco
    def run(self):
        while True:
            now = time.monotonic()
            if now - self.last_scan > 1.5:
                self.last_scan = now
                self.scan()
            self.keepalive(now)
            fds = {c.link.fd: c for c in self.conns.values()}
            try:
                ready = select.select(list(fds), [], [], 0.05)[0] if fds else []
            except (OSError, ValueError):
                ready = []
                time.sleep(0.05)
            for fd in ready:
                c = fds[fd]
                try:
                    pkt = os.read(fd, R.PKT_SIZE)
                except OSError:
                    self.drop(c)
                    continue
                for ch, cmd, body in c.link.feed(pkt):
                    self.handle(c, ch, cmd, body)
            while True:
                try:
                    fn, a = self.q.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn(*a)
                except OSError as e:
                    self.post("toast", f"Erro de comunicação: {e}")
                except Exception as e:  # noqa: BLE001 - erro de programa vira aviso, nao derruba a thread
                    self.post("toast", f"Erro: {e!r}")

    def scan(self):
        found = dict(R.list_hidraw())
        for path in list(self.conns):
            if path not in found:
                self.drop(self.conns[path])
        for path, pid in found.items():
            if path in self.conns:
                continue
            try:
                c = Conn(path, pid)
            except (OSError, SystemExit) as e:
                self.post("toast", f"Sem acesso a {path}: {e}")
                continue
            self.conns[path] = c
            log("aberto", path, hex(pid), "receptor" if c.is_rx else "mouse")
            self.query(c, None)
        self.publish()

    def drop(self, c):
        log("fechado", c.path)
        self.conns.pop(c.path, None)
        try:
            c.link.close()
        except OSError:
            pass
        self.publish()

    def keepalive(self, now):
        for c in list(self.conns.values()):
            for ch, t in list(c.pending.items()):
                if now - t > 2.5:                       # sem resposta: mouse dormindo/fora
                    del c.pending[ch]
                    if ch in c.info and ch == R.ESB_CH_MOUSE:
                        del c.info[ch]
                        self.publish()
            if c.is_rx and None in c.info:
                # mouse pelo receptor: pergunta de tempos em tempos (acorda a tela quando ele acordar)
                idle = now - c.last_rx.get(0, 0)
                gap = 10 if 0 in c.info else 3
                if idle > gap and now - c.last_q.get(0, 0) > gap and 0 not in c.pending:
                    self.query(c, 0)

    def query(self, c, ch):
        c.cfg[ch], c.cfg_prof[ch] = {}, None
        c.last_q[ch] = c.pending[ch] = time.monotonic()
        c.link.buf[ch] = b""
        c.link.crc[ch] = False
        c.link.send(ch, R.CMD_QUERY, R.q_query())

    def handle(self, c, ch, cmd, body):
        c.last_rx[ch] = time.monotonic()
        if cmd == R.CMD_QUERY_RESULT:
            try:
                d = R.normalize(json.loads(body.rstrip(b"\0").decode("latin-1")))
            except ValueError:
                return
            c.pending.pop(ch, None)
            c.info[ch] = d
            c.link.crc[ch] = d.get("crc") == 1
            log("query", c.path, ch, d.get("dn"))
            if c.is_rx and ch is None and R.ESB_CH_MOUSE not in c.pending:
                self.query(c, R.ESB_CH_MOUSE)
            self.publish()
        elif cmd == R.CMD_NOTIFY and ch in c.info:
            d = c.info[ch]
            t = R.apply_notify(d, body)
            if t == R.N_CONFIG:
                v = body[1:]
                if len(v) == 1:
                    if v[0] == 0xFF:                     # fim do envio dos perfis
                        c.cfg_prof[ch] = None
                        self.publish(profiles=True)
                        return
                    c.cfg_prof[ch] = v[0]
                    c.cfg[ch][v[0]] = []
                elif c.cfg_prof[ch] is not None:
                    c.cfg[ch][c.cfg_prof[ch]].append(bytes(v))
                return
            if t == R.N_SHELL:
                self.post("shell", body[1:])
            elif t == R.N_TEST_DONE:
                self.post("toast", "Teste de rádio concluído")
            self.publish()

    # ---- estado publicado
    def mouse(self):
        """-> (conn, ch) do mouse ativo: cabo tem prioridade sobre o receptor."""
        rx = None
        for c in self.conns.values():
            if not c.is_rx and None in c.info:
                return c, None
            if c.is_rx and 0 in c.info:
                rx = (c, 0)
        return rx or (None, None)

    def receiver(self):
        return next((c for c in self.conns.values() if c.is_rx and None in c.info), None)

    def publish(self, profiles=False):
        c, ch = self.mouse()
        rx = self.receiver()
        snap = dict(
            mouse=copy.deepcopy(c.info[ch]) if c else None,
            mouse_model=c.model if c and not c.is_rx else (R.model_for((c.info[ch] or {}).get("pi", 0)) if c else None),
            wired=bool(c) and ch is None,
            rx=copy.deepcopy(rx.info[None]) if rx else None,
            rx_model=rx.model if rx else None,
            rx_waiting=bool(rx) and not c,
            profiles={p: R.merge_configs(m) for p, m in c.cfg.get(ch, {}).items()} if c else {},
            profiles_done=profiles,
        )
        self.post("state", snap)

    # ---- operacoes (rodam nesta thread)
    def send_mouse(self, seq, requery=True):
        c, ch = self.mouse()
        if not c:
            self.post("toast", "Mouse não conectado")
            return
        c.link.send_seq(ch, seq)
        if requery:
            time.sleep(0.4)
            self.query(c, ch)

    def reboot_mouse(self, seq):
        """Envia seq (que termina reiniciando o mouse) e relê tudo quando ele voltar: o firmware
        pode ter mudado (canal gaming muda "r" do mouse e do receptor)."""
        c, ch = self.mouse()
        if not c:
            self.post("toast", "Mouse não conectado")
            return
        c.link.send_seq(ch, seq)
        c.info.pop(ch, None)
        c.pending.pop(ch, None)
        self.publish()
        # receptor: o query dele puxa o do mouse; se o mouse ainda nao voltou, o keepalive tenta a cada 3 s
        threading.Timer(4, self.call, (self.requery_path, c.path)).start()

    def requery_path(self, path):
        c = self.conns.get(path)
        if c:
            self.query(c, None)

    def send_rx(self, seq):
        rx = self.receiver()
        if rx:
            rx.link.send_seq(None, seq)
            time.sleep(0.3)
            self.query(rx, None)

    def pair_with_receiver(self):
        c, ch = self.mouse()
        rx = self.receiver()
        if not (c and ch is None and rx):
            self.post("toast", "Para parear: mouse no cabo e receptor conectados")
            return
        addr = rx.info[None].get("esb_addr", "")
        if len(addr) != 32:
            self.post("toast", "Receptor não informou o endereço")
            return
        slow = bool(rx.info[None].get("slow")) and bool(rx.model.get("slow", True))
        c.link.send(None, R.CMD_CONFIG, R.esb_addr_body(addr, rx.model.get("rf_chn", 0) or 0, slow))
        time.sleep(0.5)
        self.query(c, None)
        self.post("toast", "Endereço do receptor gravado no mouse")


# =====================================================================  helpers de UI
def strlist(items):
    return Gtk.StringList.new([str(i) for i in items])


def set_items(row, items):
    """Troca a lista de um ComboRow so se o conteudo mudou (set_model reinicia a selecao e
    emite sinais; chamado a toda hora travava o GTK)."""
    items = [str(i) for i in items]
    if getattr(row, "_items", None) != items:
        row._items = items
        row.set_model(strlist(items))


def dot(color_bits, size="large"):
    rgb = {7: "#ffffff", 4: "#ff3b30", 2: "#34c759", 1: "#0a84ff", 6: "#ffd60a", 5: "#bf5af2", 3: "#64d2ff", 0: "#555555"}
    lb = Gtk.Label()
    lb.set_markup(f'<span size="{size}" foreground="{rgb.get(color_bits & 7, "#555")}">●</span>')
    return lb


COLOR_NAMES = [("Branco", 7), ("Vermelho", 4), ("Verde", 2), ("Azul", 1), ("Amarelo", 6), ("Roxo", 5),
               ("Ciano", 3), ("Desligado", 0)]
FN_LABELS = [("Alternar nível de DPI", "toggle_cpi"), ("Próximo nível de DPI", "next_cpi"),
             ("Nível de DPI anterior", "prev_cpi"), ("Aumentar DPI (+passo)", "next_step_cpi"),
             ("Diminuir DPI (-passo)", "prev_step_cpi"), ("DPI enquanto pressionado (sniper)", "press_cpi"),
             ("Trocar receptor pareado", "toggle_esb"), ("Mostrar bateria no LED", "show_power"),
             ("Trocar dispositivo Bluetooth", "toggle_ble"), ("Executar comando / abrir site", "shell_cmd"),
             ("Alternar perfil", "toggle_onboard"), ("Próximo perfil", "next_onboard"),
             ("Perfil anterior", "prev_onboard"), ("Alternar mini hub", "toggle_mini_hub"),
             ("Alternar modo de trabalho", "toggle_work_mode")]
FN_NAME = {R.FN[k]: n for n, k in FN_LABELS}
MACRO_LABELS = ["Ao pressionar (uma vez)", "Ao soltar (uma vez)", "Repetir enquanto pressionado",
                "Ao pressionar longo", "Repetir no pressionar longo", "Ao soltar após longo",
                "Liga/desliga repetição (clique)"]


def key_label(model, kid):
    if kid == R.KEY_WHEEL_UP:
        return "Roda ↑"
    if kid == R.KEY_WHEEL_DOWN:
        return "Roda ↓"
    names = {10: "Botão esquerdo", 11: "Botão direito", 12: "Botão do meio", 13: "M4",
             14: "Lateral traseiro", 15: "Lateral dianteiro", 16: "Botão DPI"}
    for k in (model or {}).get("keys", []):
        if k["id"] == [kid]:
            return names.get(kid, k["name"])
    return names.get(kid, f"Tecla {kid}")


def mouse_keys(model):
    """[(id, nome)] dos botoes visiveis + roda."""
    out = [(k["id"][0], key_label(model, k["id"][0])) for k in (model or {}).get("keys", [])
           if len(k["id"]) == 1 and k.get("visible", True)]
    return out + [(R.KEY_WHEEL_UP, "Roda ↑"), (R.KEY_WHEEL_DOWN, "Roda ↓")]


def describe(bd, step=50):
    if bd is None:
        return "Padrão de fábrica"
    t = bd["type"]
    if t == "key":
        kt, code = bd["ktype"], bd["code"]
        mods = [K.MOD_NAME[m] for m in (bd.get("mod1", 0), bd.get("mod2", 0)) if m in K.MOD_NAME]
        if kt == R.KT_MKEY:
            name = K.MOUSE_NAME.get(code, f"Botão {code}")
        elif kt == R.KT_MEDIA:
            name = K.MEDIA_NAME.get(code, f"Mídia {code}")
        elif kt == R.KT_WHEEL:
            name = f"Roda {'↑' if code >= 0x40 else '↓'} ×{abs(code - 0x40)}"
        elif kt == R.KT_ACPAN:
            name = f"Roda {'→' if code >= 0x40 else '←'} ×{abs(code - 0x40)}"
        else:
            name = K.KBD_NAME.get(code, f"tecla 0x{code:02x}")
        return "+".join(mods + [name])
    if t == "function":
        s = FN_NAME.get(bd["fn"], f"Função {bd['fn']}")
        if bd["fn"] == R.FN["press_cpi"]:
            s += f": {bd.get('data', 0) * step} DPI"
        if bd["fn"] == R.FN["shell_cmd"]:
            s += f": {bd.get('text', '')}"
        return s
    if t == "turbo":
        hz = 1000 / max(1, bd["down"] + bd["up"])
        what = K.MOUSE_NAME.get(bd["code"]) if bd["kind"] == "mkey" else K.KBD_NAME.get(bd["code"], "?")
        return f"Turbo: {what} a {hz:.1f} cliques/s"
    if t == "macro":
        return f"Macro ({len(bd['actions'])} ações) · {MACRO_LABELS[R.MACRO_TYPES.index(bd['mtype'])].lower()}"
    return t


def action_label(a):
    k = a["kind"]
    if k == "kbd":
        s = f"Tecla {K.KBD_NAME.get(a['code'], hex(a['code']))} {'↓' if a.get('event') == 'down' else '↑'}"
    elif k == "mkey":
        s = f"{K.MOUSE_NAME.get(a['code'], 'Botão')} {'↓' if a.get('event') == 'down' else '↑'}"
    elif k == "media":
        s = f"{K.MEDIA_NAME.get(a['code'], 'Mídia')} {'↓' if a.get('event') == 'down' else '↑'}"
    elif k == "wheel":
        s = f"Roda {a['code']:+d}"
    elif k == "acpan":
        s = f"Roda horizontal {a['code']:+d}"
    elif k == "move":
        s = f"Mover ({a['x']:+d}, {a['y']:+d})"
    else:
        s = f"Posição ({a['x']}, {a['y']})"
    if a.get("loop", 1) > 1:
        s += f" ×{a['loop']}"
    return s


# =====================================================================  dialogos de botao
class BindingDialog(Adw.Dialog):
    """Editor de um botao: padrao, botao, tecla, midia, roda, funcao, turbo ou macro."""
    TYPES = ["Padrão de fábrica", "Botão do mouse", "Tecla / atalho", "Mídia", "Roda", "Função", "Turbo (auto clique)", "Macro"]

    def __init__(self, win, ids, title, bd, on_done):
        super().__init__(title=title, content_width=520, content_height=640)
        self.win, self.ids, self.on_done = win, ids, on_done
        self.bd = copy.deepcopy(bd)
        self.step = win.cpi_step(press=True)
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancelar")
        cancel.connect("clicked", lambda *_: self.close())
        ok = Gtk.Button(label="Aplicar", css_classes=["suggested-action"])
        ok.connect("clicked", self.finish)
        hb.pack_start(cancel)
        hb.pack_end(ok)
        tv.add_top_bar(hb)
        self.page = Adw.PreferencesPage()
        tv.set_content(self.page)
        self.set_child(tv)

        g = Adw.PreferencesGroup()
        self.page.add(g)
        self.type_row = Adw.ComboRow(title="Tipo", model=strlist(self.TYPES))
        g.add(self.type_row)
        self.groups = {}
        self.build_mouse()
        self.build_key()
        self.build_media()
        self.build_wheel()
        self.build_function()
        self.build_turbo()
        self.build_macro()
        self.load()
        self.type_row.connect("notify::selected", lambda *_: self.show_type())
        self.show_type()

        kc = Gtk.EventControllerKey()
        kc.connect("key-pressed", self.on_key, True)
        kc.connect("key-released", self.on_key, False)
        kc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.add_controller(kc)
        self.capturing = None          # "key" ou "macro"
        self.rec_t = None

    # ---- construcao
    def group(self, name, title=None, desc=None):
        g = Adw.PreferencesGroup(title=title or "", description=desc or "")
        self.page.add(g)
        self.groups[name] = g
        return g

    def build_mouse(self):
        g = self.group("mouse")
        self.mouse_row = Adw.ComboRow(title="Botão", model=strlist(n for n, _ in K.MOUSE_BUTTONS))
        g.add(self.mouse_row)

    def build_key(self):
        g = self.group("key", "Atalho de teclado", "Até 2 modificadores + 1 tecla.")
        self.mod_checks = []
        box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        for n, code in K.MODS:
            cb = Gtk.ToggleButton(label=n)
            cb.code = code
            cb.connect("toggled", self.limit_mods)
            self.mod_checks.append(cb)
            box.append(cb)
        r = Adw.ActionRow(title="Modificadores")
        r.add_suffix(box)
        g.add(r)
        self.key_row = Adw.ComboRow(title="Tecla", model=strlist(n for n, _ in K.KBD_KEYS), enable_search=True)
        g.add(self.key_row)
        self.cap_btn = Gtk.ToggleButton(label="Capturar do teclado", valign=Gtk.Align.CENTER)
        self.cap_btn.connect("toggled", lambda b: setattr(self, "capturing", "key" if b.get_active() else None))
        r = Adw.ActionRow(title="Pressione a combinação", subtitle="Ative e aperte o atalho no teclado")
        r.add_suffix(self.cap_btn)
        g.add(r)

    def build_media(self):
        g = self.group("media")
        self.media_row = Adw.ComboRow(title="Tecla de mídia", model=strlist(n for n, _ in K.MEDIA_KEYS))
        g.add(self.media_row)

    def build_wheel(self):
        g = self.group("wheel")
        self.wheel_dir = Adw.ComboRow(title="Direção", model=strlist(["Para cima", "Para baixo", "Esquerda", "Direita"]))
        self.wheel_step = Adw.SpinRow.new_with_range(1, 63, 1)
        self.wheel_step.set_title("Passos por clique")
        g.add(self.wheel_dir)
        g.add(self.wheel_step)

    def build_function(self):
        g = self.group("function")
        self.fn_row = Adw.ComboRow(title="Função", model=strlist(n for n, _ in FN_LABELS))
        g.add(self.fn_row)
        lo, hi = self.win.cpi_range()
        self.fn_dpi = Adw.SpinRow.new_with_range(lo, hi, self.step)
        self.fn_dpi.set_title("DPI enquanto pressionado")
        g.add(self.fn_dpi)
        self.fn_text = Adw.EntryRow(title="Comando ou endereço (https://...)")
        g.add(self.fn_text)
        self.fn_row.connect("notify::selected", lambda *_: self.fn_extras())

    def fn_extras(self):
        k = FN_LABELS[self.fn_row.get_selected()][1]
        self.fn_dpi.set_visible(k == "press_cpi")
        self.fn_text.set_visible(k == "shell_cmd")

    def build_turbo(self):
        g = self.group("turbo", "Turbo", "Repete o clique enquanto o botão estiver pressionado.")
        opts = [n for n, _ in K.MOUSE_BUTTONS] + [f"Tecla {n}" for n, _ in K.KBD_KEYS]
        self.turbo_what = Adw.ComboRow(title="Clicar", model=strlist(opts), enable_search=True)
        self.turbo_hz = Adw.SpinRow.new_with_range(1, 50, 1)
        self.turbo_hz.set_title("Cliques por segundo")
        self.turbo_rand = Adw.SpinRow.new_with_range(0, 200, 1)
        self.turbo_rand.set_title("Variação aleatória (ms)")
        for r in (self.turbo_what, self.turbo_hz, self.turbo_rand):
            g.add(r)

    def build_macro(self):
        g = self.group("macro", "Macro")
        self.macro_type = Adw.ComboRow(title="Disparo", model=strlist(MACRO_LABELS))
        g.add(self.macro_type)
        keys = [(0, "Nenhum")] + mouse_keys(self.win.model)
        self.macro_keys = keys
        self.macro_toggle = Adw.ComboRow(title="Botão liga/desliga", model=strlist(n for _, n in keys))
        self.macro_end = Adw.ComboRow(title="Botão de parada", model=strlist(n for _, n in keys))
        g.add(self.macro_toggle)
        g.add(self.macro_end)
        self.macro_type.connect("notify::selected", lambda *_: self.macro_extras())
        self.actions_group = Adw.PreferencesGroup(title="Ações")
        self.page.add(self.actions_group)
        self.groups["macro_actions"] = self.actions_group
        hb = Gtk.Box(spacing=6)
        self.rec_btn = Gtk.ToggleButton(icon_name="media-record-symbolic", tooltip_text="Gravar do teclado")
        self.rec_btn.connect("toggled", self.toggle_record)
        add = Gtk.MenuButton(icon_name="list-add-symbolic", tooltip_text="Adicionar ação")
        menu = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=6, margin_bottom=6,
                       margin_start=6, margin_end=6)
        for label, kind in (("Clique esquerdo (↓ e ↑)", "lclick"), ("Botão do mouse", "mkey"),
                            ("Tecla", "kbd"), ("Mídia", "media"), ("Rolar roda", "wheel"),
                            ("Mover cursor", "move"), ("Pausa (aumenta o atraso da anterior)", "delay")):
            b = Gtk.Button(label=label, css_classes=["flat"])
            b.connect("clicked", self.add_action, kind, add)
            menu.append(b)
        pop = Gtk.Popover(child=menu)
        add.set_popover(pop)
        clear = Gtk.Button(icon_name="edit-clear-all-symbolic", tooltip_text="Limpar")
        clear.connect("clicked", lambda *_: (self.actions.clear(), self.redraw_actions()))
        for w in (self.rec_btn, add, clear):
            hb.append(w)
        self.actions_group.set_header_suffix(hb)
        self.actions = []
        self.action_rows = []

    def macro_extras(self):
        tg = R.MACRO_TYPES[self.macro_type.get_selected()] == "toggle_repeat"
        self.macro_toggle.set_visible(tg)
        self.macro_end.set_visible(tg)

    # ---- carga/salvamento
    def load(self):
        bd = self.bd
        sel = 0
        if bd:
            t = bd["type"]
            if t == "key":
                kt = bd["ktype"]
                if kt == R.KT_MKEY:
                    sel = 1
                    self.mouse_row.set_selected(max(0, bd["code"] - 1))
                elif kt == R.KT_MEDIA:
                    sel = 3
                    self.media_row.set_selected(max(0, bd["code"] - 1))
                elif kt in (R.KT_WHEEL, R.KT_ACPAN):
                    sel = 4
                    up = bd["code"] >= 0x40
                    self.wheel_dir.set_selected((0 if up else 1) if kt == R.KT_WHEEL else (3 if up else 2))
                    self.wheel_step.set_value(abs(bd["code"] - 0x40) or 1)
                else:
                    sel = 2
                    codes = [h for _, h in K.KBD_KEYS]
                    if bd["code"] in codes:
                        self.key_row.set_selected(codes.index(bd["code"]))
                    mods = {K.MODS[[n for n, _ in K.MODS].index(K.MOD_NAME[m])][1]
                            for m in (bd.get("mod1", 0), bd.get("mod2", 0)) if m in K.MOD_NAME}
                    for cb in self.mod_checks:
                        cb.set_active(cb.code in mods)
            elif t == "function":
                sel = 5
                keys = [R.FN[k] for _, k in FN_LABELS]
                if bd["fn"] in keys:
                    self.fn_row.set_selected(keys.index(bd["fn"]))
                self.fn_dpi.set_value(bd.get("data", 0) * self.step or 800)
                self.fn_text.set_text(bd.get("text", ""))
            elif t == "turbo":
                sel = 6
                if bd["kind"] == "mkey":
                    self.turbo_what.set_selected(max(0, bd["code"] - 1))
                else:
                    codes = [h for _, h in K.KBD_KEYS]
                    self.turbo_what.set_selected(len(K.MOUSE_BUTTONS) + (codes.index(bd["code"]) if bd["code"] in codes else 0))
                self.turbo_hz.set_value(round(1000 / max(1, bd["down"] + bd["up"])))
                self.turbo_rand.set_value(bd.get("rand", 0))
            elif t == "macro":
                sel = 7
                self.macro_type.set_selected(R.MACRO_TYPES.index(bd["mtype"]))
                ids = [k for k, _ in self.macro_keys]
                self.macro_toggle.set_selected(ids.index(bd.get("toggle", 0)) if bd.get("toggle", 0) in ids else 0)
                self.macro_end.set_selected(ids.index(bd.get("end", 0)) if bd.get("end", 0) in ids else 0)
                self.actions = copy.deepcopy(bd["actions"])
        if not bd or bd["type"] != "function":
            self.fn_dpi.set_value(800)
        if not bd or bd["type"] != "turbo":
            self.turbo_hz.set_value(10)
        self.type_row.set_selected(sel)
        self.fn_extras()
        self.macro_extras()
        self.redraw_actions()

    def show_type(self):
        s = self.type_row.get_selected()
        vis = {1: ["mouse"], 2: ["key"], 3: ["media"], 4: ["wheel"], 5: ["function"], 6: ["turbo"],
               7: ["macro", "macro_actions"]}.get(s, [])
        for n, g in self.groups.items():
            g.set_visible(n in vis)

    def limit_mods(self, btn):
        on = [c for c in self.mod_checks if c.get_active()]
        if len(on) > 2:
            btn.set_active(False)

    def finish(self, *_):
        s, ids = self.type_row.get_selected(), self.ids
        bd = None
        if s == 1:
            bd = dict(keys=ids, type="key", mod1=0, mod2=0, ktype=R.KT_MKEY, code=self.mouse_row.get_selected() + 1)
        elif s == 2:
            mods = [c.code for c in self.mod_checks if c.get_active()] + [0, 0]
            bd = dict(keys=ids, type="key", mod1=mods[0], mod2=mods[1], ktype=R.KT_KBD,
                      code=K.KBD_KEYS[self.key_row.get_selected()][1])
        elif s == 3:
            bd = dict(keys=ids, type="key", mod1=0, mod2=0, ktype=R.KT_MEDIA, code=self.media_row.get_selected() + 1)
        elif s == 4:
            d, n = self.wheel_dir.get_selected(), int(self.wheel_step.get_value())
            kt = R.KT_WHEEL if d < 2 else R.KT_ACPAN
            code = 0x40 + n if d in (0, 3) else 0x40 - n
            bd = dict(keys=ids, type="key", mod1=0, mod2=0, ktype=kt, code=code)
        elif s == 5:
            k = FN_LABELS[self.fn_row.get_selected()][1]
            data = int(self.fn_dpi.get_value()) // self.step if k == "press_cpi" else 0
            text = self.fn_text.get_text().strip() if k == "shell_cmd" else ""
            if k == "shell_cmd" and not text:
                self.win.toast("Informe o comando")
                return
            bd = dict(keys=ids, type="function", fn=R.FN[k], data=data, text=text)
        elif s == 6:
            i = self.turbo_what.get_selected()
            kind, code = ("mkey", i + 1) if i < len(K.MOUSE_BUTTONS) else ("kbd", K.KBD_KEYS[i - len(K.MOUSE_BUTTONS)][1])
            period = round(1000 / self.turbo_hz.get_value())
            bd = dict(keys=ids, type="turbo", kind=kind, code=code, down=period // 2, up=period - period // 2,
                      rand=int(self.turbo_rand.get_value()))
        elif s == 7:
            if not self.actions:
                self.win.toast("A macro está vazia")
                return
            tg = R.MACRO_TYPES[self.macro_type.get_selected()]
            acts = [{"rand": 0, "loop": 1, **a} for a in self.actions]     # mesmo formato da releitura
            bd = dict(keys=ids, type="macro", mtype=tg, actions=acts,
                      toggle=self.macro_keys[self.macro_toggle.get_selected()][0] if tg == "toggle_repeat" else 0,
                      end=self.macro_keys[self.macro_end.get_selected()][0] if tg == "toggle_repeat" else 0)
        self.on_done(bd)
        self.close()

    # ---- macro
    def redraw_actions(self):
        for r in self.action_rows:
            self.actions_group.remove(r)
        self.action_rows = []
        for i, a in enumerate(self.actions):
            r = Adw.ActionRow(title=action_label(a))
            sp = Gtk.SpinButton.new_with_range(0, 65535, 1)
            sp.set_value(a.get("delay", 0))
            sp.set_valign(Gtk.Align.CENTER)
            sp.set_tooltip_text("Atraso depois desta ação (ms)")
            sp.connect("value-changed", lambda w, a=a: a.__setitem__("delay", int(w.get_value())))
            r.add_suffix(Gtk.Label(label="ms", css_classes=["dim-label"]))
            r.add_prefix(Gtk.Label(label=f"{i + 1}.", css_classes=["dim-label"]))
            r.add_suffix(sp)
            for icon, fn in (("go-up-symbolic", -1), ("go-down-symbolic", 1)):
                b = Gtk.Button(icon_name=icon, valign=Gtk.Align.CENTER, css_classes=["flat"])
                b.connect("clicked", self.move_action, i, fn)
                r.add_suffix(b)
            rm = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"])
            rm.connect("clicked", self.del_action, i)
            r.add_suffix(rm)
            self.actions_group.add(r)
            self.action_rows.append(r)
        if not self.actions:
            r = Adw.ActionRow(title="Nenhuma ação", subtitle="Use ● para gravar do teclado ou + para adicionar")
            self.actions_group.add(r)
            self.action_rows.append(r)

    def move_action(self, _b, i, d):
        j = i + d
        if 0 <= j < len(self.actions):
            self.actions[i], self.actions[j] = self.actions[j], self.actions[i]
            self.redraw_actions()

    def del_action(self, _b, i):
        del self.actions[i]
        self.redraw_actions()

    def add_action(self, _b, kind, menubtn):
        menubtn.popdown()
        if kind == "lclick":
            self.actions += [dict(kind="mkey", code=1, event="down", delay=30),
                             dict(kind="mkey", code=1, event="up", delay=30)]
            self.redraw_actions()
        elif kind == "delay":
            if self.actions:
                self.actions[-1]["delay"] = self.actions[-1].get("delay", 0) + 100
                self.redraw_actions()
        else:
            self.ask_action(kind)

    def ask_action(self, kind):
        d = Adw.AlertDialog(heading="Nova ação")
        page = Adw.PreferencesGroup()
        rows = {}
        if kind in ("mkey", "kbd", "media"):
            items = {"mkey": K.MOUSE_BUTTONS, "kbd": K.KBD_KEYS, "media": K.MEDIA_KEYS}[kind]
            rows["code"] = Adw.ComboRow(title="Qual", model=strlist(n for n, _ in items), enable_search=True)
            rows["event"] = Adw.ComboRow(title="Evento", model=strlist(["Pressionar e soltar", "Só pressionar", "Só soltar"]))
        elif kind == "wheel":
            rows["code"] = Adw.SpinRow.new_with_range(-63, 63, 1)
            rows["code"].set_title("Passos (+ cima, - baixo)")
            rows["code"].set_value(1)
        elif kind == "move":
            rows["x"] = Adw.SpinRow.new_with_range(-2047, 2047, 1)
            rows["x"].set_title("X")
            rows["y"] = Adw.SpinRow.new_with_range(-2047, 2047, 1)
            rows["y"].set_title("Y")
        rows["loop"] = Adw.SpinRow.new_with_range(1, 65535, 1)
        rows["loop"].set_title("Repetir")
        for r in rows.values():
            page.add(r)
        d.set_extra_child(page)
        d.add_response("cancel", "Cancelar")
        d.add_response("ok", "Adicionar")
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)

        def done(dlg, res):
            if dlg.choose_finish(res) != "ok":
                return
            loop = int(rows["loop"].get_value())
            if kind in ("mkey", "kbd", "media"):
                items = {"mkey": K.MOUSE_BUTTONS, "kbd": K.KBD_KEYS, "media": K.MEDIA_KEYS}[kind]
                code = items[rows["code"].get_selected()][1]
                ev = rows["event"].get_selected()
                evs = ["down", "up"] if ev == 0 else ["down"] if ev == 1 else ["up"]
                for e in evs:
                    self.actions.append(dict(kind=kind, code=code, event=e, delay=30, loop=loop))
            elif kind == "wheel":
                self.actions.append(dict(kind="wheel", code=int(rows["code"].get_value()), delay=30, loop=loop))
            elif kind == "move":
                self.actions.append(dict(kind="move", x=int(rows["x"].get_value()), y=int(rows["y"].get_value()),
                                         delay=10, loop=loop))
            self.redraw_actions()
        d.choose(self, None, done)

    def toggle_record(self, btn):
        if btn.get_active():
            self.capturing, self.rec_t = "macro", None
            self.win.toast("Gravando: digite no teclado (clique em ● de novo para parar)")
        else:
            self.capturing = None

    def on_key(self, ctrl, keyval, keycode, state, pressed):
        if not self.capturing:
            return False
        hid = K.EVDEV_TO_HID.get(keycode - 8)
        if hid is None:
            return True
        if self.capturing == "key":
            if not pressed:
                return True
            if hid in K.MOD_NAME:                  # so modificador: espera a tecla principal
                return True
            mods = []
            for flag, code in ((Gdk.ModifierType.CONTROL_MASK, 0xE0), (Gdk.ModifierType.SHIFT_MASK, 0xE1),
                               (Gdk.ModifierType.ALT_MASK, 0xE2), (Gdk.ModifierType.SUPER_MASK, 0xE3)):
                if state & flag:
                    mods.append(code)
            for cb in self.mod_checks:
                cb.set_active(cb.code in mods[:2])
            codes = [h for _, h in K.KBD_KEYS]
            if hid in codes:
                self.key_row.set_selected(codes.index(hid))
            self.cap_btn.set_active(False)
            return True
        now = time.monotonic()
        if self.rec_t is not None and self.actions:
            self.actions[-1]["delay"] = min(65535, int((now - self.rec_t) * 1000))
        self.rec_t = now
        if pressed and self.actions and self.actions[-1]["kind"] == "kbd" and self.actions[-1]["code"] == hid \
                and self.actions[-1]["event"] == "down":
            return True                            # autorepeat do teclado
        self.actions.append(dict(kind="kbd", code=hid, event="down" if pressed else "up", delay=20))
        self.redraw_actions()
        return True


# =====================================================================  janela
class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="RAWM Hub", default_width=980, default_height=820)
        self.m = None              # estado do mouse (copia local)
        self.model = None
        self.rx = None
        self.rx_model = None
        self.wired = False
        self.dev_profiles = {}     # como estao no mouse
        self.edit = None           # copia em edicao: lista de 4 listas
        self.dirty = False
        self.edit_prof = 0
        self.layer = 0             # 0 = normal; senao id do botao segurado (R-Plus)
        self.kd_key = 0
        self._sync = False
        self._param_timer = None
        self.pending = {}          # chave -> (valor pedido, momento): vale ate o mouse confirmar
        self.backend = Backend(lambda *a: GLib.idle_add(self.on_backend, *a))

        self.toasts = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        self.header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        sw = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        self.header.set_title_widget(sw)
        self.status_lbl = Gtk.Label(css_classes=["dim-label"])
        self.batt_icon = Gtk.Image()
        bb = Gtk.Box(spacing=6)
        bb.append(self.batt_icon)
        bb.append(self.status_lbl)
        self.header.pack_start(bb)
        tv.add_top_bar(self.header)
        self.outer = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.empty = Adw.StatusPage(icon_name="input-mouse-symbolic", title="Procurando o mouse…",
                                    description="Ligue o mouse no modo 2.4G com o receptor conectado, ou ligue-o pelo cabo USB.")
        self.outer.add_named(self.empty, "empty")
        self.outer.add_named(self.stack, "main")
        tv.set_content(self.outer)
        self.toasts.set_child(tv)
        self.set_content(self.toasts)

        self.build_perf()
        self.build_buttons()
        self.build_light()
        self.build_system()
        if os.environ.get("RAWM_PAGE"):
            self.stack.set_visible_child_name(os.environ["RAWM_PAGE"])
        if os.environ.get("RAWM_SHOT"):          # depuracao: salva a pagina rolando, em PNGs
            GLib.timeout_add(3500, self._shots, os.environ["RAWM_SHOT"], 0)
        self.backend.start()

    # ---------------------------------------------------------------- util
    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=text, timeout=3))

    def go(self):
        return self.m is not None and not self._sync

    def gaming(self):
        return R.gaming_only(self.m or {})

    def cpi_range(self):
        return tuple((self.model or {}).get("cpi_range", [50, 26000]))

    def cpi_step(self, press=False):
        step = (self.model or {}).get("cpi_step", 50)
        return 1 if (self.m or {}).get("ec") == 1 and not press else step

    def send_param(self, delay=250):
        """Agrupa mudancas rapidas (sliders) num unico MOUSE_PARAM."""
        if self._param_timer:
            GLib.source_remove(self._param_timer)
        self._param_timer = GLib.timeout_add(delay, self._flush_param)

    def _flush_param(self):
        self._param_timer = None
        try:
            R.plausible(self.m)
            body = R.mouse_param_body(self.m)
        except (KeyError, ValueError) as e:
            self.toast(f"Não enviado: {e}")
            return False
        self.backend.call(self.backend.send_mouse, [(R.CMD_CONFIG, body)])
        return False

    def send_cfg(self, body):
        self.backend.call(self.backend.send_mouse, [(R.CMD_CONFIG, body)])

    def confirm(self, heading, body, label, fn, destructive=True):
        d = Adw.AlertDialog(heading=heading, body=body)
        d.add_response("cancel", "Cancelar")
        d.add_response("ok", label)
        d.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED)
        d.choose(self, None, lambda dlg, res: dlg.choose_finish(res) == "ok" and fn())

    def _shots(self, base, i):
        w = self.stack.get_visible_child()
        while w is not None and not isinstance(w, Gtk.ScrolledWindow):
            w = w.get_first_child()
        adj = w.get_vadjustment() if w else None
        snap = Gtk.Snapshot()
        Gtk.WidgetPaintable(widget=self).snapshot(snap, self.get_width(), self.get_height())
        node = snap.to_node()
        if node:
            self.get_native().get_renderer().render_texture(node, None).save_to_png(f"{base}{i}.png")
        if adj and adj.get_value() + adj.get_page_size() < adj.get_upper() - 1:
            adj.set_value(adj.get_value() + adj.get_page_size() * 0.85)
            GLib.timeout_add(400, self._shots, base, i + 1)
        else:
            print("SHOTS", i + 1, file=sys.stderr, flush=True)
        return False

    # ---------------------------------------------------------------- backend -> UI
    def on_backend(self, kind, payload):
        if kind == "toast":
            self.toast(payload)
        elif kind == "shell":
            self.run_shell(payload)
        elif kind == "state":
            self.on_state(payload)
        return False

    def on_state(self, s):
        self.rx, self.rx_model = s["rx"], s["rx_model"]
        self.wired = s["wired"]
        if s["mouse"] is None:
            self.m = None
            self.outer.set_visible_child_name("empty")
            if s["rx_waiting"]:
                self.empty.set_title("Mouse dormindo ou desligado")
                self.empty.set_description("O receptor está conectado. Mexa o mouse para acordá-lo.")
            else:
                self.empty.set_title("Procurando o mouse…")
                self.empty.set_description("Ligue o mouse no modo 2.4G com o receptor conectado, ou ligue-o pelo cabo USB.")
            self.status_lbl.set_label("")
            self.batt_icon.set_from_icon_name(None)
            return
        self.m = s["mouse"]
        self.merge_pending(self.m)
        self.model = s["mouse_model"] or {}
        if s["profiles_done"] or not self.dev_profiles:
            n = self.m.get("ocn", 1)
            self.dev_profiles = {p: s["profiles"].get(p, []) for p in range(n)}
            if not self.dirty:
                self.edit = [copy.deepcopy(self.dev_profiles[p]) for p in range(n)]
        self.outer.set_visible_child_name("main")
        self.refresh()

    def run_shell(self, payload):
        txt = payload.rstrip(b"\0").decode("latin-1", "replace").strip()
        if not txt or not txt.isprintable():
            # payload desconhecido: usa o comando do botao configurado no perfil ativo
            cmds = [b["text"] for b in self.dev_profiles.get(self.m.get("oci", 0), [])
                    if b["type"] == "function" and b["fn"] == R.FN["shell_cmd"]]
            log("shell notify", payload.hex(), cmds)
            if len(cmds) != 1:
                return
            txt = cmds[0]
        try:
            if txt.startswith(("http://", "https://")):
                subprocess.Popen(["xdg-open", txt])
            else:
                subprocess.Popen(shlex.split(txt), start_new_session=True)
        except (OSError, ValueError) as e:
            self.toast(f"Falha ao executar '{txt}': {e}")

    # ---------------------------------------------------------------- pagina Desempenho
    def build_perf(self):
        page = Adw.PreferencesPage()
        self.stack.add_titled_with_icon(page, "perf", "Desempenho", "speedometer-symbolic")

        g = Adw.PreferencesGroup(title="DPI", description="Clique num nível para usá-lo. Cada nível tem uma cor no LED.")
        page.add(g)
        self.dpi_xy = Adw.SwitchRow(title="X e Y separados")
        self.dpi_xy.connect("notify::active", self.on_dpi_xy)
        g.add(self.dpi_xy)
        self.dpi_x = Adw.SpinRow.new_with_range(50, 45000, 1)
        self.dpi_x.set_title("DPI atual")
        self.dpi_x.connect("notify::value", self.on_dpi)
        self.dpi_y = Adw.SpinRow.new_with_range(50, 45000, 1)
        self.dpi_y.set_title("DPI vertical (Y)")
        self.dpi_y.connect("notify::value", self.on_dpi)
        g.add(self.dpi_x)
        g.add(self.dpi_y)
        self.lv_group = Adw.PreferencesGroup(title="Níveis")
        add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Adicionar nível", css_classes=["flat"])
        add.connect("clicked", lambda *_: self.edit_level(-1))
        self.lv_group.set_header_suffix(add)
        self.lv_add = add
        page.add(self.lv_group)
        self.lv_rows = []

        g = Adw.PreferencesGroup(title="Taxa de atualização (polling)")
        page.add(g)
        self.poll_row = Adw.ComboRow(title="Polling", subtitle="Mudanças podem exigir religar o mouse")
        self.poll_row.connect("notify::selected", self.on_poll)
        g.add(self.poll_row)
        self.xpoll_sw = Adw.SwitchRow(title="Valor livre (X-Polling)")
        self.xpoll_sw.connect("notify::active", lambda *_: self.refresh())
        g.add(self.xpoll_sw)
        self.xpoll = Adw.SpinRow.new_with_range(50, 8000, 1)
        self.xpoll.set_title("Polling livre (Hz)")
        self.xpoll.connect("notify::value", self.on_xpoll)
        g.add(self.xpoll)

        g = Adw.PreferencesGroup(title="Sensor")
        page.add(g)
        self.pm_row = Adw.ComboRow(title="Modo de desempenho")
        self.pm_row.connect("notify::selected", self.on_pm)
        g.add(self.pm_row)
        self.lod_row = Adw.ComboRow(title="Altura de corte (LOD)", subtitle="Altura em que o sensor para de ler ao levantar o mouse")
        self.lod_row.connect("notify::selected", lambda r, *_: self.go() and self.set_m("lod", r.get_selected() + 1))
        g.add(self.lod_row)
        self.ms_row = Adw.SwitchRow(title="Motion sync", subtitle="Sincroniza leitura do sensor com o polling (trajeto mais preciso)")
        self.ms_row.connect("notify::active", lambda r, *_: self.go() and self.set_m("ms", int(r.get_active())))
        g.add(self.ms_row)
        self.as_row = Adw.SwitchRow(title="Correção de linha reta (angle snapping)")
        self.as_row.connect("notify::active", lambda r, *_: self.go() and self.set_m("as", int(r.get_active())))
        g.add(self.as_row)
        self.rc_row = Adw.SwitchRow(title="Controle de ondulação (ripple control)", subtitle="Remove tremido em movimentos muito rápidos")
        self.rc_row.connect("notify::active", lambda r, *_: self.go() and self.set_m("rctrl", int(r.get_active())))
        g.add(self.rc_row)
        self.at_row = Adw.SpinRow.new_with_range(-30, 30, 1)
        self.at_row.set_title("Correção de ângulo (graus)")
        self.at_row.connect("notify::value", lambda r, *_: self.go() and self.set_m("at", int(r.get_value())))
        g.add(self.at_row)
        self.glass_row = Adw.SwitchRow(title="Modo superfície de vidro")
        self.glass_row.connect("notify::active", lambda r, *_: self.go() and self.set_m("gm_en", int(r.get_active())))
        g.add(self.glass_row)

        g = Adw.PreferencesGroup(title="Resposta dos botões (debounce)",
                                 description="Mais alto = mais estável contra clique duplo; mais baixo = menor atraso.")
        page.add(g)
        self.kd_sel = Adw.ComboRow(title="Botão")
        self.kd_sel.connect("notify::selected", self.on_kd_sel)
        g.add(self.kd_sel)
        self.kd_down = Adw.SpinRow.new_with_range(0, 10, 1)
        self.kd_down.set_title("Ao pressionar (ms)")
        self.kd_down.connect("notify::value", self.on_kd)
        self.kd_up = Adw.SpinRow.new_with_range(0, 10, 1)
        self.kd_up.set_title("Ao soltar (ms)")
        self.kd_up.connect("notify::value", self.on_kd)
        g.add(self.kd_down)
        g.add(self.kd_up)

    def set_m(self, key, val, delay=250):
        """Muda um campo do estado e agenda o envio. O valor fica "pendente" ate o mouse
        confirmar, para que leituras atrasadas (que chegam antes do envio) nao o desfacam."""
        if self.m.get(key) != val:
            self.m[key] = val
            self.pending[key] = (copy.deepcopy(val), time.monotonic())
            if key != "st":
                self.send_param(delay)
        return True

    def merge_pending(self, m):
        now = time.monotonic()
        for k, (v, t) in list(self.pending.items()):
            dev = m.get(k)
            if dev == v or (k == "light" and dev == v & ~R.LED_FLAG) or now - t > 4:
                del self.pending[k]
            else:
                m[k] = copy.deepcopy(v)

    def on_dpi_xy(self, row, *_):
        if not self.go():
            return
        cpi = self.m["cpi"]
        x, y = cpi & 0xFFFF, cpi >> 16
        if row.get_active():
            self.set_m("cpi", x | x << 16, 0)
            self.set_m("cpi_l", [(v & 0xFFFF) | (v & 0xFFFF) << 16 if v else 0 for v in self.m["cpi_l"]], 0)
        else:
            self.set_m("cpi", x, 0)
            self.set_m("cpi_l", [v & 0xFFFF for v in self.m["cpi_l"]], 0)
        self.refresh()

    def on_dpi(self, *_):
        if not self.go():
            return
        x = int(self.dpi_x.get_value())
        y = int(self.dpi_y.get_value()) if self.dpi_xy.get_active() else 0
        self.set_m("cpi", x | y << 16)

    def on_poll(self, row, *_):
        if not self.go():
            return
        rates = self._rates
        i = row.get_selected()
        if 0 <= i < len(rates):
            self.set_m("polling", rates[i])

    def on_xpoll(self, row, *_):
        if self.go() and self.xpoll_sw.get_active():
            self.set_m("polling", int(row.get_value()))

    def on_pm(self, row, *_):
        if not self.go():
            return
        i = row.get_selected()
        if self.gaming() and i < 2:
            self.toast("Office/LP não existem no firmware gaming (veja Sistema → canal de firmware)")
            self.refresh()
            return
        self.set_m("pm", i)
        mx = self.max_power_polling()
        if self.m["polling"] > mx:
            self.set_m("polling", mx)
        self.refresh()

    def on_kd_sel(self, row, *_):
        if self._sync:
            return
        self.kd_key = row.get_selected()
        self.refresh()

    def on_kd(self, *_):
        if not self.go():
            return
        kd = list(self.m["kd"])
        down, up = int(self.kd_down.get_value()), int(self.kd_up.get_value())
        idx = range(len(kd)) if self.kd_key == 0 else [self._kd_index[self.kd_key - 1]]
        for i in idx:
            kd[i] = (down & 0xF) | ((up & 0xF) << 4 if self.gaming() else kd[i] & 0xF0)
        self.set_m("kd", kd)

    def max_power_polling(self):
        modes = self.model.get("power_modes", [])
        if len(modes) >= 3 and self.m.get("pm") == 0:
            return 125
        if len(modes) >= 3 and self.m.get("pm") == 1:
            return 1000
        return 8000

    def polling_rates(self):
        rates = list(self.model.get("polling_rates", [125, 250, 500, 1000]))
        if not self.wired and self.rx_model:
            rates += [r for r in self.rx_model.get("boost_polling_rates", []) if r not in rates]
        if self.wired:
            mx = rates[-1] if rates else 1000
        else:
            mx = max([1000] + (self.rx_model or {}).get("boost_polling_rates", []))
        mx = min(mx, self.max_power_polling(), self.model.get("polling_rate_max", 8000))
        return sorted(r for r in rates if r <= mx), mx

    def edit_level(self, idx):
        lv = list(self.m["cpi_l"])
        colors = list(self.m["cpi_l_c"])
        xy = self.m["cpi"] > 0xFFFF
        cur = lv[idx] if idx >= 0 else max(lv) + 50 if any(lv) else 800
        d = Adw.AlertDialog(heading="Nível de DPI" if idx >= 0 else "Novo nível de DPI")
        grp = Adw.PreferencesGroup()
        lo, hi = self.cpi_range()
        sx = Adw.SpinRow.new_with_range(lo, hi, self.cpi_step())
        sx.set_title("DPI" if not xy else "DPI X")
        sx.set_value(min(hi, cur & 0xFFFF))
        grp.add(sx)
        sy = Adw.SpinRow.new_with_range(lo, hi, self.cpi_step())
        sy.set_title("DPI Y")
        sy.set_value(min(hi, (cur >> 16) or (cur & 0xFFFF)))
        sy.set_visible(xy)
        grp.add(sy)
        col = Adw.ComboRow(title="Cor do LED", model=strlist(n for n, _ in COLOR_NAMES))
        cbits = colors[idx] if idx >= 0 else 7
        col.set_selected([c for _, c in COLOR_NAMES].index(cbits & 7) if (cbits & 7) in [c for _, c in COLOR_NAMES] else 0)
        grp.add(col)
        d.set_extra_child(grp)
        d.add_response("cancel", "Cancelar")
        if idx >= 0 and sum(1 for v in lv if v) > 1:
            d.add_response("del", "Remover")
            d.set_response_appearance("del", Adw.ResponseAppearance.DESTRUCTIVE)
        d.add_response("ok", "Salvar")
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)

        def done(dlg, res):
            r = dlg.choose_finish(res)
            if r == "cancel":
                return
            if r == "del":
                lv.pop(idx)
                lv.append(0)
                colors.pop(idx)
                colors.append(0)
            else:
                v = int(sx.get_value()) | (int(sy.get_value()) << 16 if xy else 0)
                c = COLOR_NAMES[col.get_selected()][1]
                if idx < 0:
                    if 0 not in lv:
                        self.toast("Máximo de níveis atingido")
                        return
                    idx2 = lv.index(0)
                else:
                    idx2 = idx
                lv[idx2], colors[idx2] = v, c
            self.set_m("cpi_l", lv, 0)
            self.set_m("cpi_l_c", colors, 0)
            self.refresh()
        d.choose(self, None, done)

    def use_level(self, idx):
        v = self.m["cpi_l"][idx]
        if self.m["cpi"] > 0xFFFF and v <= 0xFFFF:
            v |= v << 16
        self.set_m("cpi", v, 0)
        self.refresh()

    # ---------------------------------------------------------------- pagina Botoes
    def build_buttons(self):
        page = Adw.PreferencesPage()
        self.stack.add_titled_with_icon(page, "buttons", "Botões", "input-mouse-symbolic")
        self.banner = Adw.Banner(title="Alterações não gravadas no mouse", button_label="Gravar")
        self.banner.connect("button-clicked", lambda *_: self.save_profile(True))
        g = Adw.PreferencesGroup()
        g.add(self.banner)
        page.add(g)

        g = Adw.PreferencesGroup(title="Perfil", description="O mouse guarda perfis independentes; um botão pode alternar entre eles.")
        page.add(g)
        self.prof_row = Adw.ComboRow(title="Editando o perfil")
        self.prof_row.connect("notify::selected", self.on_prof)
        g.add(self.prof_row)
        self.prof_allow = Adw.SwitchRow(title="Pode ser escolhido pelo botão de trocar perfil")
        self.prof_allow.connect("notify::active", self.on_prof_status)
        g.add(self.prof_allow)
        self.prof_color = Adw.ComboRow(title="Cor do LED ao entrar no perfil", model=strlist(n for n, _ in COLOR_NAMES))
        self.prof_color.connect("notify::selected", self.on_prof_status)
        g.add(self.prof_color)

        g = Adw.PreferencesGroup(title="Camada", description="Segurando um botão (R-Plus), os outros podem ter uma 2ª função.")
        page.add(g)
        self.layer_row = Adw.ComboRow(title="Configurar")
        self.layer_row.connect("notify::selected", self.on_layer)
        g.add(self.layer_row)

        self.keys_group = Adw.PreferencesGroup(title="Botões")
        page.add(self.keys_group)
        self.key_rows = []

        g = Adw.PreferencesGroup()
        page.add(g)
        box = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER, margin_top=6)
        b = Gtk.Button(label="Gravar no mouse", css_classes=["suggested-action", "pill"])
        b.connect("clicked", lambda *_: self.save_profile(True))
        box.append(b)
        b = Gtk.Button(label="Aplicar sem gravar", css_classes=["pill"],
                       tooltip_text="Vale até o mouse reiniciar; não altera o perfil gravado")
        b.connect("clicked", lambda *_: self.save_profile(False))
        box.append(b)
        b = Gtk.Button(label="Descartar", css_classes=["pill"])
        b.connect("clicked", self.discard)
        box.append(b)
        b = Gtk.Button(label="Limpar perfil", css_classes=["pill"],
                       tooltip_text="Remove os mapeamentos deste perfil; os botões voltam ao comportamento do firmware (precisa gravar)")
        b.connect("clicked", self.clear_profile)
        box.append(b)
        g.add(box)

    def on_prof(self, row, *_):
        if self._sync:
            return
        self.edit_prof = row.get_selected()
        self.refresh()

    def on_prof_status(self, *_):
        if not self.go():
            return
        ocs = list(self.m["ocs"])
        p = self.edit_prof
        v = COLOR_NAMES[self.prof_color.get_selected()][1] | (0x80 if self.prof_allow.get_active() else 0)
        ocs[p] = (ocs[p] & ~0x87) | v
        self.set_m("ocs", ocs)

    def on_layer(self, row, *_):
        if self._sync:
            return
        i = row.get_selected()
        self.layer = 0 if i == 0 else self._layer_keys[i - 1]
        self.refresh()

    def binding_for(self, ids):
        return next((b for b in self.edit[self.edit_prof] if b["keys"] == ids), None)

    def edit_key(self, _row, kid):
        ids = [self.layer, kid] if self.layer else [kid]
        title = key_label(self.model, kid)
        if self.layer:
            title = f"{key_label(self.model, self.layer)} + {title}"

        def done(bd):
            prof = [b for b in self.edit[self.edit_prof] if b["keys"] != ids]
            if bd:
                prof.append(bd)
            self.edit[self.edit_prof] = prof
            self.dirty = True
            self.refresh()
        BindingDialog(self, ids, title, self.binding_for(ids), done).present(self)

    def left_click_ok(self, prof):
        if not any(b["keys"] == [10] for b in prof):
            return True
        return any(b["type"] == "key" and len(b["keys"]) == 1 and b["ktype"] == R.KT_MKEY and b["code"] == 1
                   and b.get("mod1", 0) == 0 for b in prof)

    def save_profile(self, persist):
        if not self.m:
            return
        p = self.edit_prof
        prof = self.edit[p]
        if not self.left_click_ok(prof):
            self.toast("Algum botão precisa continuar sendo o clique esquerdo")
            return
        if persist:
            seq = []
            others = propagate = R.propagate_onboard_switch(self.edit, self.m["ocs"], p)
            for j in others:
                seq += R.save_profile_bodies(j, self.edit[j], current=False)
            seq += R.save_profile_bodies(p, prof, current=True)
            if propagate:
                self.toast(f"Botão de trocar perfil copiado para o(s) perfil(is) {', '.join(str(j + 1) for j in propagate)}")
        else:
            seq = R.apply_only_bodies(prof)
        self.dirty = False
        self.backend.call(self.backend.send_mouse, seq)
        self.toast(f"Perfil {p + 1} gravado e ativado" if persist else "Aplicado (até religar o mouse)")
        self.refresh()

    def discard(self, *_):
        self.edit = [copy.deepcopy(self.dev_profiles.get(p, [])) for p in range(len(self.edit or []))]
        self.dirty = False
        self.refresh()

    def clear_profile(self, *_):
        self.edit[self.edit_prof] = []
        self.dirty = True
        self.refresh()

    # ---------------------------------------------------------------- pagina Iluminacao
    def build_light(self):
        page = Adw.PreferencesPage()
        self.stack.add_titled_with_icon(page, "light", "Iluminação", "weather-clear-symbolic")
        g = Adw.PreferencesGroup(title="LED do mouse")
        page.add(g)
        self.light_mode = Adw.ComboRow(title="Modo", model=strlist(["Ciclo RGB", "Cor fixa", "Cor do nível de DPI"]))
        self.light_mode.connect("notify::selected", self.on_light)
        g.add(self.light_mode)
        self.light_color = Adw.ComboRow(title="Cor", model=strlist(n for n, _ in COLOR_NAMES))
        self.light_color.connect("notify::selected", self.on_light)
        g.add(self.light_color)
        self.light_off = Adw.SwitchRow(title="Apagar automaticamente", subtitle="Desliga o LED depois de alguns segundos (economiza bateria)")
        self.light_off.connect("notify::active", self.on_light)
        g.add(self.light_off)

        self.rxg = Adw.PreferencesGroup(title="LED do receptor")
        page.add(self.rxg)
        self.rx_light = Adw.ComboRow(title="Mostrar", model=strlist([
            "Conexão (branco aceso quando conectado)", "Nível da bateria (verde/amarelo/vermelho)",
            "Apagado (pisca vermelho só com bateria fraca)"]))
        self.rx_light.connect("notify::selected", self.on_rx_light)
        self.rxg.add(self.rx_light)

    def on_light(self, *_):
        if not self.go():
            return
        lt = self.m["light"] & ~(LED_MASK := 0x40 | 0x10 | 0x20 | 0x07)
        mode = self.light_mode.get_selected()
        lt |= {0: R.LED_ROTATE, 1: 0, 2: R.LED_CPI}[mode]
        lt |= COLOR_NAMES[self.light_color.get_selected()][1] if mode == 1 else (self.m["light"] & 7)
        if self.light_off.get_active():
            lt |= R.LED_AUTO_OFF
        if (lt & LED_MASK) != (self.m["light"] & LED_MASK):
            self.set_m("light", lt | R.LED_FLAG, 0)
        self.refresh()

    def on_rx_light(self, row, *_):
        if self._sync or not self.rx:
            return
        v = row.get_selected()
        if self.rx.get("light") != v:
            self.backend.call(self.backend.send_rx, [(R.CMD_CONFIG, R.cfg_body(R.CFG_LIGHT, v))])

    # ---------------------------------------------------------------- pagina Sistema
    def build_system(self):
        page = Adw.PreferencesPage()
        self.stack.add_titled_with_icon(page, "system", "Sistema", "network-wireless-symbolic")

        g = Adw.PreferencesGroup(title="Sem fio")
        page.add(g)
        self.turbo_row = Adw.SwitchRow(title="Wireless Turbo", subtitle="Mais potência de rádio: melhor alcance/interferência, gasta mais bateria")
        self.turbo_row.connect("notify::active", lambda r, *_: self.go() and self.set_m("top", 8 if r.get_active() else 0))
        g.add(self.turbo_row)
        self.rf_row = Adw.ComboRow(title="Canal de rádio", model=strlist(["Automático (salto de canal)", "Canal 2", "Canal 40", "Canal 80"]))
        self.rf_row.connect("notify::selected", self.on_rf)
        g.add(self.rf_row)
        self.atp_row = Adw.SwitchRow(title="Economia de energia", subtitle="Ajusta a potência do rádio automaticamente")
        self.atp_row.connect("notify::active", lambda r, *_: self.go() and self.set_m("atp", int(r.get_active())))
        g.add(self.atp_row)
        self.sleep_row = Adw.ActionRow(title="Dormir após")
        self.sleep_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 10, 89, 1)
        self.sleep_scale.set_hexpand(True)
        self.sleep_scale.set_size_request(260, -1)
        self.sleep_scale.set_draw_value(False)
        self.sleep_lbl = Gtk.Label(width_chars=7)
        self.sleep_scale.connect("value-changed", self.on_sleep)
        self.sleep_row.add_suffix(self.sleep_scale)
        self.sleep_row.add_suffix(self.sleep_lbl)
        g.add(self.sleep_row)

        g = Adw.PreferencesGroup(title="Dispositivo")
        page.add(g)
        self.info_rows = {}
        for k, t in (("conn", "Conexão"), ("model", "Modelo"), ("fw", "Firmware do mouse"), ("rxfw", "Firmware do receptor"),
                     ("sensor", "Sensor"), ("batt", "Bateria"), ("rssi", "Sinal (RSSI)")):
            r = Adw.ActionRow(title=t, subtitle="—")
            r.add_css_class("property")
            g.add(r)
            self.info_rows[k] = r
        self.color_row = Adw.ComboRow(title="Cor da carcaça (só identificação)")
        self.color_row.connect("notify::selected", self.on_color)
        g.add(self.color_row)

        g = Adw.PreferencesGroup(title="Avançado")
        page.add(g)
        self.gom_row = Adw.ComboRow(title="Canal de firmware", subtitle="Gaming (firmware G-): sem modos Office/LP; debounce de soltar ajustável",
                                    model=strlist(["Padrão", "Gaming"]))
        self.gom_row.connect("notify::selected", self.on_gom)
        g.add(self.gom_row)
        self.pair_row = Adw.ActionRow(title="Parear com este receptor", subtitle="Com o mouse no cabo e o receptor conectado")
        b = Gtk.Button(label="Parear", valign=Gtk.Align.CENTER)
        b.connect("clicked", lambda *_: self.confirm("Parear mouse e receptor?",
                                                     "O mouse passa a usar o receptor conectado agora.", "Parear",
                                                     lambda: self.backend.call(self.backend.pair_with_receiver), False))
        self.pair_row.add_suffix(b)
        g.add(self.pair_row)
        r = Adw.ActionRow(title="Reiniciar o mouse")
        b = Gtk.Button(label="Reiniciar", valign=Gtk.Align.CENTER)
        b.connect("clicked", lambda *_: self.backend.call(
            self.backend.reboot_mouse, [(R.CMD_ACTION, R.action_body(R.ACTION_REBOOT, 0))]))
        r.add_suffix(b)
        g.add(r)
        r = Adw.ActionRow(title="Restaurar padrão de fábrica", subtitle="Apaga DPI, botões, macros e perfis do mouse")
        b = Gtk.Button(label="Restaurar", valign=Gtk.Align.CENTER, css_classes=["destructive-action"])
        b.connect("clicked", self.on_factory)
        r.add_suffix(b)
        g.add(r)

    def on_rf(self, row, *_):
        if not self.go():
            return
        i = row.get_selected()
        seq = []
        if i == 0:
            seq.append((R.CMD_CONFIG, R.cfg_body(R.CFG_SET_AUTO_HOP, 1)))
        else:
            if self.m.get("hc", 0xFF) != 0xFF:
                seq.append((R.CMD_CONFIG, R.cfg_body(R.CFG_SET_AUTO_HOP, 0)))
            seq.append((R.CMD_CONFIG, R.cfg_body(R.CFG_SET_RF_CHN, (2, 40, 80)[i - 1])))
        self.backend.call(self.backend.send_mouse, seq)

    @staticmethod
    def sleep_from_scale(v):
        v = int(v)
        return v if v < 60 else min(1800, (v - 59) * 60)

    @staticmethod
    def sleep_to_scale(s):
        return s if s < 60 else 59 + s // 60

    def on_sleep(self, sc):
        s = self.sleep_from_scale(sc.get_value())
        self.sleep_lbl.set_label(f"{s} s" if s < 60 else f"{s // 60} min")
        if not self.go() or self.m.get("st") == s:
            return
        self.set_m("st", s)
        if getattr(self, "_sleep_timer", None):
            GLib.source_remove(self._sleep_timer)
        self._sleep_timer = GLib.timeout_add(400, self._flush_sleep)

    def _flush_sleep(self):
        self._sleep_timer = None
        self.send_cfg(R.sleep_body(self.m["st"]))
        return False

    def on_color(self, row, *_):
        if not self.go():
            return
        models = self.model.get("models", [])
        i = row.get_selected()
        if 0 <= i < len(models) and self.m.get("co") != models[i]:
            self.send_cfg(R.color_code_body(models[i]))

    def on_gom(self, row, *_):
        if not self.go():
            return
        want = row.get_selected() == 1
        if want == self.gaming():
            return
        def do():
            self.backend.call(self.backend.reboot_mouse, [(R.CMD_CONFIG, R.cfg_body(R.CFG_GAMING_ONLY, int(want))),
                                                          (R.CMD_ACTION, R.action_body(R.ACTION_REBOOT, 0))])
        self.confirm("Trocar o canal de firmware?", "O mouse vai reiniciar.", "Trocar e reiniciar", do, False)
        self.refresh()

    def on_factory(self, *_):
        d = Adw.AlertDialog(heading="Restaurar padrão de fábrica?",
                            body="Apaga todas as configurações do mouse. Não dá para desfazer.")
        chk = Gtk.CheckButton(label="Apagar também os receptores pareados")
        d.set_extra_child(chk)
        d.add_response("cancel", "Cancelar")
        d.add_response("ok", "Restaurar")
        d.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)

        def done(dlg, res):
            if dlg.choose_finish(res) == "ok":
                self.dirty = False
                self.dev_profiles = {}
                self.backend.call(self.backend.send_mouse,
                                  [(R.CMD_ACTION, R.action_body(R.ACTION_RESTORE, int(chk.get_active())))])
        d.choose(self, None, done)

    # ---------------------------------------------------------------- refresh geral
    def refresh(self):
        """Agenda a atualizacao da tela para depois do sinal atual (mexer nos widgets dentro
        do proprio sinal deles travava o GTK)."""
        if not getattr(self, "_refresh_id", None):
            self._refresh_id = GLib.idle_add(self._refresh_now)

    def _refresh_now(self):
        self._refresh_id = None
        if not self.m:
            return False
        self._sync = True
        try:
            self._refresh()
        finally:
            self._sync = False
        return False

    def _refresh(self):
        m, model = self.m, self.model
        g = self.gaming()
        # cabecalho
        batt = m.get("battery")
        chg = m.get("chr") == 1
        conn = "Cabo USB" if self.wired else "2.4G"
        self.status_lbl.set_label(f"{model.get('display_name', m.get('dn', ''))} · {conn}" +
                                  (f" · {batt}%" if batt is not None else "") + (" ⚡" if chg else ""))
        if batt is not None:
            lvl = "full" if batt > 80 else "good" if batt > 40 else "low" if batt > 15 else "caution"
            if batt <= 5:
                lvl = "empty"
            self.batt_icon.set_from_icon_name(f"battery-{lvl}{'-charging' if chg else ''}-symbolic")

        # DPI
        lo, hi = self.cpi_range()
        step = self.cpi_step()
        cpi = m["cpi"]
        xy = cpi > 0xFFFF
        self.dpi_xy.set_visible(bool(model.get("cpi_xy")))
        self.dpi_xy.set_active(xy)
        for sp in (self.dpi_x, self.dpi_y):
            sp.get_adjustment().configure(sp.get_value(), lo, hi, step, step * 10 if step > 1 else 100, 0)
        self.dpi_x.set_title("DPI horizontal (X)" if xy else "DPI atual")
        self.dpi_x.set_value(cpi & 0xFFFF)
        self.dpi_y.set_visible(xy)
        self.dpi_y.set_value(cpi >> 16 or cpi & 0xFFFF)
        for r in self.lv_rows:
            self.lv_group.remove(r)
        self.lv_rows = []
        for i, v in enumerate(m["cpi_l"]):
            if not v:
                continue
            title = f"{v & 0xFFFF} × {v >> 16}" if v > 0xFFFF else f"{v}"
            active = (v == cpi) or (not xy and (v & 0xFFFF) == cpi)
            r = Adw.ActionRow(title=f"{title} DPI", subtitle="em uso" if active else "", activatable=True)
            r.add_prefix(dot(m["cpi_l_c"][i] if i < len(m["cpi_l_c"]) else 7))
            if active:
                r.add_suffix(Gtk.Image(icon_name="object-select-symbolic"))
            eb = Gtk.Button(icon_name="document-edit-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                            tooltip_text="Editar nível")
            eb.connect("clicked", lambda _b, i=i: self.edit_level(i))
            r.add_suffix(eb)
            r.connect("activated", lambda _r, i=i: self.use_level(i))
            self.lv_group.add(r)
            self.lv_rows.append(r)
        self.lv_add.set_sensitive(0 in m["cpi_l"])

        # polling
        rates, mx = self.polling_rates()
        self._rates = rates
        set_items(self.poll_row, [f"{r} Hz" for r in rates])
        free = self.xpoll_sw.get_active() or m["polling"] not in rates
        self.xpoll_sw.set_active(free)
        self.poll_row.set_visible(not free)
        self.xpoll.set_visible(free)
        self.xpoll.get_adjustment().configure(m["polling"], 50, mx, 1, 100, 0)
        if m["polling"] in rates:
            self.poll_row.set_selected(rates.index(m["polling"]))

        # sensor
        modes = model.get("power_modes2" if g else "power_modes", ["Office", "LP", "HP"])
        tips = {"Office": "Consumo mínimo; polling máximo de 125 Hz", "LP": "Baixo consumo, desempenho moderado; até 1000 Hz",
                "HP": "Alto consumo, ótimo desempenho; bom para a maioria dos jogos",
                "Gaming+": "Melhor desempenho e maior consumo"}
        names = {"Office": "Office", "LP": "LP", "HP": "HP", "Gaming+": "Gaming+"}
        set_items(self.pm_row, [names.get(x, x) + (" — indisponível" if g and i < 2 else "")
                                for i, x in enumerate(modes)])
        self.pm_row.set_selected(min(m.get("pm", 2), len(modes) - 1))
        self.pm_row.set_subtitle(tips.get(modes[m["pm"]], "") if m.get("pm", 0) < len(modes) else "")
        lods = model.get("lods", [])
        lod_names = {"LOW": "Baixa", "MEDIUM": "Média", "HIGH": "Alta"}
        set_items(self.lod_row, [lod_names.get(x, x) for x in lods])
        self.lod_row.set_visible(len(lods) > 1)
        if lods:
            self.lod_row.set_selected(max(0, min(len(lods) - 1, m.get("lod", 1) - 1)))
        self.ms_row.set_active(bool(m.get("ms")))
        self.as_row.set_active(bool(m.get("as")))
        self.rc_row.set_active(bool(m.get("rctrl")))
        for r in (self.as_row, self.rc_row):
            r.set_sensitive(not g)
            r.set_subtitle("Indisponível no firmware gaming" if g else "")
        self.at_row.set_visible(model.get("angle_tuning", True))
        self.at_row.set_value(m.get("at", 0))
        self.glass_row.set_visible(bool(model.get("glass_mode")))
        self.glass_row.set_active(bool(m.get("gm_en")))
        self.glass_row.set_subtitle("Ativo agora (superfície detectada)" if m.get("gm") == 1 else
                                    "Ajusta o sensor para mesas de vidro")

        # debounce
        kd = m.get("kd", [])
        keys = [k for k in model.get("keys", []) if len(k["id"]) == 1 and k.get("visible", True)]
        self._kd_index = [(k["id"][0] - 10) % max(1, len(kd)) for k in keys]
        set_items(self.kd_sel, ["Todos os botões"] + [
            f"{key_label(model, k['id'][0])} — {kd[i] & 0xF}" + (f"/{kd[i] >> 4}" if g else "") + " ms"
            for k, i in zip(keys, self._kd_index)])
        self.kd_sel.set_selected(min(self.kd_key, len(keys)))
        if kd:
            ref = kd[self._kd_index[self.kd_key - 1]] if self.kd_key else kd[0]
            self.kd_down.get_adjustment().configure(ref & 0xF, 0 if g else 1, 10, 1, 1, 0)
            self.kd_up.set_value(ref >> 4)
        self.kd_up.set_visible(g)

        # botoes
        n = m.get("ocn", 1)
        set_items(self.prof_row, [f"Perfil {i + 1}" + (" (ativo)" if i == m.get("oci", 0) else "") for i in range(n)])
        self.edit_prof = min(self.edit_prof, n - 1)
        self.prof_row.set_selected(self.edit_prof)
        ocs = m.get("ocs", [0x80] * n)
        st = ocs[self.edit_prof] if self.edit_prof < len(ocs) else 0
        self.prof_allow.set_active(bool(st & 0x80))
        self.prof_color.set_selected([c for _, c in COLOR_NAMES].index(st & 7))
        mk = [k for k in mouse_keys(model) if k[0] not in (R.KEY_WHEEL_UP, R.KEY_WHEEL_DOWN)]
        self._layer_keys = [k for k, _ in mk]
        set_items(self.layer_row, ["Normal"] + [f"Segurando {nm}" for _, nm in mk])
        self.layer_row.set_selected(self._layer_keys.index(self.layer) + 1 if self.layer in self._layer_keys else 0)
        for r in self.key_rows:
            self.keys_group.remove(r)
        self.key_rows = []
        if self.edit is not None:
            pstep = self.cpi_step(press=True)
            for kid, name in mouse_keys(model):
                if self.layer and kid == self.layer:
                    continue
                ids = [self.layer, kid] if self.layer else [kid]
                bd = self.binding_for(ids)
                r = Adw.ActionRow(title=name, subtitle=describe(bd, pstep), activatable=True)
                r.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                r.connect("activated", self.edit_key, kid)
                self.keys_group.add(r)
                self.key_rows.append(r)
        self.banner.set_revealed(self.dirty)

        # luz
        lt = m.get("light", 0)
        self.light_mode.set_selected(0 if lt & R.LED_ROTATE else 2 if lt & R.LED_CPI else 1)
        self.light_color.set_visible(not lt & (R.LED_ROTATE | R.LED_CPI))
        self.light_color.set_selected([c for _, c in COLOR_NAMES].index(lt & 7))
        self.light_off.set_active(bool(lt & R.LED_AUTO_OFF))
        self.rxg.set_visible(self.rx is not None)
        if self.rx:
            self.rx_light.set_selected(min(2, self.rx.get("light", 0)))

        # sem fio
        turbo = m.get("top", 0) != 0
        self.turbo_row.set_active(turbo)
        self.rf_row.set_sensitive(turbo)
        hop_ok = m.get("hc", 0xFF) != 0xFF
        rf = {2: 1, 40: 2, 80: 3}.get(m.get("rf_ch"), 3)
        self.rf_row.set_selected(0 if hop_ok and m.get("hc") == 1 else rf)
        self.atp_row.set_visible(not g and m["polling"] <= 2000 and turbo)
        self.atp_row.set_active(bool(m.get("atp")))
        self.sleep_scale.set_value(self.sleep_to_scale(m.get("st", 60)))
        s = m.get("st", 60)
        self.sleep_lbl.set_label(f"{s} s" if s < 60 else f"{s // 60} min")

        # info
        self.info_rows["conn"].set_subtitle("Cabo USB" if self.wired else "Receptor 2.4G")
        self.info_rows["model"].set_subtitle(model.get("display_name", m.get("dn", "?")))
        self.info_rows["fw"].set_subtitle(f"{m.get('r', '?')}" + (" (gaming)" if g else ""))
        self.info_rows["rxfw"].set_subtitle(f"{self.rx.get('dn', '')} {self.rx.get('r', '?')}" if self.rx else "receptor não conectado")
        self.info_rows["sensor"].set_subtitle(m.get("sst") or model.get("sensor", "?"))
        self.info_rows["batt"].set_subtitle(f"{batt}%" + (" · carregando" if chg else "") if batt is not None else "?")
        self.info_rows["rssi"].set_subtitle(f"{m['rssi']} dBm" if "rssi" in m else "—")
        cols = model.get("models", [])
        self.color_row.set_visible(bool(cols))
        tr = {"black": "Preto", "white": "Branco", "blue": "Azul", "pink": "Rosa", "gray": "Cinza"}
        set_items(self.color_row, [tr.get(c, c) for c in cols])
        if m.get("co") in cols:
            self.color_row.set_selected(cols.index(m["co"]))
        self.gom_row.set_visible(m.get("dgom") == 1)
        self.gom_row.set_selected(1 if g else 0)
        self.pair_row.set_visible(self.wired and self.rx is not None)


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.connect("activate", self.on_activate)

    def on_activate(self, app):
        win = self.get_active_window() or Window(self)
        win.present()


if __name__ == "__main__":
    sys.argv = [a for a in sys.argv if a != "--debug"]
    sys.exit(App().run(sys.argv))
