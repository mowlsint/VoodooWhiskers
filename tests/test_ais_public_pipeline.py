"""Reproducible offline producer build; generated products stay in pytest's temp dir."""
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def test_native_sample_to_public_products_and_retention(tmp_path):
    source=Path(__file__).resolve().parents[1]
    root=tmp_path/'VoodooWhiskers'
    for folder in ('scripts','config'):
        shutil.copytree(source/folder,root/folder,ignore=shutil.ignore_patterns('__pycache__'))
    data=root/'data';data.mkdir()
    for filename in ('false_flag_watchlist.csv', 'flag_risk_reference.csv'):
        shutil.copyfile(source/'data'/filename, data/filename)
    now=datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    (data/'watchlist_master.csv').write_text('name,imo,mmsi,track_sanctions,track_shadowfleet\nOFFLINE FIXTURE,9179842,273123456,true,false\n')
    script='''import json,sys
from pathlib import Path
sys.path.insert(0,'scripts')
import fetch_openwaters as ow
now=sys.argv[1]
event={'type':'event','id':'fixture','time':now,'mmsi':273123456,'msg_type':'PositionReport','source':'kystverket','station':'fixture-station','lat':54.5,'lon':12.1,'message':{'Sog':5.1,'Cog':90,'TrueHeading':90,'Valid':True}}
row=ow.normalize_event(event,now)
row.update({'name':'OFFLINE FIXTURE','imo':'9179842','stream_id':'stream_1','positions':[row.copy()]})
assert ow.publish([([row],{'id':'stream_1','ok':True,'no_events':False}),([] ,{'id':'stream_2','ok':True,'no_events':False})])==0
from traffic_context import TrafficContext
context=TrafficContext()
context.add_source('openwaters',[row,{**row,'mmsi':'200000001','imo':''}])
context.publish(monitored=[row])
Path('data/ais_contacts_fintraffic_latest.json').write_text(json.dumps({'generated_at':now,'source':'Fintraffic Digitraffic','contacts':[{**row,'source_provider':'fintraffic','imo':''}]}))
'''
    result=subprocess.run([sys.executable,'-c',script,now],cwd=root,capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    commands=[['merge_ais_contacts.py'],['archive_maritime_snapshots.py'],['build_layers.py'],
              ['test_voi_history_retention.py','--source-only'],['build_public_outputs.py','--include-history'],
              ['analyze_infrastructure_proximity.py'],['build_common_maritime_snapshot.py'],['build_public_manifest.py']]
    for script,*args in commands:
        result=subprocess.run([sys.executable,f'scripts/{script}',*args],cwd=root,capture_output=True,text=True)
        assert result.returncode==0,f'{script}: {result.stderr}'
    manifest=root/'public/downloads/manifest.json'
    pack=json.loads(manifest.read_text())
    assert pack['products']
    for product in pack['products']:
        href=product['href'];target=(manifest.parent/href).resolve()
        assert '://' not in href and not href.startswith('/') and target.parent in {manifest.parent.resolve(), (root/'public/data/vessels').resolve()}
        assert target.exists() and target.stat().st_size==product['size_bytes']>0
        if target.suffix in ('.json','.geojson'):json.loads(target.read_text())
    assert not (root/'public/downloads/ais_contacts_latest.json').exists()
    assert not (root/'public/downloads/ais_contacts_latest.geojson').exists()
    assert any(p['href']=='../data/vessels/ais_contacts_latest.json' for p in pack['products'])
    public=json.loads((root/'public/data/vessels/ais_contacts_latest.json').read_text())
    assert len(public['contacts'])==1
    contact=public['contacts'][0]
    assert contact['position_timestamp_valid'] and contact['observed_at']==now
    assert contact['upstream_source']=='kystverket'

    history=[json.loads(line) for line in (root/'public/data/vessels/voi_history_14d.jsonl').read_text().splitlines() if line.strip()]
    assert {'openwaters','fintraffic'}<={r.get('source_provider') for r in history}
    assert all(r.get('position_timestamp_valid') is True for r in history)
    assert all(r.get('mmsi')!='200000001' for r in history)
    data_manifest=json.loads((root/'public/data/manifest.json').read_text())
    assert data_manifest['traffic_context']=='./data/vessels/traffic_context_latest.json'
    context_path=root/'public/data/vessels/traffic_context_latest.json'
    assert context_path.stat().st_size<=1024*1024
    assert json.loads(context_path.read_text())['count']==1
