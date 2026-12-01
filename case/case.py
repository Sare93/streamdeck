"""
Case StreamDeck CYD (ESP32-2432S028R) - estilo "placa + suporte traseiro".

Duas pecas impressas:
  - frente : moldura da tela + paredes laterais. O CYD parafusa por baixo dela.
             Imprime com a face da tela na mesa.
  - traseira: tampa traseira da placa + suporte (pe) com bateria 2x18650,
             TP4056 (USB-C pra tras) e a chave. Imprime em pe, como fica na mesa.

Fechamento: 2 pinos embaixo (na frente) + 2 parafusos M3x10 auto-atarraxantes
em cima, por tras. Nada de parafuso na face da tela.

Montagem:
  1. TP4056 em pe no trilho (cola quente), USB-C encaixada no furo de tras.
  2. Chave no rebaixo da parede de tras (cola quente).
  3. Bateria e booster entram pela abertura da tampa traseira.
  4. CYD na frente por heat staking: os 4 pinos passam pelos furos da placa;
     derreta a ponta de cada pino com o ferro de solda (~220 C) formando uma
     "cabeca de cogumelo" (ou cubra com cola quente).
  5. Encaixa os pinos de baixo, fecha e aperta os 2 parafusos de cima.

Rodar:  python case.py    -> STEP e STL em ./out
Revisao: python ~/.claude/skills/product-design/scripts/review.py case.py
Medidas em mm. Confira as marcadas com (MEDIR).
"""
import math
from pathlib import Path
import cadquery as cq

# ---------------- forma ----------------
TILT = 58.0          # angulo da tela em relacao a mesa (graus)
WALL = 2.4           # paredes
BEZ_T = 2.4          # espessura da face (moldura)
R_FACE = 7.0         # raio dos cantos da placa
EDGE = 1.2           # arredondamento das bordas
SIDE_MARGIN = 9.0    # espaco lateral (pinos/parafusos) ao lado do CYD
V_ATT = 50.0         # onde o topo do pe encosta nas costas da placa (mm, ao longo da tela)
REAR_CHAMFER = 6.0   # chanfro 45 graus na quina de cima/tras do pe

# ---------------- CYD ----------------
CYD_W, CYD_H = 86.0, 50.0
CYD_HOLE_DX, CYD_HOLE_DY = 78.0, 42.0   # (MEDIR) entre centros dos furos
CYD_DISP_T = 4.5     # (MEDIR) da frente da PCB ate a face da tela
CYD_BACK_T = 7.0     # componentes atras da PCB
WIN_W, WIN_H = 58.5, 44.5        # janela (area ativa 57.6 x 43.2 + folga) - ajustado na peca impressa
# A area visivel do LCD NAO fica no centro da PCB: conferido na peca impressa, a janela
# ficou perfeita deslocada 2.75 mm para -X (esquerda olhando a tela de frente).
WIN_OFF_X, WIN_OFF_Y = -2.75, 0.0
GLASS_W, GLASS_H = 70.0, 51.0    # contorno do vidro (rebaixo) - continua centrado na PCB
GLASS_OFF_X, GLASS_OFF_Y = 0.0, 0.0
GLASS_RECESS = 0.8
STAKE_D = 2.6        # pino de heat staking (furo do CYD ~3.0-3.2) (MEDIR furo)
STAKE_L = 3.0        # quanto o pino passa da PCB (material p/ a cabeca derretida)

# ---------------- bateria / TP4056 / chave ----------------
BAT_L, BAT_W, BAT_T = 70.0, 38.5, 20.0
TP_L, TP_W = 28.5, 18.0           # TP4056 fica EM PE num trilho (deixa o pe estreito)
TP_USB_W, TP_USB_H = 9.4, 3.6
TP_ZONE = 8.4                      # largura do corredor do TP4056 (placa + componentes)
USB_PLUG_W, USB_PLUG_H = 13.0, 7.5
SW_SLOT_W, SW_SLOT_H = 10.0, 4.4   # (MEDIR) curso da alavanca
SW_BODY_W, SW_BODY_H = 13.5, 7.0   # (MEDIR) corpo da chave
SW_BODY_DEPTH = 1.2
SW_Z = 29.0                        # centro da chave acima da mesa (acima da bateria)

