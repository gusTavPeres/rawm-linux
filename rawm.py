#!/usr/bin/env python3
"""rawm.py - configura mouses RAWM no Linux via /dev/hidrawN (so stdlib).

Protocolo extraido do web driver oficial (ver PROTOCOLO.md). Funciona pelo receptor
2.4G (mouse no canal ESB 0) ou com o mouse direto no cabo USB.
Nao implementa (de proposito): atualizacao de firmware/DFU e scripts Lua.
"""
import argparse
import glob
import json
import os
import select
import sys
import time

VID = 0x1915                          # Nordic
DESC_PREFIX = bytes.fromhex("0600ff0901a101")   # usage page 0xFF00, usage 1
HERE = os.path.dirname(os.path.abspath(__file__))

# --- constantes (lib.pretty.js 186) ---
CMD_QUERY, CMD_QUERY_RESULT, CMD_CONFIG, CMD_ACTION = 0x1, 0x2, 0x3, 0x6
CMD_SYNC, CMD_NOTIFY, CMD_PING = 0x7, 0xB, 0xE
CFG_TOUCH, CFG_RESET, CFG_MACRO, CFG_LIGHT = 0x0, 0x3, 0x5, 0x12
CFG_MOUSE_PARAM, CFG_MOUSE_KEY, CFG_MOUSE_FUNCTION = 0x15, 0x16, 0x18
CFG_SET_ESB_ADDR, CFG_SET_COLOR_CODE = 0x1C, 0x1F
CFG_SET_SLEEP_TIME, CFG_SET_RF_CHN, CFG_CRC, CFG_GAMING_ONLY = 0x21, 0x23, 0x24, 0x27
CFG_MACRO_APPEND, CFG_SET_AUTO_HOP = 0x2B, 0x32
# compatibilidade com o nome antigo
CONFIG_TYPE_MOUSE_PARAM, CONFIG_TYPE_SET_SLEEP_TIME, CONFIG_TYPE_CRC = CFG_MOUSE_PARAM, CFG_SET_SLEEP_TIME, CFG_CRC
ACTION_REBOOT, ACTION_SAVE_CONFIG, ACTION_RESTORE = 0x33, 0x34, 0x35
ACTION_TEST_2_4G, ACTION_READ_RSSI = 0x40, 0x42
TOUCH_PRESS, TOUCH_RELEASE = 0x2, 0x3
EV_DOWN, EV_UP = 0x0, 0x2               # TOUCH_EVENT_DOWN/UP nas acoes de macro
OS_PC = 3
PKT_SIZE = 64
PKT_BUFFER_SIZE, PKT_EVENT, PKT_EXT = 0x40, 0x80, 0xC0
ESB_CH_MOUSE = 0
HDR = b"\xff\xff\xff\xff"             # prefixo de cada mensagem recebida
MACRO_SEG = 0x38                      # MACRO_ACTION_SEG_SIZE: acoes por pacote

# tipos de tecla (MOUSE_KEY_TYPE_*)
KT_KBD, KT_MKEY, KT_MOVE, KT_WHEEL, KT_MEDIA, KT_ACPAN, KT_POS = range(7)
# ids de tecla do mouse que nao vem da tabela do modelo
KEY_WHEEL_UP, KEY_WHEEL_DOWN = 7, 8

# funcoes (FUNCTION_*)
FN = {"toggle_cpi": 0x1, "next_cpi": 0x2, "prev_cpi": 0x3, "press_cpi": 0x9,
      "next_step_cpi": 0xA, "prev_step_cpi": 0xB, "toggle_esb": 0xD, "show_power": 0xE,
      "toggle_ble": 0xF, "shell_cmd": 0x10, "toggle_onboard": 0x11, "next_onboard": 0x12,
      "prev_onboard": 0x13, "toggle_mini_hub": 0x15, "toggle_work_mode": 0x16}
FN_ONBOARD = (FN["toggle_onboard"], FN["next_onboard"], FN["prev_onboard"])
# tipos de macro (MACRO_TYPE_*): pressionar, soltar, repetir enquanto pressiona,
# pressionar longo, repetir no longo, soltar apos longo, liga/desliga repeticao
MACRO_TYPES = ("press", "release", "repeat", "lpress", "lpress_repeat", "lrelease", "toggle_repeat")
FLAG_AUTO_CLICK = 0x8                 # CONFIG_FLAG_MACRO_BY_AUTO_CLICK (turbo)

LED_AUTO_OFF, LED_CPI, LED_FLAG, LED_ROTATE = 0x20, 0x10, 0x08, 0x40
LED_COLORS = {"white": 7, "red": 4, "green": 2, "blue": 1, "yellow": 6, "purple": 5,
              "skyblue": 3, "none": 0}   # bits R=4 G=2 B=1

NOTIFY = {0x00: "cpi", 0x01: "polling", 0x05: "pm", 0x06: "cpi", 0x07: "lod",
          0x08: "kd", 0x0D: "ms", 0x0E: "at", 0x0F: "as", 0x10: "rctrl",
          0x16: "battery_levels", 0x17: "battery", 0x1A: "st", 0x1B: "rf_ch", 0x1C: "rssi",
          0x20: "noack", 0x21: "gm", 0x22: "oci", 0x23: "ocs"}
N_ESB, N_CONFIG, N_TEST_DONE, N_SHELL = 0x0C, 0x14, 0x13, 0x1E


# ---------------------------------------------------------------- logica pura
def crc16(data):
    """crc16_compute do JS (= CRC-16/CCITT-FALSE, init 0xFFFF)."""
    crc = 0xFFFF
    for b in data:
        crc = ((crc >> 8) & 0xFF) | ((crc << 8) & 0xFFFF)
        crc ^= b
        crc ^= (crc & 0xFF) >> 4
        crc ^= (crc << 12) & 0xFFFF
        crc ^= ((crc & 0xFF) << 5) & 0xFFFF
    return crc


