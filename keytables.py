"""Tabelas de teclas: codigos HID (o que o mouse recebe) <-> nomes <-> keycode evdev (captura)."""

# (nome, uso HID, keycode evdev) - mesma lista de teclas do driver oficial (pc_key_manager_init)
_KBD = [("Esc", 0x29, 1)]
_KBD += [(str(n), 0x1E + n - 1, 2 + n - 1) for n in range(1, 10)] + [("0", 0x27, 11)]
_KBD += [(c, 0x04 + i, ev) for i, (c, ev) in enumerate(zip(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    (30, 48, 46, 32, 18, 33, 34, 35, 23, 36, 37, 38, 50, 49, 24, 25, 16, 19, 31, 20, 22, 47, 17, 45, 21, 44)))]
_KBD += [(f"F{n}", 0x3A + n - 1, (59 + n - 1) if n <= 10 else (87 + n - 11)) for n in range(1, 13)]
_KBD += [("` ~", 0x35, 41), ("- _", 0x2D, 12), ("= +", 0x2E, 13), ("Backspace", 0x2A, 14),
         ("Tab", 0x2B, 15), ("[ {", 0x2F, 26), ("] }", 0x30, 27), ("\\ |", 0x31, 43),
         ("Caps Lock", 0x39, 58), ("; :", 0x33, 39), ("' \"", 0x34, 40), ("Enter", 0x28, 28),
         (", <", 0x36, 51), (". >", 0x37, 52), ("/ ?", 0x38, 53), ("Espaço", 0x2C, 57),
         ("Ctrl esq.", 0xE0, 29), ("Shift esq.", 0xE1, 42), ("Alt esq.", 0xE2, 56), ("Super esq.", 0xE3, 125),
         ("Ctrl dir.", 0xE4, 97), ("Shift dir.", 0xE5, 54), ("Alt dir.", 0xE6, 100), ("Super dir.", 0xE7, 126),
         ("Menu", 0x65, 127), ("Print Screen", 0x46, 99), ("Scroll Lock", 0x47, 70), ("Pause", 0x48, 119),
         ("Insert", 0x49, 110), ("Home", 0x4A, 102), ("Page Up", 0x4B, 104), ("Delete", 0x4C, 111),
         ("End", 0x4D, 107), ("Page Down", 0x4E, 109), ("→", 0x4F, 106), ("←", 0x50, 105),
         ("↓", 0x51, 108), ("↑", 0x52, 103), ("Num Lock", 0x53, 69), ("Num /", 0x54, 98),
         ("Num *", 0x55, 55), ("Num -", 0x56, 74), ("Num +", 0x57, 78), ("Num Enter", 0x58, 96)]
_KBD += [(f"Num {n}", 0x59 + n - 1, ev) for n, ev in zip(range(1, 10), (79, 80, 81, 75, 76, 77, 71, 72, 73))]
_KBD += [("Num 0", 0x62, 82), ("Num .", 0x63, 83)]

KBD_KEYS = [(n, h) for n, h, _ in _KBD]               # ordem da lista na interface
KBD_NAME = {h: n for n, h, _ in _KBD}
EVDEV_TO_HID = {ev: h for _, h, ev in _KBD}

# modificadores aceitos em mod1/mod2 (versao esquerda, como o driver oficial grava)
MODS = [("Ctrl", 0xE0), ("Shift", 0xE1), ("Alt", 0xE2), ("Super", 0xE3)]
MOD_NAME = {0xE0: "Ctrl", 0xE1: "Shift", 0xE2: "Alt", 0xE3: "Super",
            0xE4: "Ctrl", 0xE5: "Shift", 0xE6: "Alt", 0xE7: "Super"}

# botoes do mouse (MOUSE_KEY_TYPE_MKEY, codigo 1-8)
MOUSE_BUTTONS = [("Clique esquerdo", 1), ("Clique direito", 2), ("Clique do meio", 3),
                 ("Voltar (M4)", 4), ("Avançar (M5)", 5), ("Botão 6", 6), ("Botão 7", 7), ("Botão 8", 8)]
MOUSE_NAME = dict((c, n) for n, c in MOUSE_BUTTONS)

# teclas de midia (MOUSE_KEY_TYPE_MEDIA, indice a partir de 1 na ordem do driver)
MEDIA = ["Mudo", "Volume +", "Volume -", "Tocar/Pausar", "Parar", "Faixa anterior", "Próxima faixa",
         "E-mail", "Calculadora", "Meu computador", "Pesquisa web", "Página inicial web",
         "Atualizar página", "Parar página", "Avançar página", "Voltar página"]
MEDIA_KEYS = [(n, i + 1) for i, n in enumerate(MEDIA)]
MEDIA_NAME = {i + 1: n for i, n in enumerate(MEDIA)}


def selftest():
    hids = [h for _, h, _ in _KBD]
    evs = [e for _, _, e in _KBD]
    assert len(hids) == len(set(hids)) and len(evs) == len(set(evs)), "codigo duplicado"
    assert EVDEV_TO_HID[30] == 0x04 and EVDEV_TO_HID[44] == 0x1D and EVDEV_TO_HID[16] == 0x14  # A, Z, Q
    assert EVDEV_TO_HID[88] == 0x45 and EVDEV_TO_HID[11] == 0x27                               # F12, 0
    assert KBD_NAME[0x28] == "Enter" and len(MEDIA_KEYS) == 16


if __name__ == "__main__":
    selftest()
    print("keytables ok")