# ---------------- fixacao ----------------
BOSS_D = 7.0
PILOT = 2.6          # M3 auto-atarraxante
CLEAR = 3.4
HEAD_D = 6.2
PIN_D, PIN_L = 3.0, 2.2

# ---------------- derivadas ----------------
a = math.radians(TILT)
T = BEZ_T + (CYD_DISP_T - GLASS_RECESS) + 1.6 + CYD_BACK_T + 1.0 + WALL   # espessura da placa
W = CYD_W + 2 * SIDE_MARGIN + 2 * WALL
L = CYD_H + 2 * WALL + 8.0
LIFT = T * math.cos(a) - 0.6      # canto traseiro-inferior da placa apoia na mesa (base plana)
JOINT = -T + WALL                 # plano de separacao frente/traseira (no sistema da placa)

# checagem: as torres/pinos do CYD nao podem invadir o vidro da tela
for _sx in (-1, 1):
    _gap = (CYD_HOLE_DX / 2 - 3.0) - (_sx * GLASS_OFF_X + GLASS_W / 2)
    assert _gap >= 0.5, f"torre do CYD invade o vidro em {-_gap:.1f} mm - confira GLASS_OFF_X / GLASS_W / CYD_HOLE_DX"
    # a janela tem que ficar dentro do rebaixo do vidro (sobra de moldura por dentro)
    _rim = (GLASS_W / 2 + _sx * GLASS_OFF_X) - (WIN_W / 2 + 1.3 + _sx * WIN_OFF_X)
    assert _rim >= 0.5, f"janela + chanfro passa do rebaixo do vidro em {-_rim:.1f} mm - confira WIN_OFF_X / WIN_W"

BOSS_U = (WALL + SIDE_MARGIN / 2, W - WALL - SIDE_MARGIN / 2)
BOSS_V_BOT = WALL + BOSS_D / 2 + 0.6
BOSS_V_TOP = L - WALL - BOSS_D / 2 - 0.6


def slab_to_world(s):
    """Sistema da placa: u=X, v=subindo pela tela, w=normal pra fora (w=0 = face)."""
    return s.rotate((0, 0, 0), (1, 0, 0), TILT).translate((0, 0, LIFT))


def sw(v, w):
    """ponto (v, w) da placa -> (y, z) do mundo"""
    return (v * math.cos(a) - w * math.sin(a), v * math.sin(a) + w * math.cos(a) + LIFT)


def rrect(w, h, r, z0, z1, cx=None, cy=None):
    cx = W / 2 if cx is None else cx
    cy = L / 2 if cy is None else cy
    return (cq.Workplane("XY").workplane(offset=z0).center(cx, cy)
            .rect(w, h).extrude(z1 - z0).edges("|Z").fillet(r))


def box(x0, x1, y0, y1, z0, z1):
    return cq.Workplane("XY").box(x1 - x0, y1 - y0, z1 - z0, centered=False).translate((x0, y0, z0))


def try_fillet(s, sel, r):
    try:
        return s.edges(sel).fillet(r)
    except Exception:
        return s