def frame(cmd, body=b"", crc=False):
    """Mensagem: [cmd | (len>>4 & 0xF0)] [len & 0xFF] corpo...; len inclui os 2 bytes.
    Com crc=True embrulha em CMD_CONFIG/CONFIG_TYPE_CRC (crc_process do JS)."""
    n = 2 + len(body)
    if n > 0xFFF:
        raise ValueError("mensagem grande demais")
    msg = bytes([(n >> 4 & 0xF0) | cmd, n & 0xFF]) + bytes(body)
    if not crc:
        return msg
    c, n2 = crc16(msg), n + 5
    return bytes([(n2 >> 4 & 0xF0) | CMD_CONFIG, n2 & 0xFF, CFG_CRC, c & 0xFF, c >> 8]) + msg


def reports(stream, ch=None):
    """Fatia um fluxo de mensagens em relatorios HID de 64 bytes.
    ch=None: direto ao dispositivo [0x80|n][dados]; ch=N: [0xC0|N][0x80|n][dados]."""
    room = PKT_SIZE - 1 if ch is None else PKT_SIZE - 2   # JS: (64-2)/(32-2)*(32-2) = 62
    out = []
    for i in range(0, len(stream), room):
        part = stream[i:i + room]
        pkt = bytes([PKT_EVENT | len(part)]) + part
        if ch is not None:
            pkt = bytes([PKT_EXT | ch]) + pkt
        out.append(pkt.ljust(PKT_SIZE, b"\0"))
    return out


def unreport(pkt):
    """Relatorio recebido -> (ch|None, tipo, dados)."""
    ch = None
    if pkt[0] & 0xC0 == PKT_EXT:
        ch, pkt = pkt[0] & 0x3F, pkt[1:]
    n = pkt[0] & 0x3F
    return ch, pkt[0] & 0xC0, pkt[1:1 + n]


def parse_stream(buf):
    """Extrai mensagens completas de um fluxo. -> ([(cmd, corpo)], resto).
    Levanta ValueError se o fluxo nao comeca com FF FF FF FF (dessincronizado)."""
    msgs = []
    while len(buf) >= 6:
        if buf[:4] != HDR:
            raise ValueError("fluxo dessincronizado: " + buf[:16].hex())
        n = (buf[4] << 4 & 0xF00) | buf[5]
        if n < 2:
            raise ValueError("tamanho invalido: " + buf[:16].hex())
        if len(buf) < 4 + n:
            break
        msgs.append((buf[4] & 0xF, bytes(buf[6:4 + n])))
        buf = buf[4 + n:]
    return msgs, buf


def q_query(now=None):
    t = int(time.time() if now is None else now)
    return bytes([OS_PC, 0, 0]) + t.to_bytes(8, "little")


def le16s(vals):
    return b"".join((v & 0xFFFF).to_bytes(2, "little") for v in vals)


def mouse_param_body(d):
    """Corpo de CONFIG_TYPE_MOUSE_PARAM (send_event_mouse_param, JS 3835).
    d = estado completo do mouse (chaves do JSON do query). KeyError se faltar campo:
    nunca completamos com defaults, pois o pacote regrava tudo de uma vez."""
    cpi, levels = d["cpi"], d["cpi_l"]
    big = cpi > 0xFFFF                       # CPI X/Y empacotado em 32 bits
    big_l = any(v > 0xFFFF for v in levels)
    b = bytearray([CFG_MOUSE_PARAM])
    b += le16s([0 if big else cpi])
    b += le16s([d["polling"]])
    b.append(d["light"] & 0xFF)
    b += bytes([0]) if big_l else bytes([len(levels)]) + le16s(levels)
    b += bytes([d["ob"], d["pm"]])
    b += (cpi if big else 0).to_bytes(4, "little")
    b += bytes([len(levels)]) + b"".join(v.to_bytes(4, "little") for v in levels) if big_l else bytes([0])
    b.append(d["lod"])
    b += bytes([len(d["kd"])]) + bytes(d["kd"])
    b += bytes([d["ms"], d["at"] & 0xFF, d["as"], d["rctrl"]])
    b += bytes([len(d["cpi_l_c"])]) + bytes(c & 7 for c in d["cpi_l_c"])
    b.append(d["top"])
    b += bytes([len(d["battery_levels"])]) + le16s(d["battery_levels"])
    b.append(d["atp"])
    b += bytes([len(d["ocs"])]) + bytes(d["ocs"])
    b.append(d["gm_en"])
    return bytes(b)


def apply_notify(d, body):
    """Aplica um CMD_NOTIFY ao estado (parse_cmd do JS). Devolve o tipo."""
    if not body:
        return None
    t, v = body[0], body[1:]
    k = NOTIFY.get(t)
    u16 = lambda o=0: int.from_bytes(v[o:o + 2], "little")
    if t in (0x00, 0x01, 0x1A):
        d[k] = u16()
    elif t == 0x06:
        d[k] = int.from_bytes(v[:4], "little")
    elif t in (0x08, 0x23):
        d[k] = list(v)
    elif t == 0x16:
        d[k] = [u16(i) for i in range(0, len(v) - 1, 2)]
    elif t == 0x17:
        d["battery"], d["chr"] = v[0], int(v[1] == 1)
    elif t == 0x21:
        d["gm"], d["gm_en"] = v[0], (v[1] if len(v) > 1 else 1)
    elif t in (0x0E, 0x1C):
        d[k] = v[0] - 256 if v[0] > 127 else v[0]
    elif t == N_ESB:                         # JSON com os enderecos ESB pareados
        try:
            d.update(json.loads(v.rstrip(b"\0").decode("latin-1")))
        except ValueError:
            pass
    elif k:
        d[k] = v[0]
    elif t != N_CONFIG:
        d.setdefault("_notify", {})[t] = v.hex()
    return t


def normalize(d):
    """Ajusta o JSON do query ao formato interno (gm pode vir como lista)."""
    gm = d.get("gm")
    if gm is not None and "gm_en" not in d:
        d["gm"], d["gm_en"] = gm if isinstance(gm, list) else (gm, 1)
    if isinstance(d.get("at"), int) and d["at"] > 127:
        d["at"] -= 256
    return d


