# Protocolo RAWM (receptor 1915:2346) — notas

Fonte: web driver oficial desofuscado (`lib.pretty.js`; números de linha entre parênteses).
Cada item está marcado **[HW]** (visto no hardware em 2026-11-15, receptor "RAWM HS Receiver"
fw G-2.0.2) ou **[JS]** (só leitura do código, nunca exercitado).
## Atualização 2026-12-09 (porte completo, tudo [HW] pelo cabo USB, `live_test.py` + `gui_test.py` sem falhas)
- **Cabo USB**: o mouse no cabo é 1915:234a, mesma interface vendor (nº 2, 0xFF00), mesmo protocolo,
  sem o prefixo de canal `0xC0|ch` (como o receptor). Precisa da regra udev para 234a também.
- **Leitura dos botões**: logo após a resposta do query o mouse envia NOTIFY 0x14 em sequência:
  `[perfil]` (1 byte), depois cada mensagem de config crua do perfil (`[0x03|len][len][tipo]...`,
  igual ao que se envia), próximo `[perfil]`..., e `[0xFF]` no fim. Os 4 perfis vêm juntos (~0,5 s).
- **Gravar perfil** (`save_profile_bodies`): CONFIG_RESET; ACTION_SAVE_CONFIG `1|perfil<<8`; configs;
  ACTION_SAVE_CONFIG `0` (perfil editado) ou `0x100` (outros). **Gravar um perfil o torna o ativo**
  (`oci` muda) — igual ao driver oficial; para voltar, regravar o perfil anterior com o mesmo conteúdo.
- **Turbo/macro em M1/M2**: o firmware acrescenta sozinho, depois, um clique simples para o botão
  (`030816010b000102`, formato curto). Vale a PRIMEIRA entrada de cada botão (como o JS).
- **LED**: o campo `light` do MOUSE_PARAM só é aplicado com `LED_FLAG` (0x08); a leitura nunca
  traz o flag. Sem o flag o mouse ignora a luz, então os demais envios não mexem nela.
- Confirmados no hardware: debounce (`kd`, nibble baixo = pressionar, alto = soltar), LOD 1-3,
  angle tuning ±, glass mode, motion sync, DPI, DPI X/Y (`x | y<<16`), níveis e cores, status dos
  perfis (`ocs`: bit 7 = pode trocar, bits 0-2 = cor), wireless turbo (`top` 8/0), economia (`atp`),
  modo de energia (`pm` 2↔3), polling 8000↔1000, sleep (0x21), cor da carcaça (0x1F), canal fixo
  (0x32=0 + 0x23=40) e volta ao salto automático, LED do receptor (0x12 ao receptor), tecla com 2
  modificadores, macro com todos os tipos de ação, macro de 70 ações (MACRO + MACRO_APPEND),
  turbo, DPI enquanto pressionado, comando (shell_cmd com texto), camada R-Plus (2 ids).
- Não exercitados (de propósito): troca de canal de firmware (reinicia), pareamento (SET_ESB_ADDR),
  reset de fábrica (ACTION_RESTORE), reboot. O NOTIFY 0x1E (botão de comando apertado) não foi visto.

Atualização 2026-11-15, mouse acordado (LEVIATHAN V4, fw G-1.2.0, PAW3950, anuncia `crc:1`): `info`, `set-sleep` (60→120→60), `set-dpi 800 --rewrite` e `set-lod` (2→1→2) funcionaram no hardware, com CRC, sem outros campos mudarem. `set-polling`, `set-motion-sync` e `set-angle-snapping` usam o mesmo pacote MOUSE_PARAM mas não foram exercitados.

## Transporte
- Interface HID vendor: usage page 0xFF00, relatórios de 64 bytes IN/OUT, sem report ID
  (no hidraw, escreve-se 65 bytes: `00` + relatório). Interface USB nº 2. **[HW]**
- Byte 0 do relatório: tipo nos 2 bits altos, tamanho `n` nos 6 baixos.
  - `0x80|n` + `n` bytes: pedaço do fluxo de mensagens (até 63 bytes). **[HW]** nos dois sentidos.
  - `0xC0|canal` na frente: relatório endereçado ao dispositivo sem fio daquele canal ESB
    (mouse = canal 0); segue `0x80|n` + até 62 bytes (`send_client_data`, 3645). Envio **[HW]**
    (o receptor aceita), resposta do mouse **[JS]**.
  - `0x40|n` (PACKET_TYPE_BUFFER_SIZE): controle de fluxo. Recebido **[HW]** uma vez:
    `c0 52 000c0000 ... 000c0000` = canal 0, livre 3072 (bytes 1-4 LE), total 3072 (bytes 15-18).
    O JS só usa isso em receptores `limit_memory` (flag que vem do servidor do fabricante);
    o rawm.py ignora e apenas espaça os relatórios em 30 ms (o JS usa 25 ms).
- Os bytes além de `n` não são zerados pelo receptor (lixo do buffer anterior). **[HW]**

