"""
MatchBot — Caja / Punto de venta del club (todo en un sistema).

El club opera 100% en MatchBot: canchas, clases, salón y la tiendita/bar.
  - Productos: catálogo simple (nombre, precio, categoría).
  - Ventas: ticket de productos + forma de pago (efectivo/débito/transferencia/crédito).
  - Las canchas/clases cobradas (desde "Por cobrar") entran como venta origen 'cancha'.
  - Corte del día: suma todo por FORMA DE PAGO y por ORIGEN, y se imprime/guarda PDF.

Tablas: store_products, caja_sales, caja_cortes.
"""
import logging
import os
import json
from datetime import datetime, timedelta

from db.database import execute

logger = logging.getLogger("matchbot.caja")
OFFSET = int(os.getenv("CLUB_UTC_OFFSET", "-6"))

FORMAS = [("efectivo", "Efectivo"), ("debito", "Débito"),
          ("transferencia", "Transferencia"), ("credito", "Crédito")]
FORMA_LBL = dict(FORMAS)
# El monedero NO es dinero que entra a la caja hoy (el cliente ya lo pagó al recargar).
# Se registra aparte para explicar por qué el total vendido es mayor al efectivo+tarjeta recibido.
MONEDERO = "monedero"
MONEDERO_LBL = "Monedero (saldo)"
SOURCE_LBL = {"tienda": "Tienda / Bar", "cancha": "Canchas", "clase": "Clases", "salon": "Salón"}


DEFAULT_PRODUCTS = [
    ("Agua", 20, "Bebida"), ("Agua mineral 600ml", 30, "Bebida"), ("Bohemia", 35, "Bebida"),
    ("Coca 600ml", 30, "Bebida"), ("Coca lata Zero", 25, "Bebida"), ("Coca light", 25, "Bebida"),
    ("Electro Suerox", 30, "Bebida"), ("Fuze Tea", 30, "Bebida"),
    ("Gatorade/Powerade 600ml", 30, "Bebida"), ("Gatorade/Powerade litro", 40, "Bebida"),
    ("Monster", 45, "Bebida"), ("Seltzer", 35, "Bebida"), ("Tecate", 30, "Bebida"),
    ("Topo Chico / Schweppes", 35, "Bebida"),
    ("Cancha estudiantes", 50, "Cancha"), ("Cancha normal", 125, "Cancha"), ("Cancha promo", 100, "Cancha"),
    ("Amstel", 35, "Cerveza"), ("Carta Blanca", 30, "Cerveza"), ("Coors", 30, "Cerveza"),
    ("Indio", 35, "Cerveza"), ("Michelob", 35, "Cerveza"),
    ("Galletas", 20, "Comida"), ("Papas", 25, "Comida"),
    ("Adidas Match Light 2026", 1790, "Palas"), ("Adidas RX Series 2026", 2850, "Palas"),
    ("Bullpadel Vertex 05 W Cloud", 6060, "Palas"), ("Bullpadel Wonder", 5950, "Palas"),
    ("Bullpadel XPlo 2025 Martin Di Nenno", 4280, "Palas"), ("Head Radical Team Light 2026", 3400, "Palas"),
    ("Head Zephyr Pro", 2450, "Palas"), ("Nox AT10 Pro Cup SOFT by A. Tapia", 4990, "Palas"),
    ("Siux Beat Hybrid 2026", 2499, "Palas"), ("Siux Diablo GO 4", 2720, "Palas"),
    ("Siux Electra Elite 6 2026", 4150, "Palas"), ("Siux Valkiria Elite 2 2026", 6599, "Palas"),
    ("Grip", 75, "Pro Shop"), ("Pelota Head", 200, "Pro Shop"), ("Pelota padel", 180, "Pro Shop"),
    ("Protector de pala", 150, "Pro Shop"), ("Protector pala", 150, "Pro Shop"),
]


def ensure_tables():
    execute("""CREATE TABLE IF NOT EXISTS store_products (
        id SERIAL PRIMARY KEY, name TEXT, price NUMERIC(10,2) DEFAULT 0,
        category TEXT, stock NUMERIC(10,2) DEFAULT 0, active BOOLEAN DEFAULT TRUE,
        created_at TIMESTAMP DEFAULT NOW())""")
    try:
        execute("ALTER TABLE store_products ADD COLUMN IF NOT EXISTS stock NUMERIC(10,2) DEFAULT 0")
    except Exception:
        pass
    execute("""CREATE TABLE IF NOT EXISTS caja_sales (
        id SERIAL PRIMARY KEY, total NUMERIC(10,2) DEFAULT 0, forma_pago TEXT,
        source TEXT DEFAULT 'tienda', ref TEXT, vendedor TEXT, items_json TEXT,
        corte_id INT, created_at TIMESTAMP DEFAULT NOW())""")
    execute("""CREATE TABLE IF NOT EXISTS caja_cortes (
        id SERIAL PRIMARY KEY, opened_at TIMESTAMP, closed_at TIMESTAMP DEFAULT NOW(),
        closed_by TEXT, totals_json TEXT, total NUMERIC(10,2) DEFAULT 0)""")
    for col, ddl in (("efectivo_esperado", "NUMERIC(10,2) DEFAULT 0"),
                     ("efectivo_contado", "NUMERIC(10,2) DEFAULT 0"),
                     ("diferencia", "NUMERIC(10,2) DEFAULT 0"),
                     ("n_ventas", "INT DEFAULT 0"),
                     ("notas", "TEXT")):
        try:
            execute(f"ALTER TABLE caja_cortes ADD COLUMN IF NOT EXISTS {col} {ddl}")
        except Exception:
            pass
    # Siembra el catálogo del club la primera vez (si está vacío)
    try:
        row = execute("SELECT COUNT(*) AS n FROM store_products", fetch_one=True)
        if not row or int(row["n"]) == 0:
            for n, p, c in DEFAULT_PRODUCTS:
                execute("INSERT INTO store_products (name, price, category) VALUES (%s,%s,%s)", [n, p, c])
            logger.info(f"🛒 Seeded {len(DEFAULT_PRODUCTS)} productos")
    except Exception as e:
        logger.warning(f"seed products failed: {e}")