# ---------------------------------------------------------------- mensagens de config
def action_body(action, value=0):
    """Corpo de CMD_ACTION (send_event_action): acao u8 + valor u32 LE."""
    return bytes([action]) + (value & 0xFFFFFFFF).to_bytes(4, "little")


def cfg_body(typ, *vals):
    return bytes([typ]) + bytes(vals)


def sleep_body(s):
    return bytes([CFG_SET_SLEEP_TIME]) + s.to_bytes(2, "little")


def color_code_body(name):
    return bytes([CFG_SET_COLOR_CODE]) + name.encode()[:16].ljust(16, b"\0")


def esb_addr_body(addr_hex, rf_channel, slow):
    return bytes([CFG_SET_ESB_ADDR]) + bytes.fromhex(addr_hex) + bytes([rf_channel & 0xFF, int(bool(slow))])


def mouse_key_body(ids, mod1, mod2, ktype, code):
    """send_event_mouse_key: ids, mod1, tipo, codigo, mod2, 0."""
    return bytes([CFG_MOUSE_KEY, len(ids), *ids, mod1, ktype, code & 0xFF, mod2, 0])


def mouse_function_body(ids, touch, fn, data=0, text=""):
    t = text.encode("latin-1", "replace")
    return (bytes([CFG_MOUSE_FUNCTION, len(ids), *ids, touch, fn, data & 0xFF, data >> 8 & 0xFF, 0])
            + len(t).to_bytes(2, "little") + t)


def macro_action_bytes(a):
    """Uma acao de macro: dict(kind=kbd|mkey|media|move|pos|wheel|acpan, code, event,
    delay, loop, rand, x, y)."""
    b = bytearray()
    b += le16s([0, 0, a.get("rand", 0), 0])          # x, y, interval(rand), continue
    b.append(CFG_MOUSE_KEY)
    kt = {"kbd": KT_KBD, "mkey": KT_MKEY, "media": KT_MEDIA, "move": KT_MOVE, "pos": KT_POS,
          "wheel": KT_WHEEL, "acpan": KT_ACPAN}[a["kind"]]
    loop = a.get("loop", 1)
    b.append(kt | 0x80 if loop > 1 else kt)
    if loop > 1:
        b += le16s([loop])
    if kt == KT_MOVE:
        x, y = a["x"] & 0xFFF, a["y"] & 0xFFF            # 12 bits com sinal
        b += bytes([x & 0xFF, (x >> 8 & 0xF) | (y >> 4 & 0xF0), y & 0xFF])
    elif kt == KT_POS:
        b += le16s([a["x"], a["y"]])
    elif kt in (KT_WHEEL, KT_ACPAN):
        b.append((a["code"] + 0x40) & 0xFF)
    else:
        b += bytes([a["code"] & 0xFF, EV_DOWN if a.get("event", "down") == "down" else EV_UP])
    b += le16s([a.get("delay", 0)])
    return bytes(b)


def macro_bodies(ids, mtype, actions, toggle_key=0, end_key=0, flags=0, seg=MACRO_SEG):
    """send_event_config_macro: fatia as acoes em pacotes de `seg`."""
    out = []
    for i in range(0, len(actions), seg):
        part = actions[i:i + seg]
        b = bytearray([CFG_MACRO if i == 0 else CFG_MACRO_APPEND, len(ids), *ids,
                       MACRO_TYPES.index(mtype), end_key, len(part)])
        for a in part:
            b += macro_action_bytes(a)
        idx = i // seg | (0x80 if i + seg < len(actions) else 0)
        b += bytes([0, flags, toggle_key, idx])
        out.append(bytes(b))
    return out


def binding_bodies(bd):
    """Binding (dict) -> lista de corpos CMD_CONFIG (write_mouse_param do JS)."""
    ids, kind = bd["keys"], bd["type"]
    if kind == "key":
        return [mouse_key_body(ids, bd.get("mod1", 0), bd.get("mod2", 0), bd["ktype"], bd["code"])]
    if kind == "function":
        fn = bd["fn"]
        if fn == FN["press_cpi"]:
            return [mouse_function_body(ids, TOUCH_PRESS, fn, bd.get("data", 0), bd.get("text", "")),
                    mouse_function_body(ids, TOUCH_RELEASE, fn, 0, bd.get("text", ""))]
        return [mouse_function_body(ids, TOUCH_PRESS, fn, bd.get("data", 0), bd.get("text", ""))]
    if kind == "turbo":                      # clique automatico = macro REPEAT com flag
        a = dict(kind=bd["kind"], code=bd["code"], rand=bd.get("rand", 0))
        acts = [dict(a, event="down", delay=bd["down"]), dict(a, event="up", delay=bd["up"])]
        return macro_bodies(ids, "repeat", acts, flags=FLAG_AUTO_CLICK)
    if kind == "macro":
        return macro_bodies(ids, bd["mtype"], bd["actions"], bd.get("toggle", 0), bd.get("end", 0))
    raise ValueError(kind)


class Reader:
    def __init__(self, b, i=0):
        self.b, self.i = b, i

    def u8(self):
        v = self.b[self.i]
        self.i += 1
        return v

    def u16(self):
        v = int.from_bytes(self.b[self.i:self.i + 2], "little")
        self.i += 2
        return v

    def left(self):
        return len(self.b) - self.i