# ---------------- geometria do pe (perfil YZ no mundo) ----------------
Y0, Z0 = sw(0, -T)                          # canto traseiro-inferior da placa
BAT_Y0 = Y0 + (WALL + BAT_T + 1.0) / math.tan(a) + WALL / math.sin(a) + 1.5
Y_R = BAT_Y0 + BAT_W + 1.0 + WALL           # parede de tras
# topo do pe plano (vira "ponte" na impressao) + chanfro 45 graus atras
Y_ATT, Z_ATT = sw(V_ATT, -T)
H_R = Z_ATT - REAR_CHAMFER                  # altura da parede de tras (vertical)
Y_FLOOR = Y0 + max(0.0, -Z0) / math.tan(a)  # onde as costas da placa tocam a mesa
STAND_PTS = [(Y_FLOOR, 0.0), (Y_R, 0.0), (Y_R, H_R), (Y_R - REAR_CHAMFER, Z_ATT), (Y_ATT, Z_ATT)]
STAND_IN_W = 1.0 + BAT_L + 0.8 + 1.6 + TP_ZONE      # largura interna do pe
SX0 = (W - STAND_IN_W) / 2 - WALL                   # pe mais estreito que a placa:
SX1 = W - SX0                                       # deixa livres os parafusos de tras
IX0, IX1 = SX0 + WALL, SX1 - WALL
BAT_X0 = IX0 + 1.0
TP_XP = IX1 - 3.0                  # face dos componentes da placa do TP4056
TP_USB_X = TP_XP - 1.6             # centro da USB-C
TP_Z0 = WALL + 0.5                 # borda de baixo da placa
TP_USB_Z = TP_Z0 + TP_W / 2
SW_X = BAT_X0 + BAT_L - 12.0       # chave perto da USB-C


# =====================================================================
def make_front():
    """No sistema da placa (w=0 face da tela)."""
    shell = rrect(W, L, R_FACE, JOINT, 0)
    shell = try_fillet(shell, ">Z", EDGE)
    cav = rrect(W - 2 * WALL, L - 2 * WALL, R_FACE - WALL, JOINT - 1, -BEZ_T)
    shell = shell.cut(cav)

    cu, cv = W / 2, L / 2
    wx, wy = cu + WIN_OFF_X, cv + WIN_OFF_Y
    shell = shell.cut(box(wx - WIN_W / 2, wx + WIN_W / 2, wy - WIN_H / 2, wy + WIN_H / 2, -BEZ_T - 1, 1))
    cham = (cq.Workplane("XY").workplane(offset=-1.2).center(wx, wy).rect(WIN_W, WIN_H)
            .workplane(offset=1.3).rect(WIN_W + 2.6, WIN_H + 2.6).loft())
    shell = shell.cut(cham)
    gx, gy = cu + GLASS_OFF_X, cv + GLASS_OFF_Y
    shell = shell.cut(box(gx - GLASS_W / 2, gx + GLASS_W / 2, gy - GLASS_H / 2, gy + GLASS_H / 2,
                          -BEZ_T - 0.01, -BEZ_T + GLASS_RECESS))

    st_h = CYD_DISP_T - GLASS_RECESS
    for sx in (-1, 1):
        for sy in (-1, 1):
            p = (cu + sx * CYD_HOLE_DX / 2, cv + sy * CYD_HOLE_DY / 2)
            st = cq.Workplane("XY").workplane(offset=-BEZ_T - st_h).center(*p).circle(3.0).extrude(st_h + 0.5)
            pin = (cq.Workplane("XY").workplane(offset=-BEZ_T - st_h).center(*p).circle(STAKE_D / 2)
                   .extrude(-(1.6 + STAKE_L)).faces("<Z").chamfer(0.4))
            st = st.union(pin)
            shell = shell.union(st)

    outer = rrect(W, L, R_FACE, JOINT - 5, 0)
    for u in BOSS_U:
        for v, top in ((BOSS_V_BOT, False), (BOSS_V_TOP, True)):
            b = cq.Workplane("XY").workplane(offset=JOINT).center(u, v).circle(BOSS_D / 2).extrude(-JOINT - BEZ_T + 0.1)
            shell = shell.union(b.intersect(outer))
            if top:
                shell = shell.cut(cq.Workplane("XY").workplane(offset=JOINT - 0.1).center(u, v).circle(PILOT / 2).extrude(10))
            else:
                shell = shell.union(cq.Workplane("XY").workplane(offset=JOINT).center(u, v).circle(PIN_D / 2).extrude(-PIN_L)
                                    .faces("<Z").chamfer(0.4))
    return shell


