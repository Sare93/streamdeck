# Stream Deck CYD

Um stream deck caseiro feito com a **ESP32 CYD** (ESP32-2432S028R, a "Cheap Yellow
Display" de 2.8"). A placa fica ligada no PC por USB, que alimenta e comunica ao
mesmo tempo. Um app Python no PC define os botões e executa as ações.

```
┌──────────── Midia ────────────┐
│ Play/  │Anterior│Proxima │ MIC  │
│ Pause  │        │        │      │
├────────┼────────┼────────┼──────┤
│ Vol -  │ Vol +  │Som Mudo│Discord│
├────────┼────────┼────────┼──────┤
│        │        │        │Jogos >│
└───────────────────────────────┘
```

- 4×3 botões por página, até 8 páginas (troque de página tocando nas setas do topo)
- **Ícones** em cada botão: os jogos da Steam usam o ícone oficial, os programas usam
  o ícone do `.exe`, e há uma galeria de ícones do Windows (play, volume, microfone…).
  A CYD guarda os ícones na memória flash, então cada um só é enviado uma vez.
- O botão do microfone fica **vermelho** quando o mic está mutado, mesmo se você
  mutar por outro lugar (o app verifica a cada segundo)
- Botão pisca em vermelho se a ação falhar (ex.: caminho do jogo errado)
- Bolinha no topo: verde = conectado ao PC, vermelha = sem conexão
- Edite o `config.json` com o app rodando: a tela atualiza sozinha

## Estrutura

```
firmware/   código da CYD (PlatformIO)
pc/         app do Windows (Python) + config.json
```

## 1. Gravar o firmware na CYD