def parse_config(msg):
    """Mensagem de config crua (como o mouse devolve em NOTIFY_CONFIG: [cmd|len][len][tipo]...)
    -> binding dict ou None (add_key_info do JS). Macros APPEND voltam com type=macro_append."""
    if len(msg) < 4 or msg[0] & 0xF != CMD_CONFIG:
        return None
    r = Reader(msg[:(msg[0] << 4 & 0xF00) | msg[1]], 2)
    typ = r.u8()
    if typ not in (CFG_MOUSE_KEY, CFG_MOUSE_FUNCTION, CFG_MACRO, CFG_MACRO_APPEND):
        return None
    n = r.u8()
    if n > 2:
        return None
    ids = [r.u8() for _ in range(n)]
    if typ == CFG_MOUSE_KEY:
        mod1, ktype, code = r.u8(), r.u8(), r.u8()
        mod2 = r.u8() if r.left() else 0
        return dict(keys=ids, type="key", mod1=mod1, mod2=mod2, ktype=ktype, code=code)
    if typ == CFG_MOUSE_FUNCTION:
        touch, fn, data = r.u8(), r.u8(), r.u8()
        if r.left():
            data |= r.u8() << 8
        if r.left():
            r.u8()
        text = ""
        if fn == FN["shell_cmd"] and r.left() >= 2:
            ln = r.u16()
            text = bytes(r.b[r.i:r.i + ln]).decode("latin-1")
        if fn == FN["press_cpi"] and touch != TOUCH_PRESS:
            return dict(keys=ids, type="release")          # metade "soltar" do press_cpi
        return dict(keys=ids, type="function", fn=fn, data=data, text=text)
    mtype, end, cnt = r.u8(), r.u8(), r.u8()
    acts = []
    for _ in range(cnt):
        r.u16(), r.u16()
        rand, _cont, style = r.u16(), r.u16(), r.u8()
        if style != CFG_MOUSE_KEY:
            continue
        kt = r.u8()
        loop = r.u16() if kt & 0x80 else 1
        kt &= 0x7F
        a = dict(rand=rand, loop=loop)
        if kt in (KT_KBD, KT_MKEY, KT_MEDIA):
            a.update(kind={KT_KBD: "kbd", KT_MKEY: "mkey", KT_MEDIA: "media"}[kt], code=r.u8(),
                     event="down" if r.u8() == EV_DOWN else "up")
        elif kt == KT_MOVE:
            b0, b1, b2 = r.u8(), r.u8(), r.u8()
            x, y = b0 | (b1 & 0xF) << 8, b2 | (b1 & 0xF0) << 4
            a.update(kind="move", x=x - 0x1000 if x & 0x800 else x, y=y - 0x1000 if y & 0x800 else y)
        elif kt == KT_POS:
            a.update(kind="pos", x=r.u16(), y=r.u16())
        elif kt in (KT_WHEEL, KT_ACPAN):
            a.update(kind="wheel" if kt == KT_WHEEL else "acpan", code=r.u8() - 0x40)
        a["delay"] = r.u16()
        acts.append(a)
    r.u8()
    flags, toggle = r.u8(), r.u8()
    if flags & FLAG_AUTO_CLICK and len(acts) >= 2:
        a0 = acts[0]
        return dict(keys=ids, type="turbo", kind=a0["kind"], code=a0.get("code", 0),
                    down=a0["delay"], up=acts[1]["delay"], rand=a0.get("rand", 0))
    return dict(keys=ids, type="macro" if typ == CFG_MACRO else "macro_append",
                mtype=MACRO_TYPES[mtype] if mtype < len(MACRO_TYPES) else "press",
                actions=acts, toggle=toggle, end=end)


def merge_configs(raw_msgs):
    """Lista de mensagens cruas de um perfil -> lista de bindings (macros APPEND unidas).
    Vale a PRIMEIRA entrada de cada botao, como no driver oficial (select_mouse_key): visto no
    hardware, o firmware acrescenta por conta propria um clique simples para M1/M2 depois de
    um turbo/macro nesses botoes."""
    out = []
    for m in raw_msgs:
        bd = parse_config(m)
        if bd is None or bd["type"] == "release":
            continue
        if bd["type"] == "macro_append":
            for prev in reversed(out):
                if prev["type"] == "macro" and prev["keys"] == bd["keys"]:
                    prev["actions"] += bd["actions"]
                    break
            continue
        if not any(o["keys"] == bd["keys"] for o in out):
            out.append(bd)
    return out


def save_profile_bodies(index, bindings, current=True):
    """Sequencia do botao "Aplicar e gravar" (mapping-apply-and-onboard): lista de (cmd, corpo).
    current=False: perfil que nao e o editado (o JS termina com 0|1<<8 nesse caso)."""
    seq = [(CMD_CONFIG, bytes([CFG_RESET])), (CMD_ACTION, action_body(ACTION_SAVE_CONFIG, 1 | index << 8))]
    for bd in bindings:
        seq += [(CMD_CONFIG, b) for b in binding_bodies(bd)]
    seq.append((CMD_ACTION, action_body(ACTION_SAVE_CONFIG, 0 if current else 1 << 8)))
    return seq


def apply_only_bodies(bindings):
    """"Aplicar sem gravar": vale ate o mouse reiniciar."""
    seq = [(CMD_CONFIG, bytes([CFG_RESET]))]
    for bd in bindings:
        seq += [(CMD_CONFIG, b) for b in binding_bodies(bd)]
    return seq


def propagate_onboard_switch(profiles, status, index):
    """Regra do driver oficial: se o perfil editado tem tecla de trocar perfil, os outros
    perfis com troca permitida (bit 0x80) que nao tem nenhuma recebem a mesma tecla, para
    que seja possivel voltar. Devolve os indices alterados."""
    changed = []
    if not status[index] & 0x80:
        return changed
    for bd in profiles[index]:
        if not (bd["type"] == "function" and bd["fn"] in FN_ONBOARD):
            continue
        for j, prof in enumerate(profiles):
            if j == index or not status[j] & 0x80:
                continue
            if any(o["type"] == "function" and o["fn"] in FN_ONBOARD for o in prof):
                continue
            profiles[j] = [o for o in prof if o["keys"] != bd["keys"]] + [dict(bd)]
            changed.append(j)
    return sorted(set(changed))


# ---------------------------------------------------------------- modelos
_MODELS = None


