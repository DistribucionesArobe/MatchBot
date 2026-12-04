"""
MatchBot — Cara al cliente (página pública de reservas).

Página bonita y móvil para el Club de Padel Victoria:
  • Reservar: deporte → fecha → cancha → hora → datos → listo.
  • Mis reservas: el cliente ve sus reservas por teléfono y puede cancelar.

Se apoya 100% en MatchBot (local_availability + bookings_mirror), sin Playtomic.
El HTML/CSS/JS va embebido (self-contained) y consume /api/web/*.
"""

CLUB_NAME = "Club de Padel Victoria"

PAGE = r"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
<title>__CLUB__ · Reserva tu cancha</title>
<style>
:root{
  --green:#0b6b5f; --green-d:#074e45; --green-l:#13897a;
  --lime:#c7f24a; --ink:#0b1f1d; --muted:#5f7572;
  --bg:#eef4f2; --card:#ffffff; --line:#dde7e4; --danger:#c0392b;
  --radius:16px; --shadow:0 6px 24px rgba(11,31,29,.08);
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  background:var(--bg);color:var(--ink);line-height:1.45}
.wrap{max-width:760px;margin:0 auto;padding:0 16px 120px}
header{background:linear-gradient(135deg,var(--green) 0%,var(--green-d) 100%);
  color:#fff;padding:22px 16px 26px;border-radius:0 0 26px 26px;box-shadow:var(--shadow)}
.hd-in{max-width:760px;margin:0 auto;display:flex;align-items:center;gap:12px}
.logo{width:46px;height:46px;border-radius:14px;background:var(--lime);
  display:flex;align-items:center;justify-content:center;font-size:26px;flex:none}
.hd-t h1{margin:0;font-size:20px;font-weight:800;letter-spacing:.2px}
.hd-t p{margin:2px 0 0;font-size:13px;opacity:.85}
.tabs{display:flex;gap:8px;margin:18px auto 0;max-width:760px}
.tab{flex:1;background:rgba(255,255,255,.14);color:#fff;border:0;border-radius:12px;
  padding:11px;font-size:15px;font-weight:700;cursor:pointer;transition:.15s}
.tab.on{background:#fff;color:var(--green)}
section{display:none;margin-top:18px}
section.on{display:block;animation:fade .25s}
@keyframes fade{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.lbl{font-size:13px;font-weight:700;color:var(--muted);margin:18px 2px 8px;text-transform:uppercase;letter-spacing:.4px}
.chips{display:flex;gap:9px;overflow-x:auto;padding:2px 2px 6px;-webkit-overflow-scrolling:touch}
.chip{flex:none;background:var(--card);border:1.5px solid var(--line);border-radius:999px;
  padding:10px 16px;font-size:14px;font-weight:700;cursor:pointer;white-space:nowrap;transition:.15s}
.chip small{display:block;font-weight:600;font-size:11px;color:var(--muted)}
.chip.on{background:var(--green);color:#fff;border-color:var(--green)}
.chip.on small{color:rgba(255,255,255,.85)}
.date-chip{text-align:center;min-width:62px;line-height:1.2}
.date-chip b{font-size:17px;display:block}
.court{background:var(--card);border-radius:var(--radius);box-shadow:var(--shadow);
  padding:14px 14px 6px;margin:12px 0}
.court h3{margin:0 0 4px;font-size:16px;display:flex;align-items:center;gap:8px}
.court .sport{font-size:11px;font-weight:800;color:var(--green);background:#e7f5f1;
  padding:3px 8px;border-radius:6px;text-transform:uppercase;letter-spacing:.4px}
.times{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0 8px}
.time{background:#f3f8f6;border:1.5px solid var(--line);border-radius:10px;
  padding:9px 12px;font-size:14px;font-weight:700;cursor:pointer;transition:.12s}
.time:active{transform:scale(.96)}
.time.full{opacity:.35}
.empty{text-align:center;color:var(--muted);padding:40px 16px;font-size:15px}
.empty .big{font-size:40px;margin-bottom:8px}
.card{background:var(--card);border-radius:var(--radius);box-shadow:var(--shadow);padding:16px;margin:12px 0}
input{width:100%;font-size:16px;padding:13px;border:1.5px solid var(--line);
  border-radius:12px;margin-top:6px;font-family:inherit;background:#fff}
input:focus{outline:none;border-color:var(--green)}
.btn{display:block;width:100%;background:var(--green);color:#fff;border:0;border-radius:14px;
  padding:15px;font-size:16px;font-weight:800;cursor:pointer;margin-top:14px;transition:.15s}
.btn:active{transform:scale(.98)}
.btn.ghost{background:#fff;color:var(--green);border:1.5px solid var(--green)}
.btn.danger{background:#fff;color:var(--danger);border:1.5px solid var(--danger);margin-top:8px;padding:11px;font-size:14px}
.rsv{background:var(--card);border-radius:var(--radius);box-shadow:var(--shadow);
  padding:15px;margin:12px 0;border-left:5px solid var(--green)}
.rsv .when{font-size:17px;font-weight:800}
.rsv .where{color:var(--muted);font-size:14px;margin-top:3px}
.rsv .tag{display:inline-block;font-size:11px;font-weight:800;color:var(--green);
  background:#e7f5f1;padding:3px 9px;border-radius:6px;margin-top:8px;text-transform:uppercase}
.sheet-bg{position:fixed;inset:0;background:rgba(11,31,29,.5);display:none;z-index:50;align-items:flex-end}
.sheet-bg.on{display:flex;animation:fade .2s}
.sheet{background:#fff;width:100%;max-width:760px;margin:0 auto;border-radius:22px 22px 0 0;
  padding:22px 18px calc(22px + env(safe-area-inset-bottom));animation:up .25s}
@keyframes up{from{transform:translateY(100%)}to{transform:none}}
.sheet h2{margin:0 0 4px;font-size:19px}
.sheet .sub{color:var(--muted);font-size:14px;margin-bottom:12px}
.summary{background:#f3f8f6;border-radius:12px;padding:13px;font-size:15px;margin-bottom:6px}
.summary b{display:block;font-size:17px}
.toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%) translateY(120px);
  background:var(--ink);color:#fff;padding:13px 20px;border-radius:14px;font-weight:700;
  z-index:80;transition:.35s;max-width:90%;text-align:center;box-shadow:var(--shadow)}
.toast.on{transform:translateX(-50%) translateY(0)}
.toast.ok{background:var(--green)}
.toast.err{background:var(--danger)}
.foot{text-align:center;color:var(--muted);font-size:12px;margin-top:30px}
.spin{text-align:center;padding:40px;color:var(--muted)}
</style>
</head>
<body>
<header>
  <div class="hd-in">
    <div class="logo">🎾</div>
    <div class="hd-t"><h1>__CLUB__</h1><p>Reserva tu cancha en segundos</p></div>
  </div>
  <div class="tabs">
    <button class="tab on" id="tab-r" onclick="showTab('r')">Reservar</button>
    <button class="tab" id="tab-m" onclick="showTab('m')">Mis reservas</button>
  </div>
</header>

<div class="wrap">
  <!-- RESERVAR -->
  <section class="on" id="sec-r">
    <div class="lbl">Deporte</div>
    <div class="chips" id="sports"></div>
    <div class="lbl">Día</div>
    <div class="chips" id="dates"></div>
    <div id="courts"><div class="spin">Cargando canchas…</div></div>
  </section>

  <!-- MIS RESERVAS -->
  <section id="sec-m">
    <div class="card">
      <div class="lbl" style="margin-top:0">Consulta tus reservas</div>
      <input id="myphone" inputmode="numeric" placeholder="Tu teléfono (10 dígitos)" maxlength="14">
      <button class="btn" onclick="loadMine()">Ver mis reservas</button>
    </div>
    <div id="mine"></div>
  </section>

  <div class="foot">🎾 __CLUB__ · Reservas en línea</div>
</div>

<!-- Hoja de confirmación -->
<div class="sheet-bg" id="sheetbg" onclick="if(event.target===this)closeSheet()">
  <div class="sheet">
    <h2 id="sh-title">Confirmar reserva</h2>
    <div class="sub" id="sh-sub"></div>
    <div class="summary" id="sh-sum"></div>
    <input id="bk-name" placeholder="Tu nombre">
    <input id="bk-phone" inputmode="numeric" placeholder="Tu teléfono (10 dígitos)" maxlength="14">
    <button class="btn" id="sh-go" onclick="doBook()">Confirmar reserva</button>
    <button class="btn ghost" onclick="closeSheet()">Cancelar</button>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
var CFG=null, SEL={sport:null,date:null,court:null,start:null,time:null};
var MONTHS=["ene","feb","mar","abr","may","jun","jul","ago","sep","oct","nov","dic"];
var DOW=["Dom","Lun","Mar","Mié","Jue","Vie","Sáb"];

function toast(msg,kind){var t=document.getElementById('toast');t.textContent=msg;
  t.className='toast on '+(kind||'');setTimeout(function(){t.className='toast '+(kind||'')},3200);}
function showTab(w){document.getElementById('tab-r').classList.toggle('on',w=='r');
  document.getElementById('tab-m').classList.toggle('on',w=='m');
  document.getElementById('sec-r').classList.toggle('on',w=='r');
  document.getElementById('sec-m').classList.toggle('on',w=='m');
  if(w=='m'){var s=localStorage.getItem('mb_phone');if(s){document.getElementById('myphone').value=s;}}}

function money(n){return n>0?('$'+Math.round(n)):'';}

async function init(){
  try{CFG=await (await fetch('/api/web/config')).json();}catch(e){CFG={club:'__CLUB__',sports:[],dates:[]};}
  // sports
  var sc=document.getElementById('sports');sc.innerHTML='';
  CFG.sports.forEach(function(s,i){
    var c=document.createElement('div');c.className='chip'+(i==0?' on':'');
    c.innerHTML=s.label+'<small>'+s.n_courts+' cancha'+(s.n_courts>1?'s':'')+'</small>';
    c.onclick=function(){SEL.sport=s.sport;[].forEach.call(sc.children,function(x){x.classList.remove('on')});
      c.classList.add('on');loadCourts();};
    sc.appendChild(c);if(i==0)SEL.sport=s.sport;
  });
  // dates
  var dc=document.getElementById('dates');dc.innerHTML='';
  CFG.dates.forEach(function(d,i){
    var dt=new Date(d+'T12:00:00');
    var c=document.createElement('div');c.className='chip date-chip'+(i==0?' on':'');
    c.innerHTML='<small>'+DOW[dt.getDay()]+'</small><b>'+dt.getDate()+'</b><small>'+MONTHS[dt.getMonth()]+'</small>';
    c.onclick=function(){SEL.date=d;[].forEach.call(dc.children,function(x){x.classList.remove('on')});
      c.classList.add('on');loadCourts();};
    dc.appendChild(c);if(i==0)SEL.date=d;
  });
  loadCourts();
}

async function loadCourts(){
  var box=document.getElementById('courts');box.innerHTML='<div class="spin">Buscando horarios…</div>';
  var data;
  try{data=await (await fetch('/api/web/availability?date='+SEL.date+'&sport='+SEL.sport)).json();}
  catch(e){box.innerHTML='<div class="empty">No se pudo cargar. Reintenta.</div>';return;}
  var courts=(data.courts||[]).filter(function(c){return c.slots.length});
  if(!courts.length){box.innerHTML='<div class="empty"><div class="big">🗓️</div>No hay horarios libres ese día.<br>Prueba otro día.</div>';return;}
  box.innerHTML='';
  courts.forEach(function(c){
    var el=document.createElement('div');el.className='court';
    var times=c.slots.map(function(s){
      return '<button class="time" onclick=\'pick('+JSON.stringify(c.name)+','+JSON.stringify(s.start_utc)+','+JSON.stringify(s.time)+','+s.duration+')\'>'+s.time+'</button>';
    }).join('');
    el.innerHTML='<h3>'+c.name+' <span class="sport">'+c.sport_label+'</span></h3><div class="times">'+times+'</div>';
    box.appendChild(el);
  });
}

function pick(court,start,time,dur){
  SEL.court=court;SEL.start=start;SEL.time=time;SEL.dur=dur;
  var dt=new Date(SEL.date+'T12:00:00');
  document.getElementById('sh-sub').textContent='Revisa los datos y confirma';
  var price=CFG.price||0;
  document.getElementById('sh-sum').innerHTML=
    '<b>'+court+'</b>'+DOW[dt.getDay()]+' '+dt.getDate()+' '+MONTHS[dt.getMonth()]+
    ' · '+time+' h · '+dur+' min'+(price>0?(' · '+money(price)):'');
  var sp=localStorage.getItem('mb_phone');var sn=localStorage.getItem('mb_name');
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
  if(r.ok){
    localStorage.setItem('mb_phone',phone);localStorage.setItem('mb_name',name);
    closeSheet();toast('¡Reserva confirmada! 🎾','ok');loadCourts();
  }else{toast(r.error||'No se pudo reservar','err');loadCourts();}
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
    var cancelBtn=r.can_cancel?('<button class="btn danger" onclick=\'cancelRsv('+JSON.stringify(r.match_id)+')\'>Cancelar reserva</button>'):
      '<div style="font-size:12px;color:var(--muted);margin-top:8px">Para cancelar, llama al club.</div>';
    el.innerHTML='<div class="when">'+DOW[dt.getDay()]+' '+dt.getDate()+' '+MONTHS[dt.getMonth()]+' · '+
      ('0'+dt.getHours()).slice(-2)+':'+('0'+dt.getMinutes()).slice(-2)+' h</div>'+
      '<div class="where">'+r.court+' · '+r.duration+' min</div>'+
      '<div class="tag">'+r.sport_label+'</div>'+cancelBtn;
    box.appendChild(el);
  });
}

async function cancelRsv(mid){
  if(!confirm('¿Seguro que quieres cancelar esta reserva?'))return;
  var phone=document.getElementById('myphone').value.replace(/\D/g,'');
  var r;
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
    return PAGE.replace("__CLUB__", CLUB_NAME)