## Mensagens (dentro do fluxo)
- Enviada: `[cmd | (len>>4 & 0xF0)] [len & 0xFF] corpo...` — `len` inclui os 2 bytes do
  cabeçalho; cmd no nibble baixo (`crc_process`, 3720). **[HW]** para CMD_QUERY.
- Recebida: igual, mas precedida de `FF FF FF FF` (`parse_cmd`, 4382). **[HW]**
- CRC: se o JSON do dispositivo traz `"crc":1`, cada mensagem enviada é embrulhada em
  `[CMD_CONFIG|..][len+5][0x24][crc lo][crc hi] + mensagem original`, com CRC-16/CCITT-FALSE
  (init 0xFFFF, `crc16_compute`, 3712) sobre a mensagem original. **[JS]** — o receptor não
  anuncia `crc`, então nunca foi usado no hardware.

## Comandos usados
| cmd | corpo | status |
|---|---|---|
| CMD_QUERY 0x1 | `03 00 00` + unix time u64 LE (OS_PC=3) | **[HW]** receptor; mouse sem resposta |
| CMD_QUERY_RESULT 0x2 | JSON ASCII, opcionalmente terminado em `00` | **[HW]** receptor |
| CMD_NOTIFY 0xB | `[tipo] dados` (tabela em `NOTIFY` no rawm.py; `parse_cmd`) | **[JS]** |
| CMD_PING 0xE | `[flag] 00` | enviado **[HW]**, sem resposta (mouse mudo) |
| CMD_CONFIG 0x3 / MOUSE_PARAM 0x15 | ver abaixo | **[JS]** |
| CMD_CONFIG 0x3 / SET_SLEEP_TIME 0x21 | segundos u16 LE (UI: 10-59 s ou 1-30 min) | **[JS]** |

Resposta real do receptor ao query:
`{"r":"G-2.0.2","rc":4,"dn":"RAWM HS Receiver","pi":9030,"vi":6421,"msg":"","cn":0,"esb_addr":"d185…b3","esb_ch":255,"light":0,"slow":0}`

Chaves do JSON que o JS entende (`parse_device_info`, 2421) **[JS]**: `r` firmware, `rc`, `hw`,
`battery`, `chr`, `addr`, `cn`, `cpi` (u32; Y nos 16 bits altos quando X≠Y), `polling`,
`light`, `cpi_l`, `cpi_l_c`, `ob`, `pm`, `dn`, `pi`, `vi`, `lod`, `lod_c`, `kd`, `ms`, `at`
(int8), `as`, `rctrl`, `top`, `atp`, `co`, `st`, `rf_ch`, `crc`, `gm` (valor ou [modo, habilitado]),
`ocn`, `oci`, `ocs`, `ec`, `dgom`, `wired`, `sst`, `lbn`, `hc`, `slow`.

## MOUSE_PARAM (0x15) — `send_event_mouse_param`, 3835 **[JS]**
Um único pacote regrava todos os parâmetros; o driver oficial muda um campo na cópia local e
reenvia tudo. Não há "salvar" depois (ACTION_SAVE_CONFIG_TO_FDS só aparece no fluxo de teclas).

```
15
cpi u16 (0 se cpi > 0xFFFF)      polling u16      light u8
n_niveis u8 + niveis u16[n]      (só `00` se algum nível > 0xFFFF)
onboard u8   power_mode u8
cpi u32 (0 se coube em 16 bits)
`00`  (ou n u8 + niveis u32[n] se algum nível > 0xFFFF)
lod u8
n u8 + key_delay u8[n]
motion_sync u8  angle_tuning i8  angle_snapping u8  ripple_control u8
n u8 + cor_nivel u8[n] (& 7)
tx_power u8
n u8 + battery_levels u16[n]
auto_tx_power u8
n u8 + onboard_status u8[n]
glass_mode_enabled u8
```
Com os defaults do JS são 85 bytes de mensagem → 2 relatórios (62 + 23) no canal 0.

## Dúvidas em aberto
1. Quais campos o mouse realmente devolve no JSON/notificações. O JS completa o que faltar com
   defaults (`reset_device_info`, 1746), inclusive `battery_levels` (curva de tensão) e `top`.
   O rawm.py recusa escrever se faltar campo, a não ser com `--js-defaults`.
2. Faixa de DPI, taxas de polling e LODs válidos por modelo vêm de
   `miracletek.net/game/device.php` (não consultado). O CLI usa limites genéricos.
3. `limit_memory`: se este receptor exigir o controle de fluxo por BUFFER_SIZE, o segundo
   relatório do MOUSE_PARAM pode precisar esperar o relatório `0x40`. Não verificado.
4. O query envia a hora do host ao dispositivo (como o driver oficial); efeito desconhecido.
5. Firmware do receptor começa com `G-`, que o JS trata como "gaming only mode"; só leitura,
   nada foi alterado.

## Fora do escopo de propósito
Firmware/DFU, reset de fábrica/config, pareamento, endereço ESB, canal RF, auto hop, gaming
only, macros e remapeamento de teclas não estão implementados.
