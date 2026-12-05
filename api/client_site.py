"""
MatchBot — Cara al cliente (página pública de reservas), estilo app.

Diseño inspirado en apps de clubes/gimnasios (portada con foto + logo, tira de
calendario, tarjetas limpias, barra inferior). Verde pádel. 100% MatchBot
(local_availability + bookings_mirror), sin Playtomic.

Logo y foto de portada: si existen los settings 'logo_url' / 'hero_url'
(o data URLs), se usan; si no, cae a un diseño con degradado + 🎾.
"""
CLUB_NAME = "Club de Padel Victoria"
TAGLINE = "Reserva tu cancha en segundos"

PAGE = r"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, viewport-fit=cover">
<title>__CLUB__ · Reserva</title>
<style>
:root{
  /* Marca Club de Padel Victoria: verde (árbol), azul (pala), dorado (borde) */
  --green:#2fa84a; --green-d:#1f7a37; --blue:#2a86aa; --blue-d:#1f6a88;
  --gold:#c9a23c; --gold2:#d9b64e;
  --ink:#143024; --muted:#6a807c;
  --bg:#f1f6f3; --card:#fff; --line:#e3ece8; --danger:#c0392b;
  --shadow:0 8px 28px rgba(20,48,36,.10);
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  background:var(--bg);color:var(--ink);line-height:1.45;padding-bottom:84px}
.app{max-width:760px;margin:0 auto;position:relative}

