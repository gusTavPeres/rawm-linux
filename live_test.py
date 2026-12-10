#!/usr/bin/env python3
"""Teste ao vivo de cada caminho de escrita, com o mouse conectado (de preferencia no cabo).

Cada teste: le o estado, escreve, rele e confere, e restaura o valor original (conferindo).
Botoes/macros so mexem no ULTIMO perfil (que nao e o ativo) e ele volta como estava.
Nao testa: troca de canal de firmware, pareamento e reset de fabrica (destrutivos).
Uso: python3 live_test.py [--device /dev/hidrawN] [--reboot]
"""
import argparse
import sys
import time

import rawm as R

ap = argparse.ArgumentParser()
ap.add_argument("--device")
ap.add_argument("--reboot", action="store_true", help="tambem testa ACTION_REBOOT no fim")
args = ap.parse_args()

link, ch, rx, m0 = R.open_mouse(args.device)
if not m0:
    sys.exit("mouse nao respondeu")
fails = []


def read(configs=None):
    for _ in range(3):
        d = link.query(ch, timeout=4, settle=0.8, configs=configs)
        if d:
            return d
        time.sleep(1)
    raise SystemExit("mouse parou de responder")


def profiles():
    cf = []
    read(cf)
    out = {}
    for p, msg in cf:
        out.setdefault(p, []).append(msg)
    return {p: R.merge_configs(v) for p, v in out.items()}


def check(name, ok, detail=""):
    print(f"{'OK ' if ok else 'FALHOU'} {name} {detail}")
    if not ok:
        fails.append(name)


def param_test(name, key, val):
    m = read()
    old = m[key]
    link.send(ch, R.CMD_CONFIG, R.mouse_param_body(dict(m, **{key: val})))
    time.sleep(0.5)
    m2 = read()
    drift = {k: (m[k], m2.get(k)) for k in m
             if k not in (key, "battery", "chr", "rssi", "_notify") and m2.get(k) != m[k]}
    check(f"{name}: {old} -> {val}", m2[key] == val and not drift, f"(lido {m2[key]}, outros mudaram: {drift})" if drift or m2[key] != val else "")
    link.send(ch, R.CMD_CONFIG, R.mouse_param_body(dict(m2, **{key: old})))
    time.sleep(0.5)
    m3 = read()
    check(f"{name}: restaurado {old}", m3[key] == old, f"(lido {m3[key]})")


def cfg_test(name, key, body, restore_body, expect):
    m = read()
    old = m.get(key)
    link.send(ch, R.CMD_CONFIG, body)
    time.sleep(0.6)
    got = read().get(key)
    check(f"{name}: {old} -> {expect}", got == expect, f"(lido {got})")
    link.send(ch, R.CMD_CONFIG, restore_body)
    time.sleep(0.6)
    back = read().get(key)
    check(f"{name}: restaurado {old}", back == old, f"(lido {back})")