# ─── Productos ───
def add_product(name, price, category=""):
    ensure_tables()
    name = (name or "").strip()[:80]
    if not name:
        return {"ok": False, "error": "Nombre requerido"}
    try:
        price = float(price or 0)
    except (TypeError, ValueError):
        price = 0
    execute("INSERT INTO store_products (name, price, category) VALUES (%s,%s,%s)",
            [name, price, (category or "").strip()[:40]])
    return {"ok": True}


def bulk_add(text):
    """Pega 'Nombre, Precio, Categoría' (categoría opcional) por línea."""
    ensure_tables()
    import re
    n = 0
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2:
            name = parts[0]
            price = re.sub(r"[^\d.]", "", parts[1])
            cat = parts[2] if len(parts) >= 3 else ""
            if name and price:
                add_product(name, price, cat)
                n += 1
            continue
        m = re.match(r"^(.*?)[\s;:\t]+\$?([\d]+(?:\.\d+)?)\s*$", line)
        if m:
            add_product(m.group(1), m.group(2))
            n += 1
    return n


def delete_product(pid):
    execute("UPDATE store_products SET active=FALSE WHERE id=%s", [pid])


def list_products(active_only=True):
    ensure_tables()
    q = "SELECT * FROM store_products"
    if active_only:
        q += " WHERE active=TRUE"
    q += " ORDER BY name"
    try:
        rows = execute(q, fetch_all=True) or []
    except Exception:
        rows = []
    return [dict(r) for r in rows]


# ─── Ventas ───
def record_sale(total, forma, items, source="tienda", ref="", vendedor="caja"):
    ensure_tables()
    try:
        total = float(total)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Total inválido"}
    forma = (forma or "efectivo").strip().lower()
    try:
        execute("""INSERT INTO caja_sales (total, forma_pago, source, ref, vendedor, items_json)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                [total, forma, source, ref, vendedor, json.dumps(items or [], ensure_ascii=False)])
    except Exception as e:
        logger.error(f"record_sale failed: {e}")
        return {"ok": False, "error": "No se pudo guardar"}
    # Descontar stock de los productos vendidos (solo los que traen id de producto)
    for it in (items or []):
        pid = it.get("id")
        q = it.get("q") or 1
        if pid:
            try:
                execute("UPDATE store_products SET stock = COALESCE(stock,0) - %s WHERE id=%s", [q, pid])
            except Exception:
                pass
    return {"ok": True}


# ─── Inventario ───
def add_stock(pid, qty):
    """Entrada de mercancía (suma al stock)."""
    try:
        execute("UPDATE store_products SET stock = COALESCE(stock,0) + %s WHERE id=%s",
                [float(qty), int(pid)])
    except Exception as e:
        logger.error(f"add_stock failed: {e}")


def apply_conteo(counts: dict, by="panel"):
    """counts = {product_id: contado}. Ajusta el stock al valor contado."""
    n = 0
    for pid, val in (counts or {}).items():
        try:
            execute("UPDATE store_products SET stock=%s WHERE id=%s", [float(val), int(pid)])
            n += 1
        except Exception:
            pass
    return n


# ─── Corte ───
def open_sales():
    """Ventas aún no cerradas en un corte."""
    try:
        rows = execute("SELECT * FROM caja_sales WHERE corte_id IS NULL ORDER BY created_at",
                       fetch_all=True) or []
    except Exception:
        rows = []
    return [dict(r) for r in rows]


def corte_totals(sales=None):
    sales = open_sales() if sales is None else sales
    by_forma = {k: 0.0 for k, _ in FORMAS}
    by_source = {}
    total = 0.0
    for s in sales:
        amt = float(s.get("total") or 0)
        total += amt
        f = (s.get("forma_pago") or "efectivo").lower()
        by_forma[f] = by_forma.get(f, 0.0) + amt
        src = s.get("source") or "tienda"
        by_source[src] = by_source.get(src, 0.0) + amt
    return {"total": total, "by_forma": by_forma, "by_source": by_source, "n": len(sales)}


def close_corte(by="caja", contado=None, notas=""):
    sales = open_sales()
    if not sales:
        return {"ok": False, "error": "No hay ventas abiertas para cortar"}
    tot = corte_totals(sales)
    esperado = float(tot.get("by_forma", {}).get("efectivo", 0) or 0)
    try:
        contado_v = float(contado) if contado not in (None, "") else esperado
    except (TypeError, ValueError):
        contado_v = esperado
    dif = round(contado_v - esperado, 2)
    opened = min((s["created_at"] for s in sales if s.get("created_at")), default=datetime.utcnow())
    row = execute("""INSERT INTO caja_cortes
                     (opened_at, closed_by, totals_json, total, efectivo_esperado,
                      efectivo_contado, diferencia, n_ventas, notas)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                  [opened, by, json.dumps(tot, ensure_ascii=False), tot["total"],
                   esperado, contado_v, dif, tot["n"], (notas or "")[:500]], fetch_one=True)
    cid = row["id"] if row else None
    execute("UPDATE caja_sales SET corte_id=%s WHERE corte_id IS NULL", [cid])
    return {"ok": True, "corte_id": cid, "totals": tot, "diferencia": dif}