def make_rear():
    """No mundo (como fica na mesa)."""
    # tampa traseira da placa
    plate = rrect(W, L, R_FACE, -T, JOINT)
    plate = try_fillet(plate, "<Z", EDGE)
    for u in BOSS_U:
        plate = plate.cut(cq.Workplane("XY").workplane(offset=-T - 1).center(u, BOSS_V_TOP).circle(CLEAR / 2).extrude(T))
        plate = plate.cut(cq.Workplane("XY").workplane(offset=-T - 0.01).center(u, BOSS_V_TOP)
                          .circle(HEAD_D / 2).workplane(offset=(HEAD_D - CLEAR) / 2).circle(CLEAR / 2).loft())
        plate = plate.cut(cq.Workplane("XY").workplane(offset=-T - 1).center(u, BOSS_V_BOT).circle((PIN_D + 0.35) / 2).extrude(T))
    opening = box(IX0 + 1.0, IX1 - 1.0, 3.5, V_ATT, -T - WALL - 2.0, JOINT + 0.01)
    opening = try_fillet(opening, "|Z", 3.0)
    rear = slab_to_world(plate)

    # pe
    prof = cq.Workplane("YZ").polyline(STAND_PTS).close()
    stand = prof.extrude(SX1 - SX0).translate((SX0, 0, 0))
    stand = try_fillet(stand, "|X and >Y", 4.0)
    cav = (cq.Workplane("YZ").polyline(STAND_PTS).close().offset2D(-WALL)
           .extrude(SX1 - SX0 - 2 * WALL).translate((SX0 + WALL, 0, 0)))
    # topo da abertura fica no nivel do teto do pe (vira parte da ponte, sem balanco)
    opening = slab_to_world(opening).intersect(box(-50, W + 50, -50, 200, -50, Z_ATT - WALL))
    rear = rear.union(stand).cut(cav).cut(opening)
    rear = rear.cut(box(-50, W + 50, -50, 200, -50, 0))   # base plana

    # batentes da bateria
    rear = rear.union(box(BAT_X0 + BAT_L + 0.8, BAT_X0 + BAT_L + 2.4, BAT_Y0 + 6, BAT_Y0 + BAT_W - 6, WALL, WALL + 6))
    rear = rear.union(box(BAT_X0 + 10, BAT_X0 + BAT_L - 10, BAT_Y0 - 2.4, BAT_Y0 - 0.8, WALL, WALL + 5))

    # trilho do TP4056 (placa em pe, USB-C encostada na parede de tras)
    ty1, ty0 = Y_R - WALL, Y_R - WALL - TP_L
    rail = box(TP_XP - 1.5, IX1, ty0 + 2, ty1, WALL, WALL + 3.0)
    rail = rail.cut(box(TP_XP - 0.2, TP_XP + 1.8, ty0, ty1 + 1, TP_Z0, 50))
    rail = rail.cut(box(TP_XP - 2, TP_XP - 0.2, ty0, ty1 + 1, TP_Z0 + 1.0, 50))  # lado dos componentes mais baixo
    rear = rear.union(rail)

    # USB-C (vertical) + rebaixo pro plug + chave
    usb = box(TP_USB_X - (TP_USB_H + 0.8) / 2, TP_USB_X + (TP_USB_H + 0.8) / 2, Y_R - WALL - 1, Y_R + 1,
              TP_USB_Z - (TP_USB_W + 0.8) / 2, TP_USB_Z + (TP_USB_W + 0.8) / 2)
    rear = rear.cut(try_fillet(usb, "|Y", 1.2))
    plug = box(TP_USB_X - USB_PLUG_H / 2, TP_USB_X + USB_PLUG_H / 2, Y_R - 1.2, Y_R + 1,
               TP_USB_Z - USB_PLUG_W / 2, TP_USB_Z + USB_PLUG_W / 2)
    rear = rear.cut(try_fillet(plug, "|Y", 2.5))
    rear = rear.cut(try_fillet(box(SW_X - SW_SLOT_W / 2, SW_X + SW_SLOT_W / 2, Y_R - WALL - 1, Y_R + 1,
                                   SW_Z - SW_SLOT_H / 2, SW_Z + SW_SLOT_H / 2), "|Y", 1.0))
    rear = rear.cut(box(SW_X - SW_BODY_W / 2, SW_X + SW_BODY_W / 2, Y_R - WALL - 0.01, Y_R - WALL + SW_BODY_DEPTH,
                        SW_Z - SW_BODY_H / 2, SW_Z + SW_BODY_H / 2))

    return rear