MODELS_URL = "https://www.miracletek.net/game/device.php?os=4&v=9&c=0&a=pc-rawmhub.game&ta=pc-rawmhub.game&mac=0&lang=1"
CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "rawm-linux", "devices.json")


def models():
    """Capacidades por modelo: models.json (testados) + lista completa do fabricante, se baixada
    com `rawm.py update-models` (fica no cache do usuario, nao vai no repositorio)."""
    global _MODELS
    if _MODELS is None:
        with open(os.path.join(HERE, "models.json"), encoding="utf-8") as f:
            _MODELS = json.load(f)
        try:
            with open(CACHE, encoding="utf-8") as f:
                _MODELS += json.load(f)
        except (OSError, ValueError):
            pass
    return _MODELS


def update_models():
    import urllib.request
    with urllib.request.urlopen(MODELS_URL, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    if not isinstance(data, list) or not all("product_id" in m for m in data):
        raise SystemExit("resposta inesperada do servidor")
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump(data, f)
    print(f"{len(data)} modelos salvos em {CACHE}")


def model_for(pid, vid=VID):
    for m in models():
        if int(m.get("product_id", "0"), 16) == pid and int(m.get("vendor_id", "0"), 16) == vid:
            return m
    return None


def gaming_only(d):
    return str(d.get("r", "")).startswith("G-")


# ---------------------------------------------------------------- transporte
def list_hidraw():
    """-> [(caminho, pid)] das interfaces vendor 0xFF00 de dispositivos 1915:xxxx."""
    out = []
    for sysdev in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            ue = open(sysdev + "/device/uevent").read()
            desc = open(sysdev + "/device/report_descriptor", "rb").read()
        except OSError:
            continue
        tag = "HID_ID=0003:%08X:" % VID
        if tag in ue and desc.startswith(DESC_PREFIX):
            pid = int(ue.split(tag, 1)[1][:8], 16)
            out.append(("/dev/" + os.path.basename(sysdev), pid))
    return out


def find_hidraw():
    devs = list_hidraw()
    if not devs:
        sys.exit("nenhum receptor/mouse RAWM (1915:xxxx, interface vendor 0xFF00) encontrado")
    wired = [p for p, pid in devs if not (model_for(pid) or {}).get("receiver")]
    return (wired or [devs[0][0]])[0]


class Link:
    """Um /dev/hidrawN. ch=None fala com o proprio dispositivo; ch=0 com o mouse via receptor."""

    def __init__(self, path=None, debug=False):
        self.path = path or find_hidraw()
        self.debug = debug
        try:
            self.fd = os.open(self.path, os.O_RDWR)
        except PermissionError:
            raise SystemExit(f"sem permissao em {self.path}: instale 70-rawm.rules ou use sudo")
        self.buf = {}                       # ch -> bytes pendentes
        self.crc = {}                       # ch -> dispositivo anunciou crc:1

    def close(self):
        os.close(self.fd)

    def send(self, ch, cmd, body=b""):
        for pkt in reports(frame(cmd, body, self.crc.get(ch, False)), ch):
            if self.debug:
                print(f"> {pkt.rstrip(bytes(1)).hex()}", file=sys.stderr)
            os.write(self.fd, b"\0" + pkt)  # report ID 0
            time.sleep(0.03)                # o JS espaca os relatorios em 25 ms

    def send_seq(self, ch, seq):
        for cmd, body in seq:
            self.send(ch, cmd, body)

    def recv(self, timeout):
        """Le relatorios por ate `timeout` s; gera (ch, cmd, corpo)."""
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], left)[0]:
                break
            pkt = os.read(self.fd, PKT_SIZE)
            if self.debug:
                print(f"< {pkt.rstrip(bytes(1)).hex()}", file=sys.stderr)
            yield from self.feed(pkt)

    def feed(self, pkt):
        ch, typ, data = unreport(pkt)
        if typ == PKT_BUFFER_SIZE:          # controle de fluxo do receptor; ignorado
            return
        try:
            msgs, self.buf[ch] = parse_stream(self.buf.get(ch, b"") + data)
        except ValueError as e:
            self.buf[ch] = b""
            print(f"aviso: {e}", file=sys.stderr)
            return
        for cmd, body in msgs:
            yield ch, cmd, body

    def query(self, ch, timeout=3.0, settle=0.6, configs=None):
        """CMD_QUERY -> dict do JSON + notificacoes que chegam em seguida. None se mudo.
        configs: lista que recebe (perfil, mensagem crua) das teclas configuradas."""
        self.buf[ch] = b""
        self.crc[ch] = False
        self.send(ch, CMD_QUERY, q_query())
        d, end, prof = None, time.monotonic() + timeout, None
        while time.monotonic() < end:
            got = False
            for c, cmd, body in self.recv(settle if d is not None else 0.5):
                if c != ch:
                    continue
                got = True
                if cmd == CMD_QUERY_RESULT:
                    d = normalize(json.loads(body.rstrip(b"\0").decode("latin-1")))
                    self.crc[ch] = d.get("crc") == 1
                elif cmd == CMD_NOTIFY and d is not None:
                    t = apply_notify(d, body)
                    if t == N_CONFIG:
                        v = body[1:]
                        if len(v) == 1:
                            prof = None if v[0] == 0xFF else v[0]
                        elif configs is not None and prof is not None:
                            configs.append((prof, bytes(v)))
            if d is not None and not got:
                break
        return d


# ---------------------------------------------------------------- CLI
POLLING = (125, 250, 500, 1000, 2000, 4000, 8000)
# Defaults de reset_device_info (JS 1746): o que o driver oficial enviaria para campos
# que o mouse nao informou. So usados com --js-defaults. cpi/polling/cpi_l nunca tem default.
JS_DEFAULTS = {"light": 0x30, "ob": 0, "pm": 2, "lod": 1, "kd": [8] * 7, "ms": 1, "at": 0,
               "as": 0, "rctrl": 0, "cpi_l_c": [1, 2, 6, 4, 0, 0, 0, 0], "top": 0xFF,
               "battery_levels": [4100, 4000, 3950, 3900, 3850, 3800, 3750, 3700, 3500, 3300, 3100],
               "atp": 1, "ocs": [0x81, 0x82, 0x86, 0x84], "gm_en": 0}