1. Instale o [VS Code](https://code.visualstudio.com/) com a extensão **PlatformIO IDE**
   (ou só o PlatformIO Core: `pip install platformio`).
2. Abra a pasta `firmware/` e ligue a CYD na USB.
3. Clique em **Upload** (ou rode `pio run -t upload`).

Ao ligar, a tela deve mostrar **"Aguardando o app do PC..."**.

> **Cores estranhas ou tela branca?** Algumas CYDs (as com 2 portas USB) usam outro
> controlador. Grave com o ambiente `cyd2usb`: `pio run -e cyd2usb -t upload`.
>
> **Placa não aparece no PC?** Instale o driver do
> [CH340](https://www.wch-ic.com/downloads/CH341SER_EXE.html).

## 2. Rodar o editor no PC

Precisa do Python 3.10+.

```powershell
cd pc
pip install -r requirements.txt
python editor.py
```

O **editor** mostra uma prévia da tela da CYD:

- Clique num botão para editar o texto, a cor, o **ícone** e a ação. Arraste para trocar
  de lugar.
- **Trocar ícone** abre a galeria. **Automático** escolhe sozinho (ícone do jogo ou
  programa, ou um que combine com a ação), e dá para usar qualquer imagem do PC
  (`.png`, `.jpg`, `.ico`, `.exe`). Desligue "Mostrar o texto" para o ícone ficar grande.
- Em **Abrir programa / jogo**, escolha o que abrir de três jeitos: pelo arquivo, pela
  lista de **jogos da Steam instalados** ou pela lista de **programas do menu Iniciar**.
- **▶ Testar no PC** executa a ação na hora, sem precisar da CYD.
- **Salvar e enviar para a CYD** atualiza a placa na hora.
- Ao fechar a janela, o app continua rodando na **bandeja do Windows** (perto do
  relógio), atendendo a CYD. Para sair de vez, clique com o botão direito no ícone e
  escolha **Sair**.

O editor encontra a porta da CYD sozinho. Se não encontrar, veja as portas com
`python streamdeck.py --list-ports` e coloque a certa em `"port"` no `config.json`
(ex.: `"COM3"`).

> `streamdeck.py` é a versão sem janela (só o atendimento da CYD, sem editor).
> Use um ou outro, não os dois juntos: só um programa pode usar a porta por vez.

### Iniciar com o Windows

`iniciar.bat` abre o editor escondido na bandeja, sem janela de console. Para
abrir junto com o Windows: aperte `Win+R`, digite `shell:startup` e coloque lá um
**atalho** para o `iniciar.bat`. O log fica em `pc/streamdeck.log`.

## 3. Formato do `pc/config.json`

O editor cuida deste arquivo, mas dá para editar na mão também. Cada página tem um `name` e até 12 `buttons`, da esquerda para a direita e de
cima para baixo. Use `null` para deixar um espaço vazio. `\n` no texto quebra a
linha.

| Ação | Campos | Exemplo |
|---|---|---|
| `media` | `key`: `play_pause`, `next`, `prev`, `stop`, `vol_up`, `vol_down`, `mute`. `repeat` (opcional) | `{"label": "Vol +", "action": "media", "key": "vol_up", "repeat": 2}` |
| `mic_mute` | `muted_label`, `muted_color` (opcionais) | `{"label": "MIC", "action": "mic_mute"}` |
| `open` | `target`: caminho de um .exe ou .lnk, ou um link `steam://`. `args` (opcional) | `{"label": "CS2", "action": "open", "target": "steam://rungameid/730"}` |
| `hotkey` | `keys`: combinação, ex. `ctrl+shift+m`, `alt+f4`, `f13` | `{"label": "Mute Discord", "action": "hotkey", "keys": "ctrl+shift+m"}` |
| `page` | `page`: número da página (começa em 0) | `{"label": "Jogos >", "action": "page", "page": 1}` |

`color` é uma cor hex (`"#5865F2"`). O texto fica preto ou branco
automaticamente, para dar contraste.

Campos opcionais de aparência:

- `"icon"`: sem o campo (ou `"auto"`) o ícone é escolhido automaticamente. `"none"`
  deixa o botão sem ícone, `"glyph:mic"` usa um ícone da galeria (os nomes estão em
  `pc/icons.py`), e um caminho (`"C:\\imagens\\logo.png"`) usa uma imagem do PC.
- `"show_label": false`: esconde o texto e mostra o ícone grande.

Com ícone, o texto vira uma linha só embaixo dele (cabem umas 9 letras), então
prefira nomes curtos.

### Jogos

- **Jogos da Steam:** use `steam://rungameid/<ID>`. O ID está na URL da loja
  (`store.steampowered.com/app/730/...` → `730`). Ou clique com o botão direito
  no jogo na Steam → *Gerenciar* → *Criar atalho na área de trabalho* e use o
  caminho do atalho.
- **Outros jogos:** use o caminho do `.exe` ou de um atalho `.lnk`. Em JSON, a
  barra precisa ser dupla: `"C:\\Games\\Jogo\\jogo.exe"`.
- Variáveis de ambiente funcionam: `%LOCALAPPDATA%`, `%USERPROFILE%`…

No editor, o botão **🎮 Jogo da Steam...** já lista os jogos instalados com o ID
certo.

## Calibração do touch

Se o toque estiver deslocado, ajuste `TOUCH_X_MIN/MAX` e `TOUCH_Y_MIN/MAX` em
`firmware/platformio.ini` e grave de novo. Se o toque estiver espelhado
(tocar na esquerda aciona a direita), troque os valores de MIN e MAX do eixo
correspondente.

## Protocolo serial

Linhas de texto a 460800 baud, campos separados por `|`. Os detalhes estão no
topo de `firmware/src/main.cpp`. Resumindo: o PC envia o layout
(`R`, `P`, `B`, `E`) e um keep-alive (`K`); a placa envia `D|página|botão`
quando um botão é tocado. Cada botão referencia o ícone por um hash; se a placa
não tiver esse ícone na flash, ela pede (`N|hash`) e o PC responde com
`I|hash|w|h|n` seguido dos pixels em RGB565.