def list_cortes(limit=15):
    """Historial de cortes cerrados (más reciente primero)."""
    try:
        rows = execute("""SELECT id, closed_at, closed_by, total, efectivo_esperado,
                                 efectivo_contado, diferencia, n_ventas
                          FROM caja_cortes ORDER BY closed_at DESC LIMIT %s""",
                       [limit], fetch_all=True) or []
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"list_cortes failed: {e}")
        return []


def _esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


_HEAD = """<style>
:root{--green:#2fa84a;--green-d:#1f7a37;--blue:#2a86aa;--ink:#143024;--muted:#6a807c;--line:#e8efec;--danger:#c0392b}
*{box-sizing:border-box} body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#eef4f1;color:var(--ink);margin:0;padding:0 0 40px;line-height:1.4}
header{background:linear-gradient(130deg,#2fa84a,#2a86aa);color:#fff;padding:16px 20px;border-bottom:4px solid #c9a23c;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px}
header h1{margin:0;font-size:19px} header a{color:#fff;opacity:.92;font-size:14px;text-decoration:none;margin-right:12px}
.wrap{max-width:980px;margin:0 auto;padding:0 16px}
.card{background:#fff;border-radius:16px;box-shadow:0 8px 28px rgba(20,48,36,.08);padding:16px;margin:14px 0}
.aviso{padding:12px 14px;border-radius:10px;margin:14px 0;font-weight:600}
.aviso.ok{background:#e7f5ec;color:#1f7a37}.aviso.err{background:#fdecea;color:#c0392b}
.btn{background:var(--green);color:#fff;border:0;border-radius:12px;padding:13px;font-size:16px;font-weight:800;cursor:pointer}
</style>"""


POS_CSS = """
:root{--danger:#c0392b;--green:#2fa84a;--green-d:#1f7a37}
.muted{color:var(--muted)}
.pos{display:grid;grid-template-columns:1fr 360px;gap:18px} @media(max-width:900px){.pos{grid-template-columns:1fr}}
#search{width:100%;font-size:16px;padding:13px;border:1px solid var(--line);border-radius:10px;margin-bottom:12px}
.cats{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px}
.cat{border-radius:999px;padding:7px 14px;font-size:13px;font-weight:800;cursor:pointer;color:#fff;border:0}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}
.prod{border:0;border-radius:16px;padding:14px;cursor:pointer;text-align:left;color:#fff;
  min-height:120px;display:flex;flex-direction:column;justify-content:space-between;box-shadow:0 4px 12px rgba(0,0,0,.14)}
.prod:active{transform:scale(.96)} .prod b{font-size:14px;display:block;line-height:1.2;text-shadow:0 1px 2px rgba(0,0,0,.22)}
.prod span{font-weight:800;font-size:22px;align-self:flex-end;text-shadow:0 1px 2px rgba(0,0,0,.22)}
.ticket{position:sticky;top:80px;align-self:start}
.ordhead{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}
.ordhead h3{margin:0;font-size:18px} .clr{color:var(--danger);font-size:13px;font-weight:700;cursor:pointer;background:none;border:0}
.tk{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:11px 0;border-top:1px solid var(--line)}
.tk .nm{flex:1;min-width:0} .tk .nm b{font-size:14px;display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tk .nm small{color:var(--muted);font-size:12px}
.tk .q{display:flex;align-items:center;gap:8px} .stp{width:34px;height:34px;border-radius:9px;border:0;font-weight:800;font-size:18px;cursor:pointer;color:#fff}
.stp.m{background:#eef2f7;color:#334} .stp.p{background:var(--blue)}
.tk .qn{min-width:18px;text-align:center;font-weight:800}
.tk .lt{min-width:66px;text-align:right;font-weight:800;font-size:15px}
.tk .rm{color:var(--danger);border:0;background:none;font-size:16px;cursor:pointer}
.totrow{display:flex;justify-content:space-between;align-items:baseline;margin:10px 0 14px}
.totrow .l{font-size:22px;font-weight:800} .totrow .v{font-size:30px;font-weight:800}
.pays{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.pay{border:0;border-radius:14px;padding:16px 10px;font-size:15px;font-weight:800;color:#fff;cursor:pointer;box-shadow:0 3px 8px rgba(0,0,0,.12)}
.pay:active{transform:scale(.97)} .pay:disabled{opacity:.45;cursor:not-allowed}
.pay.ef{background:#2fa84a} .pay.de{background:#2a86aa} .pay.cr{background:#8e5bd1} .pay.tr{background:#e07b2a}
.empty{color:var(--muted);text-align:center;padding:24px;font-size:14px}
.mbg{position:fixed;inset:0;background:rgba(10,24,18,.55);display:none;align-items:center;justify-content:center;z-index:80;padding:16px}
.mbg.on{display:flex}
.cash{background:#fff;border-radius:20px;max-width:430px;width:100%;padding:22px;box-shadow:0 20px 60px rgba(0,0,0,.3)}
.cash h3{margin:0 0 14px;text-align:center;font-size:20px}
.cbar{display:flex;justify-content:space-between;align-items:center;background:#f3f7f5;border-radius:12px;padding:12px 16px;font-weight:700}
.cbar .big{font-size:22px;font-weight:800}
.lbl{font-size:12px;font-weight:800;color:var(--muted);letter-spacing:.3px;margin:16px 0 6px}
.disp{border:1.5px solid var(--line);border-radius:12px;padding:16px 18px;text-align:right;font-size:34px;font-weight:800;min-height:68px;color:#143024}
.disp.z{color:#c3ccca}
.quick{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:12px 0}
.quick button{background:#eef2f7;border:0;border-radius:10px;padding:11px 4px;font-weight:800;cursor:pointer;font-size:14px}
.kp{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.kp button{background:#fff;border:1.5px solid var(--line);border-radius:12px;padding:16px;font-size:22px;font-weight:800;cursor:pointer}
.kp button:active{background:#f0f4f2}
.chg{display:flex;justify-content:space-between;align-items:center;margin-top:14px;padding:12px 16px;border-radius:12px;background:#e7f5ec;color:#1f7a37;font-weight:800;font-size:18px}
.chg.neg{background:#fdecea;color:#c0392b}
.cbtns{display:grid;grid-template-columns:1fr 1fr 1.4fr;gap:8px;margin-top:14px}
.cbtns button{border:0;border-radius:12px;padding:14px;font-weight:800;cursor:pointer;font-size:15px}
.cbtns .can{background:#eef2f7;color:#334} .cbtns .lim{background:#fdf3d6;color:#9a6b00}
.cbtns .ok{background:#2fa84a;color:#fff} .cbtns .ok:disabled{opacity:.4;cursor:not-allowed}
"""