LABELS = [("dn", "modelo"), ("r", "firmware"), ("rc", "firmware (codigo)"), ("hw", "hardware"),
          ("sst", "sensor"), ("battery", "bateria %"), ("chr", "carregando"), ("cpi", "DPI"),
          ("cpi_l", "niveis de DPI"), ("polling", "polling Hz"), ("lod", "LOD"),
          ("ms", "motion sync"), ("as", "angle snapping"), ("at", "angle tuning"),
          ("rctrl", "ripple control"), ("st", "sleep (s)"), ("pm", "power mode"),
          ("kd", "debounce teclas"), ("top", "tx power"), ("rssi", "RSSI"),
          ("oci", "perfil onboard"), ("addr", "MAC")]


def fmt_cpi(v):
    return f"{v & 0xFFFF} x {v >> 16}" if isinstance(v, int) and v > 0xFFFF else v


def show(title, d):
    print(f"[{title}]")
    for k, label in LABELS:
        if k in d:
            v = d[k]
            if k == "cpi":
                v = fmt_cpi(v)
            elif k == "cpi_l":
                v = [fmt_cpi(x) for x in v if x]
            print(f"  {label:18} {v}")
    rest = {k: v for k, v in d.items() if k not in dict(LABELS)}
    if rest:
        print(f"  {'outros':18} {json.dumps(rest)}")


def open_mouse(path=None, debug=False, configs=None):
    """-> (link, ch do mouse, receptor|None, mouse|None)."""
    link = Link(path, debug)
    pid = next((p for d, p in list_hidraw() if d == link.path), 0)
    if (model_for(pid) or {}).get("receiver"):
        rx = link.query(None)
        if rx is None:
            sys.exit("receptor nao respondeu ao query")
        return link, ESB_CH_MOUSE, rx, link.query(ESB_CH_MOUSE, configs=configs)
    return link, None, None, link.query(None, configs=configs)


def get_mouse(link):
    """Compat: receptor + mouse no canal 0."""
    rx = link.query(None)
    if rx is None:
        sys.exit("receptor nao respondeu ao query")
    return rx, link.query(ESB_CH_MOUSE)


def cmd_info(a):
    cfgs = []
    link, ch, rx, m = open_mouse(a.device, a.debug, cfgs)
    if a.json:
        print(json.dumps({"receiver": rx, "mouse": m,
                          "keys": [[p, merge_configs([c])] for p, c in cfgs]}))
    else:
        if rx:
            show("receptor", rx)
        if m:
            show("mouse (cabo)" if ch is None else "mouse (2.4G)", m)
            for p, c in cfgs:
                print(f"  perfil {p}: {merge_configs([c])}")
    if not m:
        print("mouse nao respondeu (dormindo/desligado?): mexa nele e repita", file=sys.stderr)
        sys.exit(2)


def plausible(m):
    """Recusa escrever se a leitura nao parece o estado de um mouse."""
    cpi = m.get("cpi")
    ok = (isinstance(cpi, int) and 50 <= (cpi & 0xFFFF) <= 45000
          and isinstance(m.get("polling"), int) and 50 <= m["polling"] <= 8000
          and isinstance(m.get("cpi_l"), list) and 0 < len(m["cpi_l"]) <= 8)
    if not ok:
        raise ValueError(f"leitura implausivel, nao vou escrever: cpi={cpi} polling={m.get('polling')} "
                         f"cpi_l={m.get('cpi_l')}")


def cmd_set(a):
    key, val = a.key, a.value
    link, ch, _, m = open_mouse(a.device, a.debug)
    if not m:
        sys.exit("mouse nao respondeu (dormindo/desligado?): nada foi escrito")
    try:
        plausible(m)
    except ValueError as e:
        sys.exit(str(e))
    old = m.get(key)
    if old == val and not a.rewrite:
        print(f"{key} ja e {val}; nada enviado (use --rewrite para regravar)")
        return
    if key == "st":
        body = sleep_body(val)
    else:
        state = dict(m, **{key: val})
        missing = [k for k in JS_DEFAULTS if k not in state]
        if missing and not a.js_defaults:
            sys.exit(f"o mouse nao informou {missing}; o pacote MOUSE_PARAM regrava tudo, entao "
                     "nao envio. --js-defaults usa os defaults do driver oficial para esses campos.")
        for k in missing:
            print(f"aviso: {k} = default do JS ({JS_DEFAULTS[k]})", file=sys.stderr)
            state[k] = JS_DEFAULTS[k]
        body = mouse_param_body(state)
    link.send(ch, CMD_CONFIG, body)
    time.sleep(0.5)
    m2 = link.query(ch)
    if not m2:
        sys.exit("FALHA: pacote enviado, mas o mouse nao respondeu a releitura; rode `info`")
    new = m2.get(key)
    print(f"{key}: {old} -> {new}")
    if new != val:
        sys.exit(f"FALHA: pedi {val}, o mouse reporta {new}")
    drift = {k: (m[k], m2.get(k)) for k in m
             if k not in (key, "battery", "chr", "rssi", "_notify") and m2.get(k) != m[k]}
    if drift:
        sys.exit(f"ATENCAO: outros campos mudaram (antes, depois): {drift}")


def sleep_time(s):
    v = int(s)
    if not (10 <= v <= 59 or (60 <= v <= 1800 and v % 60 == 0)):
        raise argparse.ArgumentTypeError("10-59 s, ou multiplo de 60 ate 1800")
    return v


def dpi(s):
    v = int(s)
    if not 50 <= v <= 45000:
        raise argparse.ArgumentTypeError("50-45000")
    return v


