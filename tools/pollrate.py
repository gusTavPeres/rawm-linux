#!/usr/bin/env python3
"""pollrate.py - mede a taxa real de relatorios e o jitter de um mouse no Linux (qualquer mouse).

Le o evdev (/dev/input/eventN) e usa o carimbo de tempo do kernel em cada SYN_REPORT
(um por relatorio HID com movimento). Mexa o mouse em circulos rapidos e continuos.
Uso:  sudo python3 pollrate.py [dispositivo] [-t segundos] [--csv arquivo]
Sem dispositivo: lista os mouses e usa o primeiro RAWM (ou o primeiro mouse).
"""
import argparse
import glob
import os
import select
import statistics
import struct
import sys
import time

EV_FMT = "llHHi"                      # struct input_event (64 bits): sec, usec, type, code, value
EV_SIZE = struct.calcsize(EV_FMT)
EV_SYN, EV_REL, SYN_REPORT = 0, 2, 0


def mice():
    """-> [(caminho, nome)] dos dispositivos com eixo relativo (mouses)."""
    out = []
    for d in sorted(glob.glob("/sys/class/input/event*")):
        try:
            name = open(d + "/device/name").read().strip()
            rel = int(open(d + "/device/capabilities/rel").read().split()[-1], 16)
        except (OSError, ValueError, IndexError):
            continue
        if rel & 0b11:                    # REL_X e REL_Y
            out.append(("/dev/input/" + os.path.basename(d), name))
    return out


def stats(ts):
    """Carimbos (s, crescentes, so relatorios com movimento) -> dict com taxa e jitter.
    Intervalos > 5x a mediana viram "pausas" (mouse parado) e saem das contas de jitter."""
    if len(ts) < 3:
        return None
    iv = [b - a for a, b in zip(ts, ts[1:])]
    med = statistics.median(iv)
    moving = [x for x in iv if x <= 5 * med]
    pauses = len(iv) - len(moving)
    mv = sorted(moving)
    pct = lambda p: mv[min(len(mv) - 1, int(p / 100 * len(mv)))]
    nominal = 1 / med if med > 0 else 0
    return dict(reports=len(ts), rate_hz=len(moving) / sum(moving) if sum(moving) else 0,
                nominal_hz=nominal, median_us=med * 1e6, mean_us=statistics.fmean(moving) * 1e6,
                stdev_us=statistics.pstdev(moving) * 1e6, p1_us=pct(1) * 1e6, p99_us=pct(99) * 1e6,
                max_us=mv[-1] * 1e6, pauses=pauses,
                late=sum(1 for x in moving if x > 1.5 * med))


def report(s):
    print(f"relatórios com movimento: {s['reports']}  (pausas ignoradas: {s['pauses']})")
    print(f"taxa medida: {s['rate_hz']:.0f} Hz   (pelo intervalo mediano: {s['nominal_hz']:.0f} Hz)")
    print(f"intervalo: mediana {s['median_us']:.1f} µs · média {s['mean_us']:.1f} µs · desvio {s['stdev_us']:.1f} µs")
    print(f"           p1 {s['p1_us']:.1f} µs · p99 {s['p99_us']:.1f} µs · máx {s['max_us']:.1f} µs")
    print(f"atrasados (>1,5× mediana): {s['late']} ({100 * s['late'] / max(1, s['reports']):.2f}%)")


def measure(path, seconds):
    ts = []
    pending = False
    fd = os.open(path, os.O_RDONLY)
    end = time.monotonic() + seconds
    try:
        while (left := end - time.monotonic()) > 0:
            if not select.select([fd], [], [], left)[0]:
                break
            data = os.read(fd, EV_SIZE * 64)
            for i in range(0, len(data) - EV_SIZE + 1, EV_SIZE):
                sec, usec, typ, code, _ = struct.unpack_from(EV_FMT, data, i)
                if typ == EV_REL:
                    pending = True
                elif typ == EV_SYN and code == SYN_REPORT and pending:
                    ts.append(sec + usec / 1e6)
                    pending = False
    finally:
        os.close(fd)
    return ts


def selftest():
    # 8 kHz perfeito com uma pausa de 1 s no meio
    ts = [i * 125e-6 for i in range(8000)] + [2 + i * 125e-6 for i in range(8000)]
    s = stats(ts)
    assert abs(s["rate_hz"] - 8000) < 1 and s["pauses"] == 1 and s["late"] == 0, s
    # 1 kHz com jitter alternado de 100 µs
    ts, t = [], 0.0
    for i in range(2000):
        t += 0.0009 if i % 2 else 0.0011
        ts.append(t)
    s = stats(ts)
    assert abs(s["rate_hz"] - 1000) < 1 and 99 < s["stdev_us"] < 101, s
    assert stats([0.0, 1.0]) is None
    print("selftest ok")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("device", nargs="?")
    ap.add_argument("-t", "--time", type=float, default=5)
    ap.add_argument("--csv", help="salva os carimbos de tempo (s) para análise")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    devs = mice()
    path = a.device
    if not path:
        for p, n in devs:
            print(f"  {p}  {n}")
        rawm = [p for p, n in devs if "rawm" in n.lower() or "leviathan" in n.lower()]
        path = (rawm or [p for p, _ in devs] or [None])[0]
        if not path:
            sys.exit("nenhum mouse encontrado")
    name = dict(devs).get(path, path)
    print(f"\nmedindo {path} ({name}) por {a.time:g} s: mexa o mouse em círculos rápidos AGORA")
    try:
        ts = measure(path, a.time)
    except PermissionError:
        sys.exit("sem permissão: rode com sudo (ou entre no grupo input)")
    if a.csv:
        with open(a.csv, "w") as f:
            f.writelines(f"{t:.6f}\n" for t in ts)
    s = stats(ts)
    if not s:
        sys.exit("poucos relatórios: o mouse não se mexeu?")
    report(s)


if __name__ == "__main__":
    main()
