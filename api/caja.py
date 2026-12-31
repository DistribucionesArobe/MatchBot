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


def close_corte(by="caja"):
    sales = open_sales()
    if not sales:
        return {"ok": False, "error": "No hay ventas abiertas para cortar"}
    tot = corte_totals(sales)
    opened = min((s["created_at"] for s in sales if s.get("created_at")), default=datetime.utcnow())
    row = execute("""INSERT INTO caja_cortes (opened_at, closed_by, totals_json, total)
                     VALUES (%s,%s,%s,%s) RETURNING id""",
                  [opened, by, json.dumps(tot, ensure_ascii=False), tot["total"]], fetch_one=True)
    cid = row["id"] if row else None
    execute("UPDATE caja_sales SET corte_id=%s WHERE corte_id IS NULL", [cid])
    return {"ok": True, "corte_id": cid, "totals": tot}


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


def pos_html(msg="", ok=True):
    prods = list_products()
    cats = []
    for p in prods:
        c = p.get("category") or "Otros"
        if c not in cats:
            cats.append(c)
    data = json.dumps([{"id": p["id"], "n": p["name"], "p": float(p["price"] or 0),
                        "c": p.get("category") or "Otros"} for p in prods], ensure_ascii=False)
    formas = "".join(f'<option value="{k}">{v}</option>' for k, v in FORMAS)
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>Caja — MatchBot</title>{_HEAD}
<style>
.wrap{{max-width:1180px}}
.pos{{display:grid;grid-template-columns:1fr 360px;gap:16px}} @media(max-width:900px){{.pos{{grid-template-columns:1fr}}}}
#search{{width:100%;font-size:16px;padding:13px;border:1.5px solid var(--line);border-radius:12px;margin-bottom:10px}}
.cats{{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}}
.cat{{border-radius:999px;padding:7px 14px;font-size:13px;font-weight:800;cursor:pointer;color:#fff;border:0}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}}
.prod{{border:0;border-radius:16px;padding:14px;cursor:pointer;text-align:left;color:#fff;
  min-height:120px;display:flex;flex-direction:column;justify-content:space-between;box-shadow:0 4px 12px rgba(0,0,0,.14)}}
.prod:active{{transform:scale(.96)}} .prod b{{font-size:14px;display:block;line-height:1.2;text-shadow:0 1px 2px rgba(0,0,0,.22)}}
.prod span{{font-weight:800;font-size:22px;align-self:flex-end;text-shadow:0 1px 2px rgba(0,0,0,.22)}}
/* Orden */
.ticket{{position:sticky;top:12px;align-self:start;padding:18px}}
.ordhead{{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}}
.ordhead h3{{margin:0;font-size:18px}} .clr{{color:var(--danger);font-size:13px;font-weight:700;cursor:pointer;background:none;border:0}}
.tk{{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:11px 0;border-top:1px solid var(--line)}}
.tk .nm{{flex:1;min-width:0}} .tk .nm b{{font-size:14px;display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.tk .nm small{{color:var(--muted);font-size:12px}}
.tk .q{{display:flex;align-items:center;gap:8px}} .stp{{width:34px;height:34px;border-radius:9px;border:0;font-weight:800;font-size:18px;cursor:pointer;color:#fff}}
.stp.m{{background:#eef2f7;color:#334}} .stp.p{{background:var(--blue)}}
.tk .qn{{min-width:18px;text-align:center;font-weight:800}}
.tk .lt{{min-width:66px;text-align:right;font-weight:800;font-size:15px}}
.tk .rm{{color:var(--danger);border:0;background:none;font-size:16px;cursor:pointer}}
.sumrow{{display:flex;justify-content:space-between;color:var(--muted);font-size:14px;padding:3px 0;border-top:1px solid var(--line);margin-top:8px}}
.totrow{{display:flex;justify-content:space-between;align-items:baseline;margin:8px 0 14px}}
.totrow .l{{font-size:22px;font-weight:800}} .totrow .v{{font-size:30px;font-weight:800}}
.pays{{display:grid;grid-template-columns:1fr 1fr;gap:10px}}
.pay{{border:0;border-radius:14px;padding:16px 10px;font-size:15px;font-weight:800;color:#fff;cursor:pointer;box-shadow:0 3px 8px rgba(0,0,0,.12)}}
.pay:active{{transform:scale(.97)}} .pay:disabled{{opacity:.45;cursor:not-allowed}}
.pay.ef{{background:#2fa84a}} .pay.de{{background:#2a86aa}} .pay.cr{{background:#8e5bd1}} .pay.tr{{background:#e07b2a}}
.empty{{color:var(--muted);text-align:center;padding:24px;font-size:14px}}
/* Modal efectivo */
.mbg{{position:fixed;inset:0;background:rgba(10,24,18,.55);display:none;align-items:center;justify-content:center;z-index:50;padding:16px}}
.mbg.on{{display:flex}}
.cash{{background:#fff;border-radius:20px;max-width:430px;width:100%;padding:22px;box-shadow:0 20px 60px rgba(0,0,0,.3)}}
.cash h3{{margin:0 0 14px;text-align:center;font-size:20px}}
.cbar{{display:flex;justify-content:space-between;align-items:center;background:#f3f7f5;border-radius:12px;padding:12px 16px;font-weight:700}}
.cbar .big{{font-size:22px;font-weight:800}}
.lbl{{font-size:12px;font-weight:800;color:var(--muted);letter-spacing:.3px;margin:16px 0 6px}}
.disp{{border:1.5px solid var(--line);border-radius:12px;padding:16px 18px;text-align:right;font-size:34px;font-weight:800;min-height:68px;color:#143024}}
.disp.z{{color:#c3ccca}}
.quick{{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:12px 0}}
.quick button{{background:#eef2f7;border:0;border-radius:10px;padding:11px 4px;font-weight:800;cursor:pointer;font-size:14px}}
.kp{{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}}
.kp button{{background:#fff;border:1.5px solid var(--line);border-radius:12px;padding:16px;font-size:22px;font-weight:800;cursor:pointer}}
.kp button:active{{background:#f0f4f2}}
.chg{{display:flex;justify-content:space-between;align-items:center;margin-top:14px;padding:12px 16px;border-radius:12px;background:#e7f5ec;color:#1f7a37;font-weight:800;font-size:18px}}
.chg.neg{{background:#fdecea;color:#c0392b}}
.cbtns{{display:grid;grid-template-columns:1fr 1fr 1.4fr;gap:8px;margin-top:14px}}
.cbtns button{{border:0;border-radius:12px;padding:14px;font-weight:800;cursor:pointer;font-size:15px}}
.cbtns .can{{background:#eef2f7;color:#334}} .cbtns .lim{{background:#fdf3d6;color:#9a6b00}}
.cbtns .ok{{background:#2fa84a;color:#fff}} .cbtns .ok:disabled{{opacity:.4;cursor:not-allowed}}
</style></head><body>
<header><div><a href="/panel">← Panel</a><a href="/panel/corte">🧾 Corte del día</a><a href="/panel/productos">📦 Productos</a></div>
<h1>🛒 Caja — Mostrador</h1></header>
<div class="wrap">{aviso}
<div class="pos">
  <div class="card">
    <input id="search" placeholder="Buscar producto (opcional)…" oninput="render()">
    <div class="cats" id="cats"></div>
    <div class="grid" id="grid"></div>
  </div>
  <div class="card ticket">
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
</div></div>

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
</div>

<script>
var P={data}, CAT='', T=[], REC='';
var PALETTE=['#e8743b','#2a9fd6','#2fa84a','#8e5bd1','#e05297','#d6a300','#17a2b8','#c0392b','#1f7a37','#5a6b8c'];
function colorFor(c){{var s=0;for(var i=0;i<c.length;i++)s=(s*31+c.charCodeAt(i))>>>0;return PALETTE[s%PALETTE.length];}}
function total(){{return T.reduce(function(a,it){{return a+it.p*it.q}},0);}}
function money(n){{return '$'+(Math.round(n*100)/100).toLocaleString('es-MX');}}
function cats(){{var s=[...new Set(P.map(function(x){{return x.c}}))];
  var h='<div class="cat'+(CAT===''?' on':'')+'" style="background:#143024" onclick="CAT=\\'\\';render()">Todos ('+P.length+')</div>';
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
// ── Efectivo ──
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
// ── Monedero ──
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
</script>
</body></html>"""


def corte_html(msg="", ok=True, corte=None):
    if corte:
        tot = corte.get("totals", {})
    else:
        tot = corte_totals()
    fp = tot.get("by_forma", {})
    bs = tot.get("by_source", {})
    frows = "".join(f'<tr><td>{v}</td><td class="r">${fp.get(k,0):.0f}</td></tr>' for k, v in FORMAS)
    monto_mon = float(fp.get(MONEDERO, 0) or 0)
    entro_caja = tot.get("total", 0) - monto_mon  # lo que de verdad entró hoy (efec+tarjeta+transfer)
    mon_row = ""
    if monto_mon > 0:
        mon_row = (f'<tr style="background:#f6f1fb"><td>💰 {MONEDERO_LBL}<br>'
                   f'<small class="muted">saldo ya pagado antes — no entró dinero hoy</small></td>'
                   f'<td class="r">${monto_mon:.0f}</td></tr>')
    srows = "".join(f'<tr><td>{SOURCE_LBL.get(k,k)}</td><td class="r">${v:.0f}</td></tr>' for k, v in bs.items()) \
        or '<tr><td colspan=2 class="muted">—</td></tr>'
    # Recargas de monedero del día (dinero que SÍ entró por recargas) — solo en el corte abierto
    rec_block = ""
    if not corte:
        try:
            from api import wallet
            rec = wallet.recargas_hoy(OFFSET)
        except Exception:
            rec = {"pagado": 0, "abonado": 0, "n": 0}
        if rec.get("n"):
            recibido_total = entro_caja + float(rec.get("pagado") or 0)
            rec_block = (
                '<h2 style="margin-top:16px">Recargas de monedero (hoy)</h2>'
                '<table>'
                f'<tr><td>💵 Dinero recibido por recargas<br><small class="muted">{rec["n"]} recarga(s)</small></td>'
                f'<td class="r">${float(rec.get("pagado") or 0):.0f}</td></tr>'
                f'<tr><td>Saldo abonado a clientes</td><td class="r muted">${float(rec.get("abonado") or 0):.0f}</td></tr>'
                '</table>'
                '<div class="gt" style="font-size:22px;margin-top:12px;background:#e7f5ec;border-radius:12px;padding:12px">'
                f'💰 Dinero recibido hoy: ${recibido_total:.0f}'
                '<div class="muted" style="font-size:12px;font-weight:400">ventas en caja (sin monedero) + recargas</div></div>')
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    title = f"Corte #{corte['id']} (cerrado)" if corte else "Corte del día (abierto)"
    now = (datetime.utcnow() + timedelta(hours=OFFSET)).strftime("%d/%m/%Y %H:%M")
    accion = "" if corte else ('<form method="post" action="/api/panel/corte/cerrar" '
        'onsubmit="return confirm(\'¿Cerrar el corte? Se congelan las ventas y sacas el PDF.\')">'
        '<button class="btn" style="width:100%;margin-top:14px">🔒 Cerrar corte y generar PDF</button></form>')
    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>Corte — MatchBot</title>{_HEAD}
<style>
table{{width:100%;border-collapse:collapse}} td{{padding:9px 6px;border-bottom:1px solid var(--line);font-size:15px}}
td.r{{text-align:right;font-weight:800}} .muted{{color:var(--muted)}}
.gt{{font-size:30px;font-weight:800;text-align:center;margin:8px 0;color:var(--green-d)}}
h2{{color:var(--green-d);font-size:16px;margin:0 0 6px}}
@media print{{header,.noprint{{display:none}} .card{{box-shadow:none;border:1px solid #ccc}}}}
</style></head><body>
<header class="noprint"><div><a href="/panel">← Panel</a><a href="/panel/pos">🛒 Caja</a></div><h1>🧾 Corte</h1></header>
<div class="wrap">{aviso}
<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center">
    <div><h2 style="font-size:18px">Club de Pádel Victoria · {title}</h2><div class="muted">{now}</div></div>
    <button class="btn noprint" onclick="window.print()" style="background:var(--blue)">🖨️ Imprimir / PDF</button>
  </div>
  <div class="gt">Total vendido: ${tot.get('total',0):.0f}</div>
  <h2>Por forma de pago</h2>
  <table>{frows}{mon_row}
    <tr style="border-top:2px solid var(--line)"><td><b>Total vendido</b></td><td class="r">${tot.get('total',0):.0f}</td></tr>
    <tr style="background:#e7f5ec"><td><b>💵 Entró a caja hoy</b><br><small class="muted">efectivo + tarjeta + transferencia (sin monedero)</small></td><td class="r"><b>${entro_caja:.0f}</b></td></tr>
  </table>
  <h2 style="margin-top:16px">Por origen</h2>
  <table>{srows}</table>
  <div class="muted" style="margin-top:8px">{tot.get('n',0)} movimientos</div>
  {rec_block}
  {accion}
</div>
</div></body></html>"""


def conteo_html(msg="", ok=True):
    prods = list_products()
    # agrupar por categoría
    by_cat = {}
    for p in prods:
        by_cat.setdefault(p.get("category") or "Otros", []).append(p)
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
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
        blocks += (f'<div class="card"><h2>{_esc(cat)} <span class="n">({len(items)})</span></h2>'
                   f'<table><tr><th>Producto</th><th class="r">Sistema</th><th>Contado</th><th class="r">Dif.</th></tr>'
                   f'{rows}</table></div>')
    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>Conteo — MatchBot</title>{_HEAD}
<style>
table{{width:100%;border-collapse:collapse}} th,td{{padding:8px 6px;border-bottom:1px solid var(--line);font-size:14px;text-align:left}}
th{{color:var(--muted);font-size:11px;text-transform:uppercase}} td.r{{text-align:right}}
h2{{color:var(--green-d);font-size:15px;margin:0 0 6px}} h2 .n{{color:var(--muted);font-weight:400}}
.cnt{{width:80px;padding:7px;border:1.5px solid var(--line);border-radius:8px;font-size:15px;text-align:right}}
.dd.pos{{color:var(--green-d);font-weight:800}} .dd.neg{{color:var(--danger);font-weight:800}}
.savebar{{position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid var(--line);padding:12px 16px;box-shadow:0 -4px 18px rgba(20,48,36,.08)}}
.savebar .wrap{{padding:0 16px}}
@media print{{header,.savebar,.cnt{{}} }}
</style></head><body>
<header class="noprint"><div><a href="/panel/productos">← Productos</a><a href="/panel/pos">🛒 Caja</a></div><h1>📋 Conteo físico</h1></header>
<div class="wrap">{aviso}
<p class="noprint" style="color:var(--muted);font-size:14px">Cuenta lo que tienes en bodega, escribe el <b>contado</b> y guarda: el sistema ajusta el stock. "Sistema" es lo que debería haber según ventas.</p>
<form method="post" action="/api/panel/conteo" id="cf">
{blocks}
<div style="height:70px"></div>
<div class="savebar"><div class="wrap" style="display:flex;gap:10px;max-width:980px;margin:0 auto">
  <button type="button" class="btn" style="background:var(--blue);flex:0 0 auto" onclick="window.print()">🖨️ Imprimir hoja</button>
  <button class="btn" style="flex:1">💾 Guardar conteo (ajustar stock)</button>
</div></div>
</form>
</div>
<script>
function dif(inp){{
  var sys=parseFloat(inp.dataset.sys||'0');var c=inp.value===''?null:parseFloat(inp.value);
  var d=document.getElementById('d_'+inp.dataset.id);
  if(c===null){{d.textContent='—';d.className='r dd';return;}}
  var diff=c-sys;d.textContent=(diff>0?'+':'')+diff;d.className='r dd '+(diff<0?'neg':(diff>0?'pos':''));
}}
</script>
</body></html>"""


def productos_html(msg="", ok=True):
    prods = list_products()
    aviso = f'<div class="aviso {"ok" if ok else "err"}">{_esc(msg)}</div>' if msg else ""
    rows = "".join(
        f'<div class="pr"><div><b>{_esc(p["name"])}</b> <span class="cat">{_esc(p.get("category") or "")}</span>'
        f'<div style="font-size:12px;color:var(--muted)">stock: {float(p.get("stock") or 0):g}</div></div>'
        f'<div class="pa">'
        f'<form method="post" action="/api/panel/productos/stock" style="display:inline;margin-right:6px">'
        f'<input type="hidden" name="id" value="{p["id"]}">'
        f'<input type="number" name="qty" placeholder="+entrada" style="width:80px;padding:6px;font-size:13px">'
        f'<button class="x" style="color:var(--green-d)">➕</button></form>'
        f'${float(p["price"]):.0f}'
        f'<form method="post" action="/api/panel/productos/borrar" style="display:inline" onsubmit="return confirm(\'¿Quitar?\')">'
        f'<input type="hidden" name="id" value="{p["id"]}"><button class="x">✕</button></form></div></div>'
        for p in prods)
    return f"""<!doctype html><html lang=es><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>Productos — MatchBot</title>{_HEAD}
<style>.pr{{display:flex;justify-content:space-between;align-items:center;padding:10px 0;border-top:1px solid var(--line)}}
.pr:first-of-type{{border-top:0}} .cat{{font-size:11px;font-weight:800;color:var(--blue);background:#eaf2f7;padding:2px 7px;border-radius:6px}}
.pa{{display:flex;align-items:center;gap:8px;font-weight:800}} .x{{background:none;border:0;color:var(--danger);font-size:16px;cursor:pointer}}
label.fld{{display:block;font-size:12px;font-weight:700;color:var(--muted);margin:10px 0 4px;text-transform:uppercase}}
input,textarea{{width:100%;font-size:16px;padding:11px;border:1.5px solid var(--line);border-radius:10px}}
.two{{display:flex;gap:10px}}.two>div{{flex:1}}
</style></head><body>
<header><div><a href="/panel/pos">← Caja</a><a href="/panel/conteo">📋 Conteo físico</a></div><h1>📦 Productos ({len(prods)})</h1></header>
<div class="wrap">{aviso}
<div class="card"><h3 style="margin:0 0 8px">➕ Agregar producto</h3>
  <form method="post" action="/api/panel/productos/add">
    <div class="two"><div><label class="fld">Nombre</label><input name="name" required></div>
    <div><label class="fld">Precio</label><input type="number" name="price" step="5" min="0" required></div>
    <div><label class="fld">Categoría</label><input name="category" placeholder="Bebida, Palas…"></div></div>
    <button class="btn" style="width:100%;margin-top:12px">Guardar</button>
  </form>
  <details style="margin-top:12px"><summary style="cursor:pointer;font-weight:800;color:var(--green-d)">Importar lista (pegar)</summary>
    <form method="post" action="/api/panel/productos/bulk">
      <label class="fld">Una por línea: Nombre, Precio, Categoría</label>
      <textarea name="texto" rows="6" placeholder="Coca 600ml, 30, Bebida"></textarea>
      <button class="btn" style="width:100%;margin-top:8px">Importar</button>
    </form>
  </details>
</div>
<div class="card"><h3 style="margin:0 0 6px">Catálogo</h3>{rows or '<div style="color:#6a807c;text-align:center;padding:16px">Sin productos.</div>'}</div>
</div></body></html>"""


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