def selftest():
    # CRC: crc16_compute do JS e o CRC-16/CCITT-FALSE; vetor de checagem padrao
    assert crc16(b"123456789") == 0x29B1 and crc16(b"") == 0xFFFF
    # send_event_query com timestamp 0x01020304 (sem CRC) e embrulhado (crc_process)
    q = frame(CMD_QUERY, q_query(0x01020304))
    assert q.hex() == "010d03000004030201" + "00000000", q.hex()
    w = frame(CMD_QUERY, q_query(0x01020304), crc=True)
    assert w[:3] == bytes([CMD_CONFIG, 18, CFG_CRC]) and w[5:] == q
    assert w[3] | w[4] << 8 == crc16(q)
    assert frame(CMD_PING, bytes([0, 0])).hex() == "0e040000"
    # relatorios: direto e via canal ESB 0 (capturas reais do envio)
    assert reports(q)[0][:14].hex() == "8d" + q.hex() and len(reports(q)[0]) == 64
    assert reports(q, 0)[0][:15].hex() == "c08d" + q.hex()
    assert [r[1] & 0x3F for r in reports(bytes(85), 0)] == [62, 23]
    assert [r[0] & 0x3F for r in reports(bytes(85))] == [63, 22]
    # resposta real do receptor 1915:2346 (3 relatorios, lixo apos o tamanho declarado)
    cap = ["bfffffffff02a37b2272223a22472d322e302e32222c227263223a342c22646e223a225241574d204853205265636569766572222c227069223a393033302c22",
           "bf7669223a363432312c226d7367223a22222c22636e223a302c226573625f61646472223a226431383564393033356666356539653461636164616561666230",
           "a9623162326233222c226573625f6368223a3235352c226c69676874223a302c22736c6f77223a307d0064393033356666356539653461636164616561666230"]
    buf = b""
    for c in cap:
        ch, typ, data = unreport(bytes.fromhex(c))
        assert ch is None and typ == PKT_EVENT
        buf += data
    msgs, rest = parse_stream(buf)
    assert rest == b"" and len(msgs) == 1 and msgs[0][0] == CMD_QUERY_RESULT
    assert json.loads(msgs[0][1].rstrip(b"\0"))["dn"] == "RAWM HS Receiver"
    assert unreport(bytes.fromhex("c052000c0000" + "00" * 58))[:2] == (0, PKT_BUFFER_SIZE)
    assert parse_stream(buf[:20]) == ([], buf[:20])
    try:
        parse_stream(b"\x00" * 8)
        raise AssertionError("devia falhar")
    except ValueError:
        pass
    # MOUSE_PARAM com os defaults de reset_device_info + polling 1000, montado a mao do JS 3835
    st = dict(JS_DEFAULTS, cpi=1600, polling=1000, cpi_l=[400, 800, 1600, 3200, 0, 0, 0, 0])
    exp = ("15" "4006" "e803" "30" "08" "9001" "2003" "4006" "800c" + "0000" * 4 + "00" "02"
           "00000000" "00" "01" "07" + "08" * 7 + "01000000" "08" "0102060400000000" "ff"
           "0b" "0410a00f6e0f3c0f0a0fd80ea60e740eac0de40c1c0c" "01" "04" "81828684" "00")
    assert mouse_param_body(st).hex() == exp, mouse_param_body(st).hex()
    assert frame(CMD_CONFIG, mouse_param_body(st))[:2].hex() == "0355"
    xy = mouse_param_body(dict(st, cpi=800 | 1600 << 16))
    assert xy[1:3] == b"\0\0" and xy[25:29] == (800 | 1600 << 16).to_bytes(4, "little")
    # notificacoes
    d = {}
    for body in (b"\x00\x40\x06", b"\x01\xe8\x03", b"\x17\x50\x01", b"\x0e\xff", b"\x08\x08\x08",
                 b"\x16\x04\x10\xa0\x0f", b"\x21\x01"):
        apply_notify(d, body)
    assert d == {"cpi": 1600, "polling": 1000, "battery": 80, "chr": 1, "at": -1, "kd": [8, 8],
                 "battery_levels": [4100, 4000], "gm": 1, "gm_en": 1}, d
    try:
        mouse_param_body({"cpi": 800})
        raise AssertionError("devia faltar campo")
    except KeyError:
        pass
    # acao (send_event_action): SAVE_CONFIG perfil 2 = 1|2<<8
    assert action_body(ACTION_SAVE_CONFIG, 1 | 2 << 8).hex() == "3401020000"
    # tecla: M4 (id 13) -> Ctrl+C (send_event_mouse_key: mod1, tipo, codigo, mod2, 0)
    kb = mouse_key_body([13], 0xE0, 0, KT_KBD, 0x06)
    assert kb.hex() == "16010de000060000"
    # o mouse devolve a mensagem com cabecalho; parse_config faz o caminho inverso
    def wrap(body):
        return frame(CMD_CONFIG, body)
    assert parse_config(wrap(kb)) == dict(keys=[13], type="key", mod1=0xE0, mod2=0, ktype=KT_KBD, code=6)
    # funcao: press_cpi 800 com passo 50 -> data 16; vira 2 mensagens (PRESS e RELEASE)
    fb = binding_bodies(dict(keys=[14], type="function", fn=FN["press_cpi"], data=16))
    assert [b.hex() for b in fb] == ["18010e0209100000" "0000", "18010e0309000000" "0000"]
    assert merge_configs([wrap(b) for b in fb]) == [dict(keys=[14], type="function",
                                                         fn=FN["press_cpi"], data=16, text="")]
    sc = mouse_function_body([15], TOUCH_PRESS, FN["shell_cmd"], 0, "gnome-calculator")
    assert parse_config(wrap(sc))["text"] == "gnome-calculator"
    # combinacao (R-Plus): 2 ids
    assert parse_config(wrap(mouse_key_body([14, 10], 0, 0, KT_MKEY, 2)))["keys"] == [14, 10]
    # macro: bytes montados a mao de send_event_config_macro
    acts = [dict(kind="kbd", code=4, event="down", delay=30), dict(kind="kbd", code=4, event="up", delay=40)]
    mb = macro_bodies([15], "press", acts)
    act0 = "0000" "0000" "0000" "0000" "16" "00" "04" "00" "1e00"
    act1 = "0000" "0000" "0000" "0000" "16" "00" "04" "02" "2800"
    assert len(mb) == 1 and mb[0].hex() == "05010f" "00" "00" "02" + act0 + act1 + "00" "00" "00" "00", mb[0].hex()
    p = parse_config(wrap(mb[0]))
    assert p["type"] == "macro" and [(a["code"], a["event"], a["delay"]) for a in p["actions"]] == \
        [(4, "down", 30), (4, "up", 40)]
    # movimento com sinal, posicao, roda e loop
    acts2 = [dict(kind="move", x=-5, y=300, delay=1, loop=3), dict(kind="pos", x=100, y=200, delay=2),
             dict(kind="wheel", code=-2, delay=3), dict(kind="media", code=2, event="down", delay=4)]
    p2 = parse_config(wrap(macro_bodies([16], "toggle_repeat", acts2, toggle_key=11, end_key=12)[0]))
    assert [(a["kind"], a.get("x"), a.get("y"), a.get("code"), a["delay"], a["loop"]) for a in p2["actions"]] == [
        ("move", -5, 300, None, 1, 3), ("pos", 100, 200, None, 2, 1), ("wheel", None, None, -2, 3, 1),
        ("media", None, None, 2, 4, 1)], p2
    assert (p2["mtype"], p2["toggle"], p2["end"]) == ("toggle_repeat", 11, 12)
    # macro longa: 60 acoes -> MACRO (56) + APPEND (4), indice com bit 0x80 no primeiro
    many = [dict(kind="kbd", code=5, event="down", delay=i) for i in range(60)]
    segs = macro_bodies([10], "press", many)
    assert [s[0] for s in segs] == [CFG_MACRO, CFG_MACRO_APPEND] and segs[0][-1] == 0x80 and segs[1][-1] == 1
    mm = merge_configs([wrap(s) for s in segs])
    assert len(mm) == 1 and [a["delay"] for a in mm[0]["actions"]] == list(range(60))
    # turbo: macro REPEAT com flag de auto clique -> volta como turbo
    tb = dict(keys=[10], type="turbo", kind="mkey", code=1, down=20, up=30, rand=5)
    assert merge_configs([wrap(b) for b in binding_bodies(tb)]) == [tb]
    # captura real (perfil 4): turbo em M2 seguido do clique simples que o firmware acrescenta
    real = ["032805010b02000200000000070000001601020028000000000007000000160102023c0000080000",
            "030816010b000102"]
    assert merge_configs([bytes.fromhex(h) for h in real]) == [
        dict(keys=[11], type="turbo", kind="mkey", code=2, down=40, up=60, rand=7)]
    # sequencia de gravacao de perfil
    seq = save_profile_bodies(1, [dict(keys=[13], type="key", mod1=0, mod2=0, ktype=KT_MKEY, code=4)])
    assert seq[0] == (CMD_CONFIG, b"\x03") and seq[1] == (CMD_ACTION, bytes.fromhex("3401010000"))
    assert seq[-1] == (CMD_ACTION, bytes.fromhex("3400000000"))
    assert save_profile_bodies(0, [], current=False)[-1] == (CMD_ACTION, bytes.fromhex("3400010000"))
    # propagacao da tecla de troca de perfil
    sw = dict(keys=[15], type="function", fn=FN["next_onboard"], data=0, text="")
    profs = [[sw], [], [dict(sw, fn=FN["prev_onboard"])], []]
    assert propagate_onboard_switch(profs, [0x81, 0x82, 0x86, 0x04], 0) == [1]
    assert profs[1] == [sw] and profs[3] == []
    # corpos simples
    assert sleep_body(120).hex() == "217800"
    assert color_code_body("blue") == b"\x1fblue" + bytes(12)
    assert esb_addr_body("d185d9035ff5e9e4acadaeafb0b1b2b3", 0, False).hex() == \
        "1cd185d9035ff5e9e4acadaeafb0b1b2b30000"
    # tabela de modelos
    assert model_for(0x234A)["display_name"] == "LEVIATHAN V4" and model_for(0x2346)["receiver"]
    print("selftest ok")


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--device", help="caminho do hidraw (padrao: cabo se houver, senao receptor)")
    p.add_argument("--debug", action="store_true", help="mostra os relatorios HID em hex")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("info", help="mostra receptor, mouse e teclas configuradas")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_info)
    onoff = lambda v: {"on": 1, "off": 0, "1": 1, "0": 0}[v]
    for name, key, typ, hlp in (
            ("set-dpi", "cpi", dpi, "DPI (50-45000)"),
            ("set-polling", "polling", int, "Hz"),
            ("set-lod", "lod", int, "1, 2 ou 3"),
            ("set-motion-sync", "ms", onoff, "on/off"),
            ("set-angle-snapping", "as", onoff, "on/off"),
            ("set-sleep", "st", sleep_time, "segundos (10-59, ou multiplo de 60 ate 1800)")):
        s = sub.add_parser(name, help=hlp)
        kw = {"choices": POLLING} if key == "polling" else {"choices": (1, 2, 3)} if key == "lod" else {}
        s.add_argument("value", type=typ, help=hlp, **kw)
        s.add_argument("--rewrite", action="store_true", help="envia mesmo se o valor ja for o atual")
        s.add_argument("--js-defaults", action="store_true",
                       help="completa campos que o mouse nao informou com os defaults do driver oficial")
        s.set_defaults(fn=cmd_set, key=key)
    sub.add_parser("update-models", help="baixa a lista de modelos do fabricante (para mouses nao testados)"
                   ).set_defaults(fn=lambda a: update_models())
    sub.add_parser("selftest", help="testa CRC e montagem/parse de pacotes").set_defaults(fn=lambda a: selftest())
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