print(f"conexao: {'cabo' if ch is None else 'receptor'}; perfil ativo {m0.get('oci')}; fw {m0.get('r')}")
kd = m0["kd"]
param_test("debounce", "kd", [((k & 0xF) - 1 if (k & 0xF) > 1 else 2) | (k & 0xF0) for k in kd])
param_test("LOD", "lod", 1 if m0["lod"] != 1 else 2)
param_test("angle tuning", "at", 5 if m0["at"] != 5 else -5)
param_test("glass mode", "gm_en", 1 - m0["gm_en"])
param_test("motion sync", "ms", 1 - m0["ms"])
param_test("DPI atual", "cpi", 1650 if m0["cpi"] != 1650 else 1700)
param_test("DPI X/Y", "cpi", 800 | 1600 << 16)
param_test("niveis de DPI", "cpi_l", [400, 800, 1600, 3200, 6400, 0, 0, 0])
param_test("cores dos niveis", "cpi_l_c", [7, 2, 6, 4, 0, 0, 0, 0])
# LED: o mouse so aceita mudanca de luz com LED_FLAG (0x08), que ele nao devolve na leitura
m = read()
lt = m["light"]
link.send(ch, R.CMD_CONFIG, R.mouse_param_body(dict(m, light=(lt ^ R.LED_AUTO_OFF) | R.LED_FLAG)))
time.sleep(0.5)
got = read()["light"]
check(f"LED: {lt} -> {lt ^ R.LED_AUTO_OFF}", got == lt ^ R.LED_AUTO_OFF, f"(lido {got})")
link.send(ch, R.CMD_CONFIG, R.mouse_param_body(dict(read(), light=lt | R.LED_FLAG)))
time.sleep(0.5)
got = read()["light"]
check(f"LED: restaurado {lt}", got == lt, f"(lido {got})")
m = read()
link.send(ch, R.CMD_CONFIG, R.mouse_param_body(dict(m, light=lt ^ R.LED_AUTO_OFF)))   # sem flag: ignorado
time.sleep(0.5)
got = read()["light"]
check("LED sem flag e ignorado (outros envios nao mexem na luz)", got == lt, f"(lido {got})")
param_test("status dos perfis", "ocs", [m0["ocs"][0]] + [s ^ 0x80 for s in m0["ocs"][1:]])
param_test("wireless turbo", "top", 0 if m0["top"] else 8)
param_test("power saving", "atp", 1 - m0["atp"])
param_test("power mode", "pm", 3 if m0["pm"] != 3 else 2)
param_test("polling", "polling", 1000 if m0["polling"] != 1000 else 2000)
cfg_test("sleep", "st", R.sleep_body(120 if m0["st"] != 120 else 90), R.sleep_body(m0["st"]),
         120 if m0["st"] != 120 else 90)
cfg_test("cor da carcaca", "co", R.color_code_body("black" if m0.get("co") != "black" else "white"),
         R.color_code_body(m0.get("co", "black")), "black" if m0.get("co") != "black" else "white")
if m0.get("hc", 0xFF) != 0xFF:
    m = read()
    link.send_seq(ch, [(R.CMD_CONFIG, R.cfg_body(R.CFG_SET_AUTO_HOP, 0)), (R.CMD_CONFIG, R.cfg_body(R.CFG_SET_RF_CHN, 40))])
    time.sleep(0.6)
    m2 = read()
    check("canal fixo 40", m2.get("hc") == 0 and m2.get("rf_ch") == 40, f"(hc={m2.get('hc')} rf={m2.get('rf_ch')})")
    seq = [(R.CMD_CONFIG, R.cfg_body(R.CFG_SET_RF_CHN, m["rf_ch"]))]
    seq.append((R.CMD_CONFIG, R.cfg_body(R.CFG_SET_AUTO_HOP, m["hc"])))
    link.send_seq(ch, seq)
    time.sleep(0.6)
    m3 = read()
    check("canal restaurado", m3.get("hc") == m["hc"] and m3.get("rf_ch") == m["rf_ch"], f"(hc={m3.get('hc')} rf={m3.get('rf_ch')})")

# ---- botoes, no ultimo perfil
p0 = profiles()
last = m0.get("ocn", 1) - 1
if last == m0.get("oci"):
    print("ultimo perfil e o ativo: pulando testes de botoes")