def pos_html(msg="", ok=True, is_admin=True, user="Admin", role=None):
    from api import ui
    prods = list_products()
    data = json.dumps([{"id": p["id"], "n": p["name"], "p": float(p["price"] or 0),
                        "c": p.get("category") or "Otros"} for p in prods], ensure_ascii=False)
    aviso = f'<div class="mb-aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    body = f"""{aviso}
<div class="pos">
  <div class="mb-card">
    <input id="search" placeholder="Buscar producto (opcional)…" oninput="render()">
    <div class="cats" id="cats"></div>
    <div class="grid" id="grid"></div>
  </div>
  <div class="mb-card ticket">
    <div class="ordhead"><h3 id="ordtitle">Orden</h3><button class="clr" onclick="T=[];render()">Limpiar</button></div>
    <div id="tk"><div class="empty">Toca un producto para agregarlo.</div></div>
    <div class="totrow"><span class="l">TOTAL</span><span class="v" id="tot">$0</span></div>
    <div class="pays">
      <button class="pay ef" onclick="openCash()">💵 Efectivo</button>
      <button class="pay de" onclick="pay('debito')">💳 Débito</button>
      <button class="pay cr" onclick="pay('credito')">💳 Crédito</button>
      <button class="pay tr" onclick="pay('transferencia')">🔁 Transfer</button>
    </div>
    <button class="pay mon" style="width:100%;margin-top:10px;background:#8e5bd1" onclick="openMon()">💰 Pagar con monedero (saldo)</button>
  </div>
</div>

<div class="mbg" id="cashbg">
  <div class="cash">
    <h3>💵 Pago en efectivo</h3>
    <div class="cbar"><span>Total a pagar</span><span class="big" id="cash_total">$0</span></div>
    <div class="lbl">RECIBÍ (cuánto entregó el cliente)</div>
    <div class="disp z" id="cash_disp">$0</div>
    <div class="quick">
      <button onclick="exacto()">Exacto</button>
      <button onclick="setr(200)">$200</button>
      <button onclick="setr(500)">$500</button>
      <button onclick="setr(1000)">$1000</button>
    </div>
    <div class="kp">
      <button onclick="kd('1')">1</button><button onclick="kd('2')">2</button><button onclick="kd('3')">3</button>
      <button onclick="kd('4')">4</button><button onclick="kd('5')">5</button><button onclick="kd('6')">6</button>
      <button onclick="kd('7')">7</button><button onclick="kd('8')">8</button><button onclick="kd('9')">9</button>
      <button onclick="kd('.')">.</button><button onclick="kd('0')">0</button><button onclick="kback()">⌫</button>
    </div>
    <div class="chg" id="cash_chg"><span>Cambio</span><span id="cash_chgv">$0</span></div>
    <div class="cbtns">
      <button class="can" onclick="closeCash()">Cancelar</button>
      <button class="lim" onclick="REC='';drawCash()">Limpiar</button>
      <button class="ok" id="cash_ok" onclick="pay('efectivo')" disabled>✓ Cobrar</button>
    </div>
  </div>
</div>

<div class="mbg" id="monbg">
  <div class="cash">
    <h3>💰 Pago con monedero</h3>
    <div class="cbar"><span>Total a pagar</span><span class="big" id="mon_total">$0</span></div>
    <div class="lbl">Teléfono del cliente (10 dígitos)</div>
    <input id="mon_phone" inputmode="numeric" maxlength="10" placeholder="83412345678"
      style="width:100%;font-size:22px;padding:14px;border:1.5px solid var(--line);border-radius:12px;text-align:center;letter-spacing:2px"
      oninput="chkSaldo()">
    <div class="chg" id="mon_bal" style="background:#f3f7f5;color:#334"><span>Saldo</span><span id="mon_balv">—</span></div>
    <div class="cbtns" style="grid-template-columns:1fr 1.4fr">
      <button class="can" onclick="closeMon()">Cancelar</button>
      <button class="ok" id="mon_ok" onclick="pay('monedero')" disabled style="background:#8e5bd1">💰 Cobrar del saldo</button>
    </div>
    <p class="muted" style="font-size:12px;text-align:center;margin:10px 0 0">El saldo ya fue pagado antes, así que esta venta <b>no suma efectivo</b> al corte; aparece aparte como "Monedero".</p>
  </div>
