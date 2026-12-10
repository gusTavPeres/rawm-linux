# rawm-linux

*Native Linux configurator for RAWM mice (GTK4/libadwaita + CLI). Unofficial, not affiliated with RAWM.*

Configurador nativo para mouses RAWM no Linux, testado com o **LEVIATHAN V4** e o **RAWM HS
Receiver**. Fala direto com o microcontrolador do mouse pela interface HID vendor, com o mesmo
protocolo do RAWM Hub oficial, reconstruído por engenharia reversa do driver web para
interoperabilidade (detalhes em [`PROTOCOLO.md`](PROTOCOLO.md)). Só Python 3 e GTK4/libadwaita
do sistema, sem dependências extras, sem Wine.

## Instalar
```sh
git clone https://github.com/gusTavPeres/rawm-linux && cd rawm-linux
sudo cp 70-rawm.rules /etc/udev/rules.d/ && sudo udevadm control --reload && sudo udevadm trigger -s hidraw
# atalho no menu de aplicativos
sed "s|@DIR@|$PWD|" rawm-hub.desktop > ~/.local/share/applications/io.github.gustavtperes.RawmHub.desktop
```
Dependências (Ubuntu/Debian): `python3-gi gir1.2-gtk-4.0 gir1.2-adw-1` (libadwaita ≥ 1.5).

## Usar
- Interface: `python3 rawm_gui.py` (`--debug` mostra os pacotes HID).
- Linha de comando: `python3 rawm.py info`, `set-dpi`, `set-polling`, `set-lod`, `set-sleep`,
  `set-motion-sync`, `set-angle-snapping`.
- Funciona pelo cabo USB ou pelo receptor 2.4G; com os dois conectados, o cabo tem prioridade.
- Outro modelo RAWM: `python3 rawm.py update-models` baixa a tabela de capacidades do fabricante
  para `~/.cache/rawm-linux/` (só os modelos de `models.json` foram testados).

## O que a interface faz
| Aba | Funções |
|---|---|
| Desempenho | DPI (X/Y separados, até 8 níveis com cor), polling (lista ou livre), modo de desempenho, LOD, motion sync, angle snapping, ripple control, correção de ângulo, modo vidro, debounce por botão (pressionar e soltar) |
| Botões | 4 perfis (troca permitida, cor), camada R-Plus, remapear para botão do mouse, atalho de teclado (com captura), mídia, roda, funções (DPI enquanto pressionado, trocar perfil, comando/site…), turbo e macros (gravação do teclado) |
| Iluminação | LED do mouse (ciclo, cor fixa, cor do DPI, apagar sozinho) e LED do receptor |
| Sistema | Wireless turbo, canal de rádio, economia de energia, tempo para dormir, canal de firmware, pareamento, reinício, reset de fábrica |

Gravar os botões de um perfil também o torna o perfil ativo (igual ao app oficial).

## Ferramentas
- `tools/pollrate.py`: mede a taxa real de relatórios e o jitter de **qualquer** mouse pelo evdev
  (`sudo python3 tools/pollrate.py -t 5` e mexer o mouse em círculos).

## Fora do escopo
Atualização de firmware (risco de inutilizar o mouse) e scripts Lua (o LEVIATHAN V4 não tem).

## Testes
- `python3 rawm.py selftest`, `python3 keytables.py`, `python3 tools/pollrate.py --selftest`: sem hardware.
- `python3 live_test.py`: com o mouse; escreve, relê e restaura cada configuração (botões só no
  último perfil, que depois volta como estava, e o perfil ativo original é reativado).
- `python3 gui_test.py`: o mesmo, mexendo nos widgets da interface.

## Licença
MIT. RAWM é marca do respectivo fabricante; este projeto não tem relação com ele.