else:
    orig = p0.get(last, [])
    new = [b for b in orig if b["keys"] not in ([14], [15], [16], [14, 10], [11], [12])]
    new += [
        dict(keys=[14], type="key", mod1=0xE0, mod2=0xE1, ktype=R.KT_KBD, code=0x06),             # Ctrl+Shift+C
        dict(keys=[15], type="macro", mtype="toggle_repeat", toggle=15, end=16, actions=[
            dict(kind="kbd", code=0x04, event="down", delay=25, loop=1, rand=0),
            dict(kind="kbd", code=0x04, event="up", delay=35, loop=1, rand=0),
            dict(kind="move", x=-12, y=34, delay=5, loop=3, rand=0),
            dict(kind="wheel", code=-2, delay=10, loop=1, rand=0),
            dict(kind="mkey", code=1, event="down", delay=20, loop=1, rand=0),
            dict(kind="mkey", code=1, event="up", delay=20, loop=1, rand=0),
            dict(kind="media", code=2, event="down", delay=10, loop=1, rand=0),
            dict(kind="media", code=2, event="up", delay=10, loop=1, rand=0)]),
        dict(keys=[16], type="function", fn=R.FN["press_cpi"], data=8, text=""),               # 400 DPI sniper
        dict(keys=[14, 10], type="function", fn=R.FN["shell_cmd"], data=0, text="gnome-calculator"),
        dict(keys=[11], type="turbo", kind="mkey", code=2, down=40, up=60, rand=7),
        dict(keys=[12], type="key", mod1=0, mod2=0, ktype=R.KT_WHEEL, code=0x40 + 3),
    ]
    big = dict(keys=[16, 10], type="macro", mtype="press", toggle=0, end=0, actions=[
        dict(kind="kbd", code=0x04 + i % 26, event="down" if i % 2 == 0 else "up", delay=i, loop=1, rand=0)
        for i in range(70)])                                                               # 2 pacotes (APPEND)
    new.append(big)
    link.send_seq(ch, R.save_profile_bodies(last, new, current=False))
    time.sleep(1.0)
    p1 = profiles()

    def norm(lst):
        return sorted(lst, key=lambda b: b["keys"])
    got = norm(p1.get(last, []))
    want = norm(new)
    check(f"perfil {last + 1}: gravar {len(new)} mapeamentos e reler", got == want)
    if got != want:
        for g, w in zip(got, want):
            if g != w:
                print("   lido:", g, "\n   pedi:", w)
        print("   qtd lido", len(got), "pedi", len(want))
    others_ok = all(norm(p1.get(p, [])) == norm(p0.get(p, [])) for p in p0 if p != last)
    check("outros perfis intactos", others_ok)
    link.send_seq(ch, R.save_profile_bodies(last, orig, current=False))
    time.sleep(1.0)
    p2 = profiles()
    check(f"perfil {last + 1}: restaurado", norm(p2.get(last, [])) == norm(orig))
    # gravar um perfil tambem o ativa: regrava o perfil ativo original (identico) para voltar a ele
    act = m0.get("oci", 0)
    link.send_seq(ch, R.save_profile_bodies(act, p0.get(act, []), current=True))
    time.sleep(1.0)
    p3 = profiles()
    mm = read()
    check(f"perfil ativo de volta ao {act + 1}, com o mesmo mapeamento",
          mm.get("oci") == act and norm(p3.get(act, [])) == norm(p0.get(act, [])), f"(oci={mm.get('oci')})")

# ---- receptor
if rx is not None or ch is None:
    rlinks = [(p, pid) for p, pid in R.list_hidraw() if (R.model_for(pid) or {}).get("receiver")]
    if rlinks:
        rl = R.Link(rlinks[0][0]) if ch is None else link
        r0 = rl.query(None)
        if r0:
            nv = (r0.get("light", 0) + 1) % 3
            rl.send(None, R.CMD_CONFIG, R.cfg_body(R.CFG_LIGHT, nv))
            time.sleep(0.5)
            r1 = rl.query(None)
            check(f"LED do receptor {r0.get('light')} -> {nv}", r1 and r1.get("light") == nv, f"(lido {r1 and r1.get('light')})")
            rl.send(None, R.CMD_CONFIG, R.cfg_body(R.CFG_LIGHT, r0.get("light", 0)))
            time.sleep(0.5)
            r2 = rl.query(None)
            check("LED do receptor restaurado", r2 and r2.get("light") == r0.get("light"))

# ---- estado final igual ao inicial
mf = read()
diff = {k: (m0[k], mf.get(k)) for k in m0 if k not in ("battery", "chr", "rssi", "_notify") and mf.get(k) != m0[k]}
check("estado final igual ao inicial", not diff, str(diff))

if args.reboot:
    link.send(ch, R.CMD_ACTION, R.action_body(R.ACTION_REBOOT, 0))
    print("reboot enviado")

print(f"\n{len(fails)} falha(s)" + (f": {fails}" if fails else ""))
sys.exit(1 if fails else 0)