</div>"""

    js = f"""
var P={data}, CAT='', T=[], REC='';
var PALETTE=['#e8743b','#2a9fd6','#2fa84a','#8e5bd1','#e05297','#d6a300','#17a2b8','#c0392b','#1f7a37','#5a6b8c'];
function colorFor(c){{var s=0;for(var i=0;i<c.length;i++)s=(s*31+c.charCodeAt(i))>>>0;return PALETTE[s%PALETTE.length];}}
function total(){{return T.reduce(function(a,it){{return a+it.p*it.q}},0);}}
function money(n){{return '$'+(Math.round(n*100)/100).toLocaleString('es-MX');}}
function cats(){{var s=[...new Set(P.map(function(x){{return x.c}}))];
  var h='<div class="cat'+(CAT===''?' on':'')+'" style="background:#17223f" onclick="CAT=\\'\\';render()">Todos ('+P.length+')</div>';
  s.forEach(function(c){{var n=P.filter(function(x){{return x.c===c}}).length;
    h+='<div class="cat" style="background:'+colorFor(c)+(CAT===c?'':';opacity:.82')+'" onclick="CAT=\\''+c+'\\';render()">'+c+' ('+n+')</div>'}});
  document.getElementById('cats').innerHTML=h;}}
function render(){{
  cats();
  var q=(document.getElementById('search').value||'').toLowerCase();
  var list=P.filter(function(x){{return (!CAT||x.c===CAT)&&(!q||x.n.toLowerCase().indexOf(q)>=0)}});
  document.getElementById('grid').innerHTML=list.map(function(x){{
    return '<div class="prod" style="background:'+colorFor(x.c)+'" onclick="add('+x.id+')"><b>'+x.n+'</b><span>'+money(x.p)+'</span></div>'}}).join('')||'<div class="empty">Sin resultados</div>';
  var tk=document.getElementById('tk');
  document.getElementById('ordtitle').textContent='Orden ('+T.length+')';
  if(!T.length){{tk.innerHTML='<div class="empty">Toca un producto para agregarlo.</div>';}}
  else{{tk.innerHTML=T.map(function(it,i){{return '<div class="tk"><div class="nm"><b>'+it.n+'</b><small>'+money(it.p)+' c/u</small></div>'+
    '<div class="q"><button class="stp m" onclick="chg('+i+',-1)">−</button><span class="qn">'+it.q+'</span><button class="stp p" onclick="chg('+i+',1)">+</button></div>'+
    '<span class="lt">'+money(it.p*it.q)+'</span><button class="rm" onclick="chg('+i+',-99)">✕</button></div>'}}).join('');}}
  document.getElementById('tot').textContent=money(total());
  document.querySelectorAll('.pay').forEach(function(b){{b.disabled=!T.length;}});
}}
function add(id){{var p=P.find(function(x){{return x.id===id}});var e=T.find(function(t){{return t.id===id}});
  if(e)e.q++;else T.push({{id:id,n:p.n,p:p.p,q:1}});render();}}
function chg(i,d){{if(d===-99){{T.splice(i,1)}}else{{T[i].q+=d;if(T[i].q<=0)T.splice(i,1)}}render();}}
function openCash(){{if(!T.length)return;REC='';document.getElementById('cash_total').textContent=money(total());drawCash();document.getElementById('cashbg').classList.add('on');}}
function closeCash(){{document.getElementById('cashbg').classList.remove('on');}}
function kd(c){{if(c==='.'&&REC.indexOf('.')>=0)return;if(REC.length<9)REC+=c;drawCash();}}
function kback(){{REC=REC.slice(0,-1);drawCash();}}
function setr(v){{REC=String(v);drawCash();}}
function exacto(){{REC=String(total());drawCash();}}
function drawCash(){{
  var d=document.getElementById('cash_disp');var r=parseFloat(REC||'0')||0;
  d.textContent=money(r);d.classList.toggle('z',!REC);
  var chg=r-total();var cv=document.getElementById('cash_chg');
  document.getElementById('cash_chgv').textContent=money(Math.max(0,chg));
  cv.classList.toggle('neg',chg<-0.001);
  if(chg<-0.001){{cv.querySelector('span').textContent='Faltan';document.getElementById('cash_chgv').textContent=money(-chg);}}
  else{{cv.querySelector('span').textContent='Cambio';}}
  document.getElementById('cash_ok').disabled=(r+0.001<total());
}}
var MONSALDO=null, monTimer=null;
function openMon(){{if(!T.length)return;document.getElementById('mon_total').textContent=money(total());
  document.getElementById('mon_phone').value='';document.getElementById('mon_balv').textContent='—';
  document.getElementById('mon_ok').disabled=true;MONSALDO=null;document.getElementById('monbg').classList.add('on');}}