# ---------------- interface p/ a skill de revisao ----------------
HIDE_FOR_INTERIOR = ["frente"]
ALLOWED_CONTACTS = [("frente", "cyd"), ("tela", "cyd"),    # torres do CYD passam dentro do bloco simplificado
                    ("traseira", "tp4056")]  # trilho pega so 1 mm da borda da placa


def parts():
    return {"frente": slab_to_world(make_front()), "traseira": make_rear()}


def dummies():
    cyd_t = (CYD_DISP_T - GLASS_RECESS) + 1.6 + CYD_BACK_T
    cyd = box(W / 2 - CYD_W / 2, W / 2 + CYD_W / 2, L / 2 - CYD_H / 2, L / 2 + CYD_H / 2, -BEZ_T - cyd_t, -BEZ_T)
    glass = box(W / 2 + GLASS_OFF_X - GLASS_W / 2, W / 2 + GLASS_OFF_X + GLASS_W / 2,
                L / 2 + GLASS_OFF_Y - GLASS_H / 2, L / 2 + GLASS_OFF_Y + GLASS_H / 2,
                -BEZ_T - (CYD_DISP_T - GLASS_RECESS) + 0.05, -BEZ_T + GLASS_RECESS - 0.05)
    return {
        "tela": slab_to_world(glass),
        "cyd": slab_to_world(cyd),
        "bateria": box(BAT_X0, BAT_X0 + BAT_L, BAT_Y0, BAT_Y0 + BAT_W, WALL, WALL + BAT_T),
        "tp4056": box(TP_XP - 3.5, TP_XP + 1.6, Y_R - WALL - TP_L, Y_R - WALL, TP_Z0, TP_Z0 + TP_W),
        "chave": box(SW_X - SW_BODY_W / 2, SW_X + SW_BODY_W / 2, Y_R - WALL - 7, Y_R - WALL, SW_Z - SW_BODY_H / 2, SW_Z + SW_BODY_H / 2),
        "chave_de_fenda": slab_to_world(cq.Workplane("XY").workplane(offset=-T - 80).center(BOSS_U[0], BOSS_V_TOP)
                                        .circle(2.5).extrude(80)),
    }


def printables():
    front = make_front().rotate((0, 0, 0), (1, 0, 0), 180).translate((0, L, 0))
    return {"frente": front, "traseira": make_rear()}


if __name__ == "__main__":
    out = Path(__file__).parent / "out"
    out.mkdir(exist_ok=True)
    for f in out.glob("streamdeck_case_*"):
        f.unlink()
    pr = printables()
    for n, s in pr.items():
        cq.exporters.export(s, str(out / f"streamdeck_case_{n}.step"))
        cq.exporters.export(s, str(out / f"streamdeck_case_{n}.stl"), tolerance=0.02, angularTolerance=0.1)
    p = parts()
    asm = (cq.Assembly().add(p["frente"], name="frente", color=cq.Color(0.12, 0.12, 0.13))
           .add(p["traseira"], name="traseira", color=cq.Color(0.2, 0.2, 0.22)))
    asm.export(str(out / "streamdeck_case_montagem.step"))
    print(f"Placa {W:.1f} x {L:.1f} x {T:.1f} mm, tela a {TILT} graus | "
          f"profundidade total {Y_R:.1f} mm | altura {sw(L, 0)[1]:.1f} mm")