/* ---- Portada ---- */
.hero{position:relative;min-height:196px;background:
  linear-gradient(180deg,rgba(15,80,45,.12) 0%,rgba(20,70,95,.72) 100%),
  var(--hero,linear-gradient(130deg,#2fa84a 0%,#2a86aa 100%));
  background-size:cover;background-position:center;color:#fff;
  padding:16px 18px 20px;display:flex;flex-direction:column;justify-content:space-between;
  border-radius:0 0 26px 26px;box-shadow:var(--shadow);border-bottom:4px solid var(--gold)}
.hero-top{display:flex;justify-content:space-between;align-items:flex-start}
.logo{width:60px;height:60px;border-radius:16px;background:#fff;overflow:hidden;
  display:flex;align-items:center;justify-content:center;box-shadow:0 4px 14px rgba(0,0,0,.25);
  border:2px solid var(--gold)}
.logo img{width:100%;height:100%;object-fit:contain}
.logo .mono{font-size:22px;font-weight:900;color:var(--green);letter-spacing:-1px}
.bell{width:40px;height:40px;border-radius:50%;background:rgba(255,255,255,.18);
  display:flex;align-items:center;justify-content:center;font-size:18px}
.hero-txt h1{margin:0;font-size:23px;font-weight:800;text-shadow:0 2px 10px rgba(0,0,0,.25)}
.hero-txt p{margin:3px 0 0;font-size:14px;opacity:.92}

/* ---- Secciones ---- */
.pad{padding:0 16px}
section{display:none}
section.on{display:block;animation:fade .25s}
@keyframes fade{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}

/* ---- Calendario ---- */
.calhead{display:flex;align-items:center;justify-content:center;gap:10px;margin:16px 0 4px;
  font-weight:800;font-size:16px;text-transform:capitalize}
.cal{display:flex;gap:8px;overflow-x:auto;padding:8px 2px 10px;-webkit-overflow-scrolling:touch}
.day{flex:none;width:52px;text-align:center;cursor:pointer;padding:6px 0;border-radius:14px;transition:.15s}
.day small{display:block;font-size:11px;color:var(--muted);font-weight:700;text-transform:uppercase}
.day b{display:flex;width:38px;height:38px;margin:4px auto 0;align-items:center;justify-content:center;
  border-radius:50%;font-size:16px;font-weight:800;background:#fff;border:1.5px solid var(--line)}
.day.on b{background:var(--green);color:#fff;border-color:var(--green)}
.day.on small{color:var(--green)}

/* ---- Chips deporte ---- */
.chips{display:flex;gap:9px;overflow-x:auto;padding:4px 2px 2px}
.chip{flex:none;background:var(--card);border:1.5px solid var(--line);border-radius:999px;
  padding:9px 16px;font-size:14px;font-weight:700;cursor:pointer;white-space:nowrap;transition:.15s}
.chip small{color:var(--muted);font-weight:600}
.chip.on{background:var(--green);color:#fff;border-color:var(--green)}
.chip.on small{color:rgba(255,255,255,.85)}

/* ---- Tarjetas de cancha ---- */
.court{background:var(--card);border-radius:18px;box-shadow:var(--shadow);padding:15px 15px 7px;margin:12px 0}
.court h3{margin:0;font-size:16px;font-weight:800;display:flex;align-items:center;gap:8px}
.court .sport{font-size:10px;font-weight:800;color:var(--green);background:#e7f5f1;
  padding:3px 8px;border-radius:6px;text-transform:uppercase;letter-spacing:.4px}
.times{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0 8px}
.time{background:#f3f8f6;border:1.5px solid var(--line);border-radius:11px;color:var(--ink);
  padding:10px 14px;font-size:14px;font-weight:800;cursor:pointer;transition:.12s}
.time:active{transform:scale(.95);background:var(--green);color:#fff;border-color:var(--green)}
.time small{display:block;font-size:11px;font-weight:700;color:var(--green);margin-top:1px}
.empty{text-align:center;color:var(--muted);padding:48px 16px;font-size:15px}
.empty .big{font-size:44px;margin-bottom:8px}
.spin{text-align:center;padding:40px;color:var(--muted)}

/* ---- Mis reservas ---- */
.card{background:var(--card);border-radius:18px;box-shadow:var(--shadow);padding:16px;margin:14px 0}
input{width:100%;font-size:16px;padding:13px;border:1.5px solid var(--line);border-radius:12px;
  margin-top:6px;font-family:inherit;background:#fff}
input:focus{outline:none;border-color:var(--green)}
.btn{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:14px;
  padding:15px;font-size:16px;font-weight:800;cursor:pointer;margin-top:14px;transition:.15s}
.btn:active{transform:scale(.98)}
.btn.ghost{background:#fff;color:var(--green);border:1.5px solid var(--green)}
.btn.danger{background:#fff;color:var(--danger);border:1.5px solid var(--danger);margin-top:8px;padding:11px;font-size:14px}
.rsv{background:var(--card);border-radius:18px;box-shadow:var(--shadow);padding:16px;margin:12px 0;
  border-left:5px solid var(--green)}
.rsv .when{font-size:17px;font-weight:800}
.rsv .where{color:var(--muted);font-size:14px;margin-top:3px}
.rsv .tag{display:inline-block;font-size:10px;font-weight:800;color:var(--green);background:#e7f5f1;
  padding:3px 9px;border-radius:6px;margin-top:8px;text-transform:uppercase}
.lbl{font-size:13px;font-weight:800;color:var(--muted);margin:6px 2px 2px;text-transform:uppercase;letter-spacing:.4px}

/* ---- Hoja de confirmación ---- */
.sheet-bg{position:fixed;inset:0;background:rgba(11,31,29,.5);display:none;z-index:60;align-items:flex-end}
.sheet-bg.on{display:flex;animation:fade .2s}
.sheet{background:#fff;width:100%;max-width:760px;margin:0 auto;border-radius:24px 24px 0 0;
  padding:22px 18px calc(26px + env(safe-area-inset-bottom));animation:up .25s}
@keyframes up{from{transform:translateY(100%)}to{transform:none}}
.sheet h2{margin:0 0 4px;font-size:20px}
.sheet .sub{color:var(--muted);font-size:14px;margin-bottom:12px}
.summary{background:#eef7f4;border-radius:14px;padding:14px;font-size:14px;margin-bottom:8px;border:1px solid var(--line)}
.summary b{display:block;font-size:17px;margin-bottom:2px}

/* ---- Barra inferior ---- */
.nav{position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid var(--line);
  display:flex;z-index:40;padding-bottom:env(safe-area-inset-bottom);box-shadow:0 -4px 20px rgba(11,31,29,.06)}
.nav a{flex:1;text-align:center;padding:10px 0 8px;color:var(--muted);text-decoration:none;
  font-size:11px;font-weight:700;cursor:pointer}
.nav a .ic{display:block;font-size:21px;margin-bottom:2px}
.nav a.on{color:var(--green)}

.toast{position:fixed;left:50%;bottom:92px;transform:translateX(-50%) translateY(120px);
  background:var(--ink);color:#fff;padding:13px 20px;border-radius:14px;font-weight:700;
  z-index:80;transition:.35s;max-width:90%;text-align:center;box-shadow:var(--shadow)}
.toast.on{transform:translateX(-50%) translateY(0)}
.toast.ok{background:var(--green)} .toast.err{background:var(--danger)}
</style>
</head>
<body>
<div class="app">
  <div class="hero" id="hero">
    <div class="hero-top">
      <div class="logo" id="logo"><span class="mono">CPV</span></div>
      <div class="bell">🔔</div>
    </div>
    <div class="hero-txt"><h1>__CLUB__</h1><p>__TAGLINE__</p></div>
  </div>

  <!-- RESERVAR -->
  <section class="on" id="sec-r">
    <div class="calhead" id="calhead">—</div>
    <div class="pad"><div class="cal" id="dates"></div></div>
    <div class="pad"><div class="chips" id="sports"></div></div>
    <div class="pad" id="courts"><div class="spin">Cargando canchas…</div></div>
  </section>

  <!-- MIS RESERVAS -->
  <section id="sec-m">
    <div class="pad">
      <div class="card">
        <div class="lbl" style="margin-top:0">Consulta tus reservas</div>
        <input id="myphone" inputmode="numeric" placeholder="Tu teléfono (10 dígitos)" maxlength="14">
        <button class="btn" onclick="loadMine()">Ver mis reservas</button>
      </div>
      <div id="mine"></div>
    </div>
  </section>
</div>

<!-- Hoja de confirmación -->
<div class="sheet-bg" id="sheetbg" onclick="if(event.target===this)closeSheet()">
  <div class="sheet">
    <h2>Confirmar reserva</h2>
    <div class="sub">Revisa los datos y confirma</div>
    <div class="summary" id="sh-sum"></div>
    <input id="bk-name" placeholder="Tu nombre">
    <input id="bk-phone" inputmode="numeric" placeholder="Tu teléfono (10 dígitos)" maxlength="14">
    <button class="btn" id="sh-go" onclick="doBook()">Confirmar reserva</button>
    <button class="btn ghost" onclick="closeSheet()">Cancelar</button>
  </div>
</div>

<!-- Barra inferior -->
<div class="nav">
  <a id="nav-r" class="on" onclick="showTab('r')"><span class="ic">🎾</span>Reservar</a>
  <a id="nav-m" onclick="showTab('m')"><span class="ic">📅</span>Mis reservas</a>
</div>

<div class="toast" id="toast"></div>

<script>
var CFG=null, SEL={sport:null,date:null,court:null,start:null,time:null,dur:90};
var MONTHS=["ene","feb","mar","abr","may","jun","jul","ago","sep","oct","nov","dic"];
var MONTHSF=["enero","febrero","marzo","abril","mayo","junio","julio","agosto","septiembre","octubre","noviembre","diciembre"];
var DOW=["Dom","Lun","Mar","Mié","Jue","Vie","Sáb"];

function toast(m,k){var t=document.getElementById('toast');t.textContent=m;t.className='toast on '+(k||'');
  setTimeout(function(){t.className='toast '+(k||'')},3200);}
function showTab(w){
  document.getElementById('nav-r').classList.toggle('on',w=='r');
  document.getElementById('nav-m').classList.toggle('on',w=='m');
  document.getElementById('sec-r').classList.toggle('on',w=='r');
  document.getElementById('sec-m').classList.toggle('on',w=='m');
  if(w=='m'){var s=localStorage.getItem('mb_phone');if(s)document.getElementById('myphone').value=s;}
  window.scrollTo(0,0);
}
function money(n){return n>0?('$'+Math.round(n)):'';}

async function init(){
  try{CFG=await (await fetch('/api/web/config')).json();}
  catch(e){CFG={sports:[],dates:[],price:0};}
  if(CFG.hero)document.getElementById('hero').style.setProperty('--hero','url('+CFG.hero+')');
  if(CFG.logo)document.getElementById('logo').innerHTML='<img src="'+CFG.logo+'">';
  // deportes
  var sc=document.getElementById('sports');sc.innerHTML='';
  CFG.sports.forEach(function(s,i){
    var c=document.createElement('div');c.className='chip'+(i==0?' on':'');
    c.innerHTML=s.label+' <small>('+s.n_courts+')</small>';
    c.onclick=function(){SEL.sport=s.sport;[].forEach.call(sc.children,function(x){x.classList.remove('on')});
      c.classList.add('on');loadCourts();};
    sc.appendChild(c);if(i==0)SEL.sport=s.sport;
  });
  // fechas
  var dc=document.getElementById('dates');dc.innerHTML='';
  CFG.dates.forEach(function(d,i){
    var dt=new Date(d+'T12:00:00');
    var c=document.createElement('div');c.className='day'+(i==0?' on':'');
    c.innerHTML='<small>'+DOW[dt.getDay()]+'</small><b>'+dt.getDate()+'</b>';
    c.onclick=function(){SEL.date=d;[].forEach.call(dc.children,function(x){x.classList.remove('on')});
      c.classList.add('on');updHead();loadCourts();};
    dc.appendChild(c);if(i==0)SEL.date=d;
  });
  updHead();loadCourts();
}
function updHead(){var dt=new Date(SEL.date+'T12:00:00');
  document.getElementById('calhead').textContent=MONTHSF[dt.getMonth()]+' '+dt.getFullYear();}

async function loadCourts(){
  var box=document.getElementById('courts');box.innerHTML='<div class="spin">Buscando horarios…</div>';
  var data;
  try{data=await (await fetch('/api/web/availability?date='+SEL.date+'&sport='+SEL.sport)).json();}
  catch(e){box.innerHTML='<div class="empty">No se pudo cargar. Reintenta.</div>';return;}
  if(data.closed){box.innerHTML='<div class="empty"><div class="big">🚫</div><b>Cerrado'+(data.reason?' · '+data.reason:'')+'</b><br>Ese día el club no abre. Elige otro.</div>';return;}
  var courts=(data.courts||[]).filter(function(c){return c.slots.length});
  if(!courts.length){box.innerHTML='<div class="empty"><div class="big">🗓️</div>No hay horarios libres ese día.<br>Prueba otro.</div>';return;}
  box.innerHTML='';
  courts.forEach(function(c){
    var el=document.createElement('div');el.className='court';
    var times=c.slots.map(function(s){
      var pr=(s.price&&s.price>0)?('<small>$'+Math.round(s.price)+'</small>'):'';
      return '<button class="time" onclick=\'pick('+JSON.stringify(c.name)+','+JSON.stringify(s.start_utc)+','+JSON.stringify(s.time)+','+s.duration+','+(s.price||0)+')\'>'+s.time+pr+'</button>';
    }).join('');
    el.innerHTML='<h3>'+c.name+' <span class="sport">'+c.sport_label+'</span></h3><div class="times">'+times+'</div>';
    box.appendChild(el);
  });
}

function pick(court,start,time,dur,price){
  SEL.court=court;SEL.start=start;SEL.time=time;SEL.dur=dur;
  var dt=new Date(SEL.date+'T12:00:00');price=price||CFG.price||0;
  document.getElementById('sh-sum').innerHTML='<b>'+court+'</b>'+DOW[dt.getDay()]+' '+dt.getDate()+' '+
    MONTHS[dt.getMonth()]+' · '+time+' h · '+dur+' min'+(price>0?(' · '+money(price)):'');
  var sp=localStorage.getItem('mb_phone'),sn=localStorage.getItem('mb_name');
  if(sp)document.getElementById('bk-phone').value=sp;
  if(sn)document.getElementById('bk-name').value=sn;
  document.getElementById('sheetbg').classList.add('on');
}
function closeSheet(){document.getElementById('sheetbg').classList.remove('on');}

async function doBook(){
  var name=document.getElementById('bk-name').value.trim();
  var phone=document.getElementById('bk-phone').value.replace(/\D/g,'');
  if(name.length<2)return toast('Escribe tu nombre','err');
  if(phone.length<10)return toast('Teléfono de 10 dígitos','err');
  var btn=document.getElementById('sh-go');btn.disabled=true;btn.textContent='Reservando…';
  var r;
  try{r=await (await fetch('/api/web/reservar',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({court:SEL.court,start_utc:SEL.start,duration:SEL.dur,name:name,phone:phone})})).json();}
  catch(e){r={ok:false,error:'Error de conexión'};}
  btn.disabled=false;btn.textContent='Confirmar reserva';
  if(r.ok){localStorage.setItem('mb_phone',phone);localStorage.setItem('mb_name',name);
    closeSheet();toast('¡Reserva confirmada! 🎾','ok');loadCourts();}
  else{toast(r.error||'No se pudo reservar','err');loadCourts();}
}

async function loadMine(){
  var phone=document.getElementById('myphone').value.replace(/\D/g,'');
  if(phone.length<10)return toast('Teléfono de 10 dígitos','err');
  localStorage.setItem('mb_phone',phone);
  var box=document.getElementById('mine');box.innerHTML='<div class="spin">Buscando…</div>';
  var data;
  try{data=await (await fetch('/api/web/mis-reservas?phone='+phone)).json();}
  catch(e){box.innerHTML='<div class="empty">No se pudo cargar.</div>';return;}
  var rsv=data.reservas||[];
  if(!rsv.length){box.innerHTML='<div class="empty"><div class="big">📭</div>No tienes reservas próximas.</div>';return;}
  box.innerHTML='';
  rsv.forEach(function(r){
    var dt=new Date(r.start_local);
    var el=document.createElement('div');el.className='rsv';
    var ch=(CFG&&CFG.cancel_hours)||12;
    var cb=r.can_cancel?('<button class="btn danger" onclick=\'cancelRsv('+JSON.stringify(r.match_id)+')\'>Cancelar reserva</button>'):
      '<div style="font-size:12px;color:var(--muted);margin-top:8px">⏰ Para cancelar debe ser al menos '+ch+' h antes. Llama al club.</div>';
    el.innerHTML='<div class="when">'+DOW[dt.getDay()]+' '+dt.getDate()+' '+MONTHS[dt.getMonth()]+' · '+
      ('0'+dt.getHours()).slice(-2)+':'+('0'+dt.getMinutes()).slice(-2)+' h</div>'+
      '<div class="where">'+r.court+' · '+r.duration+' min</div><div class="tag">'+r.sport_label+'</div>'+cb;
    box.appendChild(el);
  });
}
async function cancelRsv(mid){
  if(!confirm('¿Seguro que quieres cancelar esta reserva?'))return;
  var phone=document.getElementById('myphone').value.replace(/\D/g,'');var r;
  try{r=await (await fetch('/api/web/cancelar',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({match_id:mid,phone:phone})})).json();}
  catch(e){r={ok:false,error:'Error de conexión'};}
  if(r.ok){toast('Reserva cancelada','ok');loadMine();}else{toast(r.error||'No se pudo cancelar','err');}
}

init();
</script>
</body>
</html>"""


def page() -> str:
    html = PAGE.replace("__CLUB__", CLUB_NAME).replace("__TAGLINE__", TAGLINE)
    return html