function closeMon(){{document.getElementById('monbg').classList.remove('on');}}
function chkSaldo(){{
  var ph=(document.getElementById('mon_phone').value||'').replace(/\\D/g,'');
  document.getElementById('mon_ok').disabled=true;
  if(ph.length<10){{document.getElementById('mon_balv').textContent='—';return;}}
  clearTimeout(monTimer);
  monTimer=setTimeout(async function(){{
    var r=await fetch('/api/panel/wallet/saldo?phone='+ph);var d=await r.json();
    if(d.ok){{MONSALDO=d.saldo;var bv=document.getElementById('mon_balv');var bb=document.getElementById('mon_bal');
      bv.textContent=money(d.saldo);
      var ok=d.saldo+0.01>=total();
      bb.style.background=ok?'#e7f5ec':'#fdecea';bb.style.color=ok?'#1f7a37':'#c0392b';
      bb.querySelector('span').textContent=ok?'Saldo disponible':'Saldo insuficiente';
      document.getElementById('mon_ok').disabled=!ok;}}
    else{{document.getElementById('mon_balv').textContent='—';}}
  }},350);
}}
async function pay(forma){{
  if(!T.length)return;
  var tot=total();
  var payload={{items:T,total:tot,forma:forma}};
  if(forma==='monedero'){{payload.phone=(document.getElementById('mon_phone').value||'').replace(/\\D/g,'');}}
  var btns=document.querySelectorAll('.pay,.cbtns .ok');btns.forEach(function(b){{b.disabled=true;}});
  var r=await fetch('/api/panel/pos/vender',{{method:'POST',headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify(payload)}});
  var d=await r.json();
  if(d.ok){{var extra='';
    if(forma==='efectivo'){{var chg=(parseFloat(REC||'0')||0)-tot;if(chg>0.001)extra='\\nCambio: '+money(chg);}}
    if(forma==='monedero'&&d.saldo!=null){{extra='\\nSaldo restante: '+money(d.saldo);}}
    T=[];REC='';closeCash();closeMon();render();alert('✅ Venta cobrada: '+money(tot)+extra);}}
  else{{alert('😕 '+(d.error||'Error'));render();}}
}}
render();
"""
    return ui.shell(active="pos", title="Caja (mostrador)", subtitle="Toca un producto para agregarlo",
                    body=body, extra_css=POS_CSS, extra_js=js, is_admin=is_admin, user=user, role=role)


def corte_html(msg="", ok=True, corte=None, is_admin=True, user="Admin", role=None):
    from api import ui
    if corte:
        tot = corte.get("totals", {})
    else:
        tot = corte_totals()
    fp = tot.get("by_forma", {})
    bs = tot.get("by_source", {})
    total_vend = float(tot.get("total", 0) or 0)
    efectivo = float(fp.get("efectivo", 0) or 0)
    monto_mon = float(fp.get(MONEDERO, 0) or 0)
    entro_caja = total_vend - monto_mon
    hoy = (datetime.utcnow() + timedelta(hours=OFFSET)).strftime("%Y-%m-%d")
    fecha_larga = (datetime.utcnow() + timedelta(hours=OFFSET)).strftime("%d/%m/%Y %H:%M")

    # ── Desglose por forma de pago ──
    def frow(lbl, val, sub=""):
        s = f'<div class="mb-muted" style="font-size:12px">{sub}</div>' if sub else ""
        return (f'<div class="mb-row"><div><b>{lbl}</b>{s}</div>'
                f'<div class="b">${val:,.2f}</div></div>')
    desglose = "".join(frow(v, float(fp.get(k, 0) or 0)) for k, v in FORMAS)
    if monto_mon > 0:
        desglose += frow("💰 " + MONEDERO_LBL, monto_mon, "saldo ya pagado antes — no entró dinero hoy")
    if not desglose:
        desglose = '<div class="mb-muted">Sin pagos registrados.</div>'

    # Recargas de monedero (dinero real recibido hoy) — solo corte abierto
    rec = {"pagado": 0, "abonado": 0, "n": 0}
    if not corte:
        try:
            from api import wallet
            rec = wallet.recargas_hoy(OFFSET)
        except Exception:
            pass
    rec_html = ""
    if rec.get("n"):
        recibido_total = entro_caja + float(rec.get("pagado") or 0)
        rec_html = f"""<div class="mb-card">
          <h2>Recargas de monedero (hoy)</h2>
          {frow("💵 Dinero recibido por recargas", float(rec.get('pagado') or 0), f"{rec['n']} recarga(s)")}
          {frow("Saldo abonado a clientes", float(rec.get('abonado') or 0))}
          <div style="margin-top:12px;background:#e7f6ec;color:#15803d;border-radius:10px;padding:14px;font-weight:800;font-size:17px;display:flex;justify-content:space-between">
            <span>💰 Dinero recibido hoy</span><span>${recibido_total:,.2f}</span></div>
          <div class="mb-muted" style="font-size:12px;margin-top:4px">ventas en caja (sin monedero) + recargas</div>
        </div>"""

    # ── Historial de cortes ──
    hist = list_cortes()
    def difcell(d):
        d = float(d or 0)
        col = "#15803d" if abs(d) < 0.01 else ("#15803d" if d > 0 else "#dc2626")
        sign = "+" if d >= 0 else "−"
        return f'<span style="color:{col};font-weight:800">{sign}${abs(d):,.2f}</span>'
    hrows = "".join(
        f'<tr><td>{(c["closed_at"]+timedelta(hours=OFFSET)).strftime("%Y-%m-%d") if c.get("closed_at") else "—"}</td>'
        f'<td>{_esc(c.get("closed_by") or "—")}</td>'
        f'<td class="r">{int(c.get("n_ventas") or 0)}</td>'
        f'<td class="r b">${float(c.get("total") or 0):,.2f}</td>'
        f'<td class="r">${float(c.get("efectivo_esperado") or 0):,.2f}</td>'
        f'<td class="r">${float(c.get("efectivo_contado") or 0):,.2f}</td>'
        f'<td class="r">{difcell(c.get("diferencia"))}</td></tr>'
        for c in hist) or '<tr><td colspan=7 class="mb-muted">Aún no hay cortes cerrados.</td></tr>'

    aviso = f'<div class="mb-aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""

    cerrar_card = f"""<div class="mb-card">
      <h2>Cerrar caja</h2>
      <div class="ch">Cuenta el efectivo físico en caja y captura el monto real. El sistema calcula la diferencia.</div>
      <div style="background:#f3f6fb;border-radius:10px;padding:14px 16px;display:flex;justify-content:space-between;align-items:center">
        <div><b>Efectivo esperado</b><div class="mb-muted" style="font-size:12px">calculado de los pagos en efectivo del día</div></div>
        <div class="b" style="font-size:18px">${efectivo:,.2f}</div>
      </div>
      <form method="post" action="/api/panel/corte/cerrar" onsubmit="return confirm('¿Cerrar caja? Se congelan las ventas del día.')">
        <label class="mb-lbl">Efectivo contado en caja</label>
        <input class="mb-in" type="number" step="0.01" name="contado" id="contado" value="{efectivo:.2f}" oninput="calcDif()" style="font-size:22px;font-weight:800">
        <div style="display:flex;justify-content:space-between;align-items:center;margin:14px 0 2px">
          <b style="font-size:16px">Diferencia</b>
          <b id="difv" style="font-size:18px;color:#15803d">+$0.00</b>
        </div>
        <label class="mb-lbl">Notas (opcional)</label>
        <input class="mb-in" name="notas" placeholder="Cualquier observación del día…">
        <button class="mb-btn block" style="margin-top:14px">🔒 Cerrar caja</button>
      </form>
    </div>"""

    ventas_card = f"""<div class="mb-card">
      <h2>Ventas de hoy ({hoy})</h2>
      <div style="height:8px"></div>
      <div class="mb-row"><div>Documentos</div><div class="b">{int(tot.get('n',0))}</div></div>
      <div class="mb-row"><div>Total vendido</div><div class="b" style="font-size:18px">${total_vend:,.2f}</div></div>
      <div class="mb-row"><div>💵 Entró a caja hoy<div class="mb-muted" style="font-size:12px">efectivo + tarjeta + transferencia (sin monedero)</div></div><div class="b" style="color:#15803d">${entro_caja:,.2f}</div></div>
      <h2 style="margin-top:18px;font-size:15px">Desglose por forma de pago</h2>
      {desglose}
    </div>"""

    body = f"""{aviso}
    <div class="mb-grid2">
      {ventas_card}
      {cerrar_card}
    </div>
    {rec_html}
    <div class="mb-card">
      <h2>Historial de cortes</h2>
      <div style="overflow-x:auto"><table class="mb-tbl">
        <tr><th>Fecha</th><th>Cajero</th><th class="r"># Ventas</th><th class="r">Total</th>
            <th class="r">Efectivo esp.</th><th class="r">Real</th><th class="r">Diferencia</th></tr>
        {hrows}
      </table></div>
    </div>"""

    actions = ('<a class="mb-btn ghost" href="/panel/corte/export">⬇️ Exportar</a>'
               '<button class="mb-btn ghost" onclick="window.print()">🖨️ PDF</button>')
    js = f"""
    var EFE={efectivo:.2f};
    function calcDif(){{
      var c=parseFloat(document.getElementById('contado').value||'0')||0;
      var d=c-EFE;var el=document.getElementById('difv');
      el.textContent=(d>=0?'+':'−')+'$'+Math.abs(d).toLocaleString('es-MX',{{minimumFractionDigits:2,maximumFractionDigits:2}});
      el.style.color=Math.abs(d)<0.01?'#15803d':(d>0?'#15803d':'#dc2626');
    }}
    calcDif();
    """
    return ui.shell(active="corte", title="Corte de caja",
                    subtitle="Cierre del día y desglose por forma de pago",
                    body=body, actions=actions, is_admin=is_admin, user=user,
                    date_str=fecha_larga, extra_js=js, role=role)


CONTEO_CSS = """
:root{--danger:#c0392b;--green-d:#15803d}
.ct-tbl{width:100%;border-collapse:collapse} .ct-tbl th,.ct-tbl td{padding:9px 8px;border-bottom:1px solid var(--line);font-size:14px;text-align:left}
.ct-tbl th{color:var(--muted);font-size:11px;text-transform:uppercase} .ct-tbl td.r{text-align:right}
.cnt{width:84px;padding:8px;border:1px solid var(--line);border-radius:8px;font-size:15px;text-align:right}
.dd.pos{color:var(--green-d);font-weight:800} .dd.neg{color:var(--danger);font-weight:800}
.savebar{position:sticky;bottom:0;background:#fff;border-top:1px solid var(--line);padding:12px 0;margin-top:10px;display:flex;gap:10px}
"""


def conteo_html(msg="", ok=True, is_admin=True, user="Admin", role=None):
    from api import ui
    prods = list_products()
    by_cat = {}
    for p in prods:
        by_cat.setdefault(p.get("category") or "Otros", []).append(p)
    aviso = f'<div class="mb-aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    blocks = ""
    for cat, items in by_cat.items():
        rows = ""
        for p in items:
            s = float(p.get("stock") or 0)
            rows += (f'<tr><td>{_esc(p["name"])}</td>'
                     f'<td class="r sys" data-id="{p["id"]}">{s:g}</td>'
                     f'<td><input type="number" step="1" name="c_{p["id"]}" class="cnt" data-id="{p["id"]}" '
                     f'data-sys="{s:g}" oninput="dif(this)" placeholder="—"></td>'
                     f'<td class="r dd" id="d_{p["id"]}">—</td></tr>')
        blocks += (f'<div class="mb-card"><h2>{_esc(cat)} <span class="mb-muted" style="font-weight:400">({len(items)})</span></h2>'
                   f'<div style="overflow-x:auto"><table class="ct-tbl"><tr><th>Producto</th><th class="r">Sistema</th><th>Contado</th><th class="r">Dif.</th></tr>'
                   f'{rows}</table></div></div>')
    body = f"""{aviso}
<div class="mb-card" style="padding:14px 18px"><div class="mb-muted">Cuenta lo que tienes en bodega, escribe el <b>contado</b> y guarda: el sistema ajusta el stock. "Sistema" es lo que debería haber según ventas.</div></div>
<form method="post" action="/api/panel/conteo" id="cf">
{blocks}
<div class="savebar">
  <button type="button" class="mb-btn ghost" onclick="window.print()">🖨️ Imprimir hoja</button>
  <button class="mb-btn" style="flex:1">💾 Guardar conteo (ajustar stock)</button>
</div>
</form>"""
    js = """
function dif(inp){
  var sys=parseFloat(inp.dataset.sys||'0');var c=inp.value===''?null:parseFloat(inp.value);
  var d=document.getElementById('d_'+inp.dataset.id);
  if(c===null){d.textContent='—';d.className='r dd';return;}
  var diff=c-sys;d.textContent=(diff>0?'+':'')+diff;d.className='r dd '+(diff<0?'neg':(diff>0?'pos':''));
}
"""
    return ui.shell(active="conteo", title="Conteo físico",
                    subtitle="Inventario: sistema vs contado", body=body,
                    extra_css=CONTEO_CSS, extra_js=js, is_admin=is_admin, user=user, role=role)


PROD_CSS = """
:root{--danger:#c0392b;--green-d:#15803d}
.pr{display:flex;justify-content:space-between;align-items:center;padding:11px 0;border-top:1px solid var(--line)}
.pr:first-of-type{border-top:0} .cat{font-size:11px;font-weight:800;color:var(--blue);background:#eaf1fb;padding:2px 8px;border-radius:6px}
.pa{display:flex;align-items:center;gap:8px;font-weight:800} .x{background:none;border:0;color:var(--danger);font-size:16px;cursor:pointer}
label.fld{display:block;font-size:12px;font-weight:700;color:var(--muted);margin:10px 0 4px;text-transform:uppercase}
.pform input,.pform textarea{width:100%;font-size:16px;padding:11px;border:1px solid var(--line);border-radius:10px}
.two{display:flex;gap:10px}.two>div{flex:1}
"""


def productos_html(msg="", ok=True, is_admin=True, user="Admin", role=None):
    from api import ui
    prods = list_products()
    aviso = f'<div class="mb-aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    rows = "".join(
        f'<div class="pr"><div><b>{_esc(p["name"])}</b> <span class="cat">{_esc(p.get("category") or "")}</span>'
        f'<div style="font-size:12px;color:var(--muted)">stock: {float(p.get("stock") or 0):g}</div></div>'
        f'<div class="pa">'
        f'<form method="post" action="/api/panel/productos/stock" style="display:inline;margin-right:6px">'
        f'<input type="hidden" name="id" value="{p["id"]}">'
        f'<input type="number" name="qty" placeholder="+entrada" style="width:80px;padding:6px;font-size:13px;border:1px solid var(--line);border-radius:7px">'
        f'<button class="x" style="color:var(--green-d)">➕</button></form>'
        f'${float(p["price"]):.0f}'
        f'<form method="post" action="/api/panel/productos/borrar" style="display:inline" onsubmit="return confirm(\'¿Quitar?\')">'
        f'<input type="hidden" name="id" value="{p["id"]}"><button class="x">✕</button></form></div></div>'
        for p in prods)
    body = f"""{aviso}
<div class="mb-card pform"><h2>➕ Agregar producto</h2>
  <form method="post" action="/api/panel/productos/add">
    <div class="two"><div><label class="fld">Nombre</label><input name="name" required></div>
    <div><label class="fld">Precio</label><input type="number" name="price" step="5" min="0" required></div>
    <div><label class="fld">Categoría</label><input name="category" placeholder="Bebida, Palas…"></div></div>
    <button class="mb-btn block" style="margin-top:12px">Guardar</button>
  </form>
  <details style="margin-top:12px"><summary style="cursor:pointer;font-weight:800;color:var(--blue)">Importar lista (pegar)</summary>
    <form method="post" action="/api/panel/productos/bulk">
      <label class="fld">Una por línea: Nombre, Precio, Categoría</label>
      <textarea name="texto" rows="6" placeholder="Coca 600ml, 30, Bebida"></textarea>
      <button class="mb-btn block" style="margin-top:8px">Importar</button>
    </form>
  </details>
</div>
<div class="mb-card"><h2>Catálogo ({len(prods)})</h2>{rows or '<div class="mb-muted" style="text-align:center;padding:16px">Sin productos.</div>'}</div>"""
    return ui.shell(active="productos", title="Catálogo productos",
                    subtitle="Alta, precios, entradas de stock", body=body,
                    extra_css=PROD_CSS, is_admin=is_admin, user=user, role=role)


def get_corte(cid):
    r = execute("SELECT * FROM caja_cortes WHERE id=%s", [cid], fetch_one=True)
    if not r:
        return None
    d = dict(r)
    try:
        d["totals"] = json.loads(d.get("totals_json") or "{}")
    except Exception:
        d["totals"] = {}
    d["sales"] = [dict(s) for s in (execute("SELECT * FROM caja_sales WHERE corte_id=%s ORDER BY created_at",
                                            [cid], fetch_all=True) or [])]
    return d
