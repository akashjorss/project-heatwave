import gzip, json, pickle, re
from pathlib import Path
import pandas as pd
HERE=Path(__file__).resolve().parent
_SNAP=HERE.parent/'data'/'snapshots'/'remit.json.gz'
if _SNAP.exists():
    with gzip.open(_SNAP,'rt',encoding='utf-8') as _fh:
        _raw=json.load(_fh)
    D={'fleet':[{'tranche':k,'puissance_installee':v} for k,v in _raw['fleet'].items()],'notices':_raw['notices']}
else:
    D=pickle.load(open(HERE/'data'/'remit.pkl','rb'))
PLANTS={'BELLEVILLE':('belleville','CNPE Belleville'),'BLAYAIS':('blayais','CNPE Blayais'),'BUGEY':('bugey','CNPE Bugey'),
 'CATTENOM':('cattenom','CNPE Cattenom'),'CHINON':('chinon','CNPE Chinon B'),'CHOOZ':('chooz','CNPE Chooz B'),'CIVAUX':('civaux','CNPE Civaux'),
 'CRUAS':('cruas','CNPE Cruas'),'DAMPIERRE':('dampierre','CNPE Dampierre'),'FLAMANVILLE':('flamanville','CNPE Flamanville'),
 'GOLFECH':('golfech','CNPE Golfech'),'GRAVELINES':('gravelines','CNPE Gravelines'),'NOGENT':('nogent','CNPE Nogent'),
 'PALUEL':('paluel','CNPE Paluel'),'PENLY':('penly','CNPE Penly'),'ST ALBAN':('st_alban','CNPE Saint-Alban'),
 'ST LAURENT':('saint_laurent','CNPE Saint-Laurent B'),'TRICASTIN':('tricastin','CNPE Tricastin')}
def fleet_norm(t):
    t=t.replace('ST-LAURENT B','ST LAURENT').replace('ST-ALBAN','ST ALBAN').replace('CHINON B','CHINON').replace('CHOOZ B','CHOOZ')
    return t
FLEET={fleet_norm(f['tranche']):float(f['puissance_installee']) for f in D['fleet']}
FLEET_TOTAL=sum(FLEET.values())
def plant(nom):
    for k,v in PLANTS.items():
        if nom.startswith(k+' '): return v
    return None
def ts(s): return pd.Timestamp(s).tz_convert('UTC')
NOT=[n for n in D['notices'] if n['nom'] in FLEET and n['type'] in ('Planifiée','Fortuite')]
for n in NOT:
    n['_pub']=ts(n['date_de_publication']); n['_a']=ts(n['date_de_debut']); n['_b']=ts(n['date_de_fin'])
    n['_env']=bool(re.search('environnement',(n.get('cause') or '')+' '+(n.get('information_complementaire') or ''),re.I))
def known(asof, units=None):
    latest={}
    for n in NOT:
        if n['_pub']>asof or (units and n['nom'] not in units): continue
        k=n['identifiant']
        if k not in latest or n['numero_de_version']>latest[k]['numero_de_version']: latest[k]=n
    return [n for n in latest.values() if n['status'] not in ('Annulée','Supprimée') and n.get('puissance_disponible_mw') is not None]
def unit_avail(notices, unit, t0, t1):
    """min published available MW of a unit over [t0,t1)."""
    cap=FLEET[unit]; a=cap
    for n in notices:
        if n['nom']==unit and n['_a']<t1 and n['_b']>t0: a=min(a,float(n['puissance_disponible_mw']))
    return a
def hourly_avail(asof, units, hours):
    ks=known(asof, set(units))
    return {u:[unit_avail(ks,u,h,h+pd.Timedelta(hours=1)) for h in hours] for u in units}, ks
def national_state(asof):
    ks=known(asof)
    H=pd.Timedelta(hours=1)
    def offline_at(t): return sum(FLEET[u]-unit_avail(ks,u,t,t+H) for u in FLEET)
    hours=[asof+pd.Timedelta(hours=i) for i in range(73)]
    off=[offline_at(t) for t in hours]
    env_now=sum(FLEET[u]-unit_avail([n for n in ks if n['_env']],u,asof,asof+H) for u in FLEET)
    env_max=max(sum(FLEET[u]-unit_avail([n for n in ks if n['_env']],u,t,t+H) for u in FLEET) for t in hours[::3])
    plants={}
    horizon_end=asof+pd.Timedelta(hours=72)
    for n in ks:
        if n['_a']<horizon_end and n['_b']>asof and float(n['puissance_disponible_mw'])<FLEET[n['nom']]:
            pk,pn=plant(n['nom'])
            plants.setdefault(pk,{'plant_key':pk,'plant_name':pn,'notices':[]})['notices'].append(n)
    out_plants=[]
    for pk,p in plants.items():
        units=sorted(u for u in FLEET if plant(u)[0]==pk)
        now=sum(unit_avail(ks,u,asof,asof+H) for u in units)
        d24=sum(unit_avail(ks,u,asof+pd.Timedelta(hours=24),asof+pd.Timedelta(hours=25)) for u in units)
        mn72=min(sum(unit_avail(ks,u,t,t+H) for u in units) for t in hours)
        out_plants.append({'plant_key':pk,'plant_name':p['plant_name'],'installed_mw':round(sum(FLEET[u] for u in units)),
          'available_mw_now':round(now),'available_mw_24h':round(d24),'min_available_mw_72h':round(mn72),
          'environmental_constraint':any(n['_env'] for n in p['notices']),'notices':p['notices']})
    return {'fleet_installed_mw':round(FLEET_TOTAL),'offline_now_mw':round(off[0]),'offline_24h_mw':round(off[24]),
            'offline_max_72h_mw':round(max(off)),'offline_env_now_mw':round(env_now),'offline_env_max_72h_mw':round(env_max),
            'plants':sorted(out_plants,key=lambda p:p['available_mw_now']-p['installed_mw'])}
def env_recoverable(asof, hours):
    """Per plant, the MW that published environmental notices remove, hour by hour.

    Recoverable MW of a unit = availability ignoring environmental notices minus availability with all
    notices, so a unit that is also in maintenance recovers nothing. Uses only notices published at or before as_of.
    """
    ks=known(asof); non_env=[n for n in ks if not n['_env']]
    H=pd.Timedelta(hours=1); out={}
    for u in sorted(FLEET):
        rec=[unit_avail(non_env,u,t,t+H)-unit_avail(ks,u,t,t+H) for t in hours]
        if max(rec)<=0: continue
        pk,pn=plant(u)
        p=out.setdefault(pk,{'plant_key':pk,'plant_name':pn,'units':{},'notices':[]})
        p['units'][u]=rec
        for n in ks:
            if n['_env'] and n['nom']==u and n['_a']<hours[-1]+H and n['_b']>hours[0]:
                p['notices'].append(n)
    return out
if __name__=='__main__':
    for d in [14,20,24,25,28]:
        a=pd.Timestamp(f'2026-06-{d} 06:00',tz='UTC'); s=national_state(a)
        print(a, {k:v for k,v in s.items() if k!='plants'}, [(p['plant_key'],p['available_mw_now'],p['installed_mw'],p['environmental_constraint']) for p in s['plants']][:8])
