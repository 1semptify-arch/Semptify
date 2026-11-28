"""
Semptify Free API Pack — v1.0
FastAPI Router

Migrated from app/routers/free_api.py into the free_api SDK module.
All endpoints mounted at /freeapi/*
"""

import logging

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from app.modules.free_api_pack import api

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/freeapi", tags=["Free API Pack"])


# ---------------- PROPERTY LOOKUP ----------------


@router.get("/property/parcel")
async def property_parcel(county: str, parcel_id: str):
    """Lookup parcel by county and parcel ID."""
    return await api.property.lookup_parcel(county, parcel_id)


@router.get("/property/address")
async def property_address(county: str, address: str):
    """Lookup property by county and address."""
    return await api.property.lookup_address(county, address)


# ---------------- LANDLORD LOOKUP ----------------


@router.get("/landlord/business")
async def landlord_business(name: str):
    """Search MN Secretary of State business records."""
    return await api.landlord.lookup_business(name)


@router.get("/landlord/owner")
async def landlord_owner(property_id: str):
    """Lookup property owner via HUD/county records."""
    return await api.landlord.lookup_owner(property_id)


# ---------------- COURT SCRAPER ----------------


@router.get("/courts/evictions")
async def court_evictions(name: str):
    """Search MN court eviction records by party name."""
    return await api.courts.search_evictions(name)


@router.get("/courts/federal")
async def court_federal(query: str):
    """Search federal court cases via CourtListener."""
    return await api.courts.fetch_federal_cases(query)


# ---------------- VIOLATIONS ----------------


@router.get("/violations/city")
async def city_violations(city: str, address: str):
    """Lookup city inspection violations for an address."""
    return await api.violations.city_inspections(city, address)


@router.get("/violations/environment")
async def env_violations(facility: str):
    """Lookup EPA/MPCA environmental violations."""
    return await api.violations.environmental_violations(facility)


# ---------------- INSPECTIONS ----------------


@router.get("/inspections/hud")
async def hud_inspection(property_id: str):
    """Lookup HUD REAC inspection scores."""
    return await api.inspections.hud_reac(property_id)


@router.get("/inspections/local")
async def local_inspection(city: str, address: str):
    """Lookup local inspection records."""
    return await api.inspections.local_inspections(city, address)


# ---------------- STATUTES ----------------


@router.get("/statutes")
async def statute(section: str):
    """Retrieve MN statute text by section number."""
    return await api.statutes.get_statute(section)


# ---------------- LANDLORD DOSSIER ----------------


@router.get("/lihtc")
async def lihtc_search(
    name: str | None = None,
    address: str | None = None,
    city: str | None = None,
    state: str = "MN",
    hud_id: str | None = None,
):
    """Search HUD LIHTC (Low-Income Housing Tax Credit) properties — live eGIS query."""
    return await api.lihtc.search(
        name=name, address=address, city=city, state=state, hud_id=hud_id
    )


@router.get("/dossier")
async def landlord_dossier(
    name: str | None = None,
    address: str | None = None,
    county: str | None = None,
    city: str | None = None,
    property_id: str | None = None,
    state: str = "MN",
):
    """Composite landlord dossier — fans one query across property, business,
    HUD, LIHTC, court, and violation sources. Deep-links for walled portals (MCRO, SOS)."""
    return await api.dossier.dossier(
        name=name, address=address, county=county, city=city, property_id=property_id, state=state
    )


@router.get("/dossier/page", response_class=HTMLResponse)
async def landlord_dossier_page():
    """Single-page UI for the landlord dossier lookup."""
    return HTMLResponse(_DOSSIER_PAGE_HTML)


