#!/usr/bin/env python3
"""Teste da interface com o mouse de verdade: mexe nos widgets como o usuario, espera a
releitura do mouse e confere; restaura tudo. Botoes so no ultimo perfil (depois reativa o
perfil original). Uso: python3 gui_test.py"""
import copy
import sys
import time

import rawm_gui as G
from gi.repository import GLib

R = G.R
fails = []


def check(name, ok, detail=""):
    print(f"{'OK ' if ok else 'FALHOU'} {name} {detail}", flush=True)
    if not ok:
        fails.append(name)


def script(win):
    n0 = 0

    def fresh(timeout=6):
        """espera um estado novo vindo do mouse (depois de uma escrita)"""
        nonlocal n0
        start = win._states
        t = time.monotonic()
        while time.monotonic() - t < timeout:
            yield 0.2
            if win._states > start and time.monotonic() - t > 1.2:
                break
        n0 = win._states

    while win.m is None or not win.dev_profiles:
        yield 0.3
    yield 1.5
    m0 = copy.deepcopy(win.m)
    p0 = copy.deepcopy(win.dev_profiles)
    print("conectado:", "cabo" if win.wired else "receptor", "perfil ativo", m0.get("oci"), flush=True)

    # LOD
    t = 0 if m0["lod"] != 1 else 1
    win.lod_row.set_selected(t)
    yield from fresh()
    check("LOD pela interface", win.m["lod"] == t + 1, f"(lido {win.m['lod']})")
    win.lod_row.set_selected(m0["lod"] - 1)
    yield from fresh()
    check("LOD restaurado", win.m["lod"] == m0["lod"])

    # debounce de todos os botoes
    win.kd_sel.set_selected(0)
    win.kd_down.set_value(5)
    yield from fresh()
    check("debounce 5 ms em todos", all(k & 0xF == 5 for k in win.m["kd"]), str(win.m["kd"]))
    win.kd_down.set_value(m0["kd"][0] & 0xF)
    yield from fresh()
    check("debounce restaurado", win.m["kd"] == m0["kd"], str(win.m["kd"]))

    # nivel de DPI
    lv = [i for i, v in enumerate(m0["cpi_l"]) if v and v != m0["cpi"]][0]
    win.use_level(lv)
    yield from fresh()
    check("usar nivel de DPI", win.m["cpi"] == m0["cpi_l"][lv], f"(lido {win.m['cpi']})")
    win.dpi_x.set_value(m0["cpi"])
    yield from fresh()
    check("DPI pelo campo", win.m["cpi"] == m0["cpi"])

    # luz
    win.light_off.set_active(not (m0["light"] & R.LED_AUTO_OFF))
    yield from fresh()
    yield 1.0
    check("apagar LED automaticamente", ((win.m["light"] & ~R.LED_FLAG) ^ m0["light"]) == R.LED_AUTO_OFF, f"(lido {win.m['light']})")
    win.light_off.set_active(bool(m0["light"] & R.LED_AUTO_OFF))
    yield from fresh()
    check("LED restaurado", win.m["light"] == m0["light"])

    # dormir
    win.sleep_scale.set_value(61)
    yield from fresh(8)
    check("dormir 2 min", win.m["st"] == 120, f"(lido {win.m['st']})")
    win.sleep_scale.set_value(win.sleep_to_scale(m0["st"]))
    yield from fresh(8)
    check("dormir restaurado", win.m["st"] == m0["st"])

    # perfil: permitir troca e cor (ultimo perfil)
    last = m0["ocn"] - 1
    win.prof_row.set_selected(last)
    yield 0.3
    win.prof_allow.set_active(not (m0["ocs"][last] & 0x80))
    yield from fresh()
    check("perfil: permitir troca", (win.m["ocs"][last] ^ m0["ocs"][last]) == 0x80, str(win.m["ocs"]))
    win.prof_allow.set_active(bool(m0["ocs"][last] & 0x80))
    yield from fresh()
    check("perfil restaurado", win.m["ocs"] == m0["ocs"])

    # botoes pela janela de edicao (ultimo perfil)
    if last != m0.get("oci"):
        res = {}
        d = G.BindingDialog(win, [14], "teste", None, lambda bd: res.setdefault("bd", bd))
        d.type_row.set_selected(2)
        d.key_row.set_selected([n for n, _ in G.K.KBD_KEYS].index("A"))
        d.mod_checks[0].set_active(True)
        d.finish()
        check("dialogo: Ctrl+A", res["bd"] == dict(keys=[14], type="key", mod1=0xE0, mod2=0, ktype=R.KT_KBD, code=0x04), str(res))
        win.edit_prof = last
        win.edit[last] = [b for b in win.edit[last] if b["keys"] != [14]] + [res["bd"]]
        res2 = {}
        d = G.BindingDialog(win, [15], "teste", None, lambda bd: res2.setdefault("bd", bd))
        d.type_row.set_selected(7)
        d.actions = [dict(kind="kbd", code=0x05, event="down", delay=20), dict(kind="kbd", code=0x05, event="up", delay=20)]
        d.finish()
        win.edit[last] = [b for b in win.edit[last] if b["keys"] != [15]] + [res2["bd"]]
        res3 = {}
        d = G.BindingDialog(win, [16], "teste", None, lambda bd: res3.setdefault("bd", bd))
        d.type_row.set_selected(5)
        d.fn_row.set_selected([k for _, k in G.FN_LABELS].index("press_cpi"))
        d.fn_dpi.set_value(400)
        d.finish()
        check("dialogo: DPI sniper 400", res3["bd"]["data"] * win.cpi_step(press=True) == 400, str(res3))
        win.edit[last] = [b for b in win.edit[last] if b["keys"] != [16]] + [res3["bd"]]
        want = copy.deepcopy(win.edit[last])
        win.dirty = True
        win.save_profile(True)
        yield from fresh(10)
        yield 1.0
        got = win.dev_profiles.get(last, [])
        key = lambda b: str(b["keys"])
        check("gravar perfil pela interface e reler", sorted(got, key=key) == sorted(want, key=key),
              f"\n   lido {got}\n   pedi {want}" if sorted(got, key=key) != sorted(want, key=key) else "")
        check("perfil gravado ficou ativo", win.m.get("oci") == last, f"(oci={win.m.get('oci')})")
        # restaura o ultimo perfil e reativa o original
        win.edit[last] = copy.deepcopy(p0.get(last, []))
        win.save_profile(True)
        yield from fresh(10)
        act = m0.get("oci", 0)
        win.edit_prof = act
        win.edit[act] = copy.deepcopy(p0.get(act, []))
        win.save_profile(True)
        yield from fresh(10)
        yield 1.0
        same = all(sorted(win.dev_profiles.get(p, []), key=key) == sorted(p0.get(p, []), key=key) for p in p0)
        check("perfis restaurados e perfil ativo original", same and win.m.get("oci") == act, f"(oci={win.m.get('oci')})")

    # LED do receptor
    if win.rx is not None:
        r0 = win.rx.get("light", 0)
        win.rx_light.set_selected((r0 + 1) % 3)
        yield from fresh()
        yield 1.0
        check("LED do receptor", win.rx.get("light") == (r0 + 1) % 3, f"(lido {win.rx.get('light')})")
        win.rx_light.set_selected(r0)
        yield from fresh()
        yield 1.0
        check("LED do receptor restaurado", win.rx.get("light") == r0)

    diff = {k: (m0[k], win.m.get(k)) for k in m0 if k not in ("battery", "chr", "rssi", "_notify") and win.m.get(k) != m0[k]}
    check("estado final igual ao inicial", not diff, str(diff))
    print(f"\n{len(fails)} falha(s)" + (f": {fails}" if fails else ""), flush=True)


def main():
    app = G.App()
    gen = None

    def step():
        nonlocal gen
        win = app.get_active_window()
        if win is None:
            return True
        if gen is None:
            gen = script(win)
        try:
            delay = next(gen)
        except StopIteration:
            app.quit()
            return False
        except Exception:
            import traceback
            traceback.print_exc()
            fails.append("excecao")
            app.quit()
            return False
        GLib.timeout_add(int(delay * 1000), step)
        return False

    orig_on_state = G.Window.on_state

    def counting(self, s):
        self._states = getattr(self, "_states", 0) + 1
        orig_on_state(self, s)
    G.Window.on_state = counting
    G.Window._states = 0
    GLib.timeout_add(500, step)
    app.run([])
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