_DOSSIER_PAGE_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Landlord Dossier — Semptify</title>
<style>
:root{--ink:#1f2937;--mut:#6b7280;--line:#e5e7eb;--bg:#f9fafb;--acc:#6B8E6B;--warn:#b45309}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 system-ui,sans-serif;color:var(--ink);background:var(--bg)}
.wrap{max-width:960px;margin:0 auto;padding:24px 16px}
h1{font-size:1.6rem;margin:0 0 4px}p.sub{color:var(--mut);margin:0 0 20px}
form{display:grid;grid-template-columns:2fr 2fr 1fr 1fr;gap:10px;background:#fff;border:1px solid var(--line);border-radius:10px;padding:16px}
label{font-size:.8rem;color:var(--mut);display:block;margin-bottom:2px}
input,select{width:100%;padding:8px;border:1px solid var(--line);border-radius:6px;font:inherit}
button{grid-column:1/-1;background:var(--acc);color:#fff;border:0;border-radius:8px;padding:12px;font-size:1rem;cursor:pointer}
button:disabled{opacity:.5}
#out{margin-top:20px}
.card{background:#fff;border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:14px}
.card h2{font-size:1.05rem;margin:0 0 8px;border-bottom:1px solid var(--line);padding-bottom:6px}
table{border-collapse:collapse;width:100%;font-size:.85rem}
td,th{border-bottom:1px solid var(--line);padding:5px 8px;text-align:left;vertical-align:top}
th{color:var(--mut);font-weight:600}
.tag{display:inline-block;background:#eef2ee;color:#3f5a3f;border-radius:4px;padding:1px 7px;font-size:.75rem;margin:2px 4px 2px 0}
a{color:var(--acc)}
.links a{display:inline-block;margin:4px 10px 4px 0}
.note{color:var(--mut);font-size:.85rem;font-style:italic}
@media(max-width:700px){form{grid-template-columns:1fr 1fr}button{grid-column:1/-1}}
</style></head><body><div class="wrap">
<h1>Landlord Dossier</h1>
<p class="sub">One search across county parcels, business filings, HUD records, court indexes, and code violations. Public records only — no accounts, no cost.</p>
<form id="f">
<div><label>Owner / LLC / person name</label><input name="name" placeholder="e.g. Vista Ridge, LP"></div>
<div><label>Street address</label><input name="address" placeholder="e.g. 861 Vista Blvd"></div>
<div><label>County</label><select name="county"><option value="">—</option><option>Dakota</option><option>Hennepin</option><option>Ramsey</option><option>Washington</option><option>Carver</option><option>Scott</option></select></div>
<div><label>City (for violations)</label><input name="city" placeholder="e.g. Eagan"></div>
<button type="submit">Build dossier</button>
</form>
<div id="out"></div>
</div>
<script>
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function tbl(rows,cols){if(!rows||!rows.length)return '<p class="note">No records.</p>';
 return '<table><tr>'+cols.map(c=>'<th>'+esc(c[1])+'</th>').join('')+'</tr>'+rows.slice(0,25).map(r=>'<tr>'+cols.map(c=>'<td>'+esc(r[c[0]]??'—')+'</td>').join('')+'</tr>').join('')+'</table>';}
function sect(t,inner){return '<div class="card"><h2>'+esc(t)+'</h2>'+inner+'</div>';}
document.getElementById('f').addEventListener('submit',async e=>{
 e.preventDefault();const b=e.target.querySelector('button');b.disabled=true;b.textContent='Searching public records…';
 const q=new URLSearchParams(new FormData(e.target)).toString();
 try{
  const r=await fetch('/freeapi/dossier?'+q);const d=await r.json();
  let h='';
  const doss=d.dossier||{};
  // parcels by owner
  let parcels=[];(doss.parcels_by_owner||[]).forEach(o=>parcels=parcels.concat(o.parcels||[]));
  if(!parcels.length)(doss.parcels_by_address||[]).forEach(o=>(o.results||[]).forEach(x=>parcels.push(x)));
  if(parcels.length){
    h+=sect('Parcels ('+(doss.total_parcels||parcels.length)+(doss.total_parcels>parcels.length?' shown '+parcels.length:'')+')',
      tbl(parcels.map(p=>({a:p.SITEADDRESS||p.ADDRESS||'',o:p.FULLNAME||p.OWNER_NAME||'',v:p.TOTALVAL||p.TOTAL_VALUE||'',t:p.TOTAL_TAX||'',y:p.YEAR_BUILT||'',pin:p.TAXPIN||p.PIN||''})),[['a','Address'],['o','Owner'],['pin','PIN'],['v','Value'],['t','Tax'],['y','Built']]));
  }
  // business
  const biz=doss.business_entity||{};
  h+=sect('Business entity (MN SOS)', biz.note?'<p class="note">'+esc(biz.note)+'</p>':'<p class="note">See deep links below — SOS portal needs a browser.</p>');
  // hud
  const hud=doss.hud_property;
  if(hud&&hud.owner)h+=sect('HUD property record',tbl([hud.owner],Object.keys(hud.owner).slice(0,10).map(k=>[k,k])));
  // lihtc
  const li=doss.lihtc||{};
  if((li.properties||[]).length)h+=sect('LIHTC subsidized housing ('+li.properties.length+')',
    '<p class="note">'+esc(li.note||'')+'</p>'+tbl(li.properties.map(p=>({pr:p.PROJECT||'',co:p.COMPANY||'',ad:(p.STD_ADDR||'')+', '+(p.STD_CITY||'')+' '+(p.STD_ST||''),li:p.LI_UNITS??'',n:p.N_UNITS??'',id:p.HUD_ID||''})),[['pr','Project'],['co','Owner/agent'],['ad','Address'],['li','LI units'],['n','Total units'],['id','HUD ID']]));
  else if(li.note)h+=sect('LIHTC subsidized housing','<p class="note">'+esc(li.note)+'</p>');
  // evictions
  h+=sect('Court records (MN)', '<p class="note">MCRO blocks automated search — use the deep link to check evictions, rent escrow, and conciliation cases by name.</p>');
  // violations
  const vio=doss.violations;
  if(vio&&(vio.inspections||[]).length)h+=sect('Code violations / inspections',tbl(vio.inspections,Object.keys(vio.inspections[0]).slice(0,8).map(k=>[k,k])));
  // deep links
  const L=d.deep_links||{};const links=Object.entries(L).filter(([k,v])=>v).map(([k,v])=>'<a href="'+esc(v)+'" target="_blank" rel="noopener">'+esc(k.replace(/_/g,' '))+'</a>').join('');
  h+=sect('Official lookups', '<div class="links">'+links+'</div>');
  document.getElementById('out').innerHTML=h||'<div class="card"><p>No data returned — try a name or address.</p></div>';
 }catch(err){document.getElementById('out').innerHTML='<div class="card"><p>Lookup failed: '+esc(err.message)+'</p></div>';}
 b.disabled=false;b.textContent='Build dossier';
});
</script></body></html>"""
