from pathlib import Path
import gzip
import json
import time
from urllib.request import urlopen
from xml.etree import ElementTree as ET

BASE = "http://127.0.0.1:8000"
def get(path):
    with urlopen(BASE + path, timeout=5) as response:
        return response.read()

for attempt in range(60):
    try:
        state = json.loads(get("/api/status"))
        if state["last_run"] and not state["running"]:
            break
    except OSError:
        pass
    time.sleep(2)
else:
    raise SystemExit("Container did not finish its demo collection")
assert state["errors"] == 0, state
assert state["version"] == Path("VERSION").read_text().strip()
assert b"Modular EPG" in get("/")
assert b'data-module="__single__"' in get("/")
assert b'id="single-source-list"' in get("/")
assert all(s["id"]!="__single__" and "catalogue_mode" in s for s in json.loads(get("/api/sources")))
# The bundled ready-made collection is indexed lazily, without rewriting it.
with urlopen(BASE+'/api/picon-library?limit=1&status=transparent',timeout=120) as response:
    library=json.load(response)
assert library['summary']['available'] and library['summary']['files_scanned']>0
assert library['summary']['transparent']>0 and library['summary']['duplicate_files']>0
assert 0<library['summary']['stored_bytes']<library['summary']['bytes_scanned']
assert library['summary']['saved_bytes']>0
assert len(library['items'])==1
assert get('/api/picon-library/images/'+library['items'][0]['sha256']+'.png').startswith(b'\x89PNG\r\n\x1a\n')
import struct
digest=library['items'][0]['sha256']
resized=get('/api/picon-library/images/'+digest+'.png?width=400&height=240')
assert resized.startswith(b'\x89PNG\r\n\x1a\n')
assert struct.unpack('>II',resized[16:24])==(400,240)
with urlopen(BASE+'/api/picon-library/matches',timeout=120) as response:
    picon_matches=json.load(response)
assert sum(picon_matches['counts'].values())==2
assert all('provider_picons' in row for row in picon_matches['items'])
from urllib.error import HTTPError
try:
    get('/api/picon-library/provider/demo.1.png')
except HTTPError as exc:
    assert exc.code==404
else:
    raise AssertionError('Provider endpoint must not invent a missing file')
root = ET.fromstring(get("/epg.xml"))
assert len(root.findall("channel")) == 2
assert root.findall("programme")
assert root.find("programme/sub-title") is not None
assert root.find("programme/desc") is not None
assert root.find("programme/episode-num") is not None
assert root.find("programme/rating/value") is not None
programmes=json.loads(get("/api/programmes?channel=demo.1"))
assert programmes and programmes[0]["subtitle"] and programmes[0]["category"] and programmes[0]["rating"]
assert "image" in programmes[0]
channels=json.loads(get("/api/channels"))
assert channels and "logo" in channels[0]
from urllib.request import Request
home=get("/")
assert b'data-page="iptv"' not in home
assert b'id="epg-create-mode"' in home and b'id="iptv-file"' in home and b'id="standalone-list"' in home
assert json.loads(get('/api/iptv/playlists'))=={'playlists':[]}
m3u=b'#EXTM3U\n#EXTINF:-1 tvg-id="demo.1" group-title="Test",Demo\nhttps://example.invalid/private-token\n'
def playlist_post(path):
    with urlopen(Request(BASE+path,data=m3u,method='POST'),timeout=5) as response:
        assert response.headers.get('Cache-Control')=='no-store'
        return json.load(response)
preview=playlist_post('/api/iptv/import-preview')
assert preview['count']==1 and preview['entries'][0]['tvg_id']=='demo.1'
assert 'private-token' not in json.dumps(preview)
saved=playlist_post('/api/iptv/import?name=Smoke&token='+preview['token'])
path='/api/iptv/playlists/'+saved['id']
assert json.loads(get(path))['count']==1
matches=json.loads(get(path+'/matches'))
assert matches['total']==1 and len(matches['rows'])==1
with urlopen(Request(BASE+path+'/matches/automatic',method='POST'),timeout=5) as response:
    assert 'added' in json.load(response)
assert get(path+'/original')==m3u
with urlopen(Request(BASE+path+'/matches',data=json.dumps({'index':1,'action':'bind','group_id':'demo.1','revision':0,'expected':None}).encode(),method='PUT',headers={'Content-Type':'application/json'}),timeout=5) as response:
    assert json.load(response)['action']=='bind'
profile=json.loads(get(path+'/epg'))
assert profile['channels']==1
assert profile['quality']['checked_ids']==1
assert profile['rows'][0]['quality']['programme_count']>0
profile_path='/epg/iptv/'+saved['id']+'.xml'
personal=ET.fromstring(get(profile_path))
assert {n.get('id') for n in personal.findall('channel')}=={'demo.1'}
assert personal.findall('programme')
assert ET.tostring(personal)==ET.tostring(ET.fromstring(gzip.decompress(get(profile_path+'.gz'))))
assert saved['slug']==profile['slug']=='smoke'
assert profile['xml_url'].endswith('/epg/profiles/smoke.xml')
assert get('/epg/profiles/smoke.xml')==get(profile_path)
assert gzip.decompress(get('/epg/profiles/smoke.xml.gz'))==get(profile_path)
# Manual profiles use the same URL scheme without needing an uploaded M3U.
with urlopen(Request(BASE+'/api/epg/profiles',data=b'{"name":"Manual Smoke"}',
                     headers={'Content-Type':'application/json'},method='POST'),timeout=5) as response:
    manual=json.load(response)
assert manual['slug']=='manual-smoke'
manual_path='/api/epg/profiles/'+manual['id']
preview_m3u=b'#EXTM3U\n#EXTINF:-1 tvg-id="demo.1",\nhttps://example.invalid/private-token\n'
with urlopen(Request(BASE+manual_path+'/import-preview?revision='+str(manual['revision']),
                     data=preview_m3u,method='POST'),timeout=5) as response:
    suggestion=json.load(response)
    assert response.headers.get('Cache-Control')=='no-store'
assert suggestion['total']==1 and suggestion['rows'][0]['preselected']
assert 'private-token' not in json.dumps(suggestion)
assert json.loads(get(manual_path))['channels']==0
row=suggestion['rows'][0]
payload={'name':'Manual Smoke','archive_days':3,'forward_days':7,'revision':manual['revision'],
         'entries':[{'group_id':row['group_id'],'output_id':row['output_id'],'revision':row['revision']},
                    {'group_id':row['group_id'],'output_id':'demo-alias','revision':row['revision']}]}
with urlopen(Request(BASE+manual_path,data=json.dumps(payload).encode(),
                     headers={'Content-Type':'application/json'},method='PUT'),timeout=5) as response:
    manual=json.load(response)
assert json.loads(get(manual_path))['xml_url'].endswith('/epg/profiles/manual-smoke.xml')
assert get('/epg/profiles/manual-smoke.xml')==get('/epg/profiles/'+manual['id']+'.xml')
manual_xml=ET.fromstring(get('/epg/profiles/manual-smoke.xml'))
assert {n.get('id') for n in manual_xml.findall('channel')}=={'demo.1','demo-alias'}
assert {n.get('channel') for n in manual_xml.findall('programme')}=={'demo.1','demo-alias'}
assert [(n.get('start'),n.findtext('title')) for n in manual_xml.findall('programme') if n.get('channel')=='demo.1']==[(n.get('start'),n.findtext('title')) for n in manual_xml.findall('programme') if n.get('channel')=='demo-alias']
report=json.loads(get(manual_path))
assert report['channels']==2 and report['logical_channels']==1
with urlopen(Request(BASE+manual_path+'?revision='+str(manual['revision']),method='DELETE'),timeout=5) as response:
    assert json.load(response)['deleted'] is True
with urlopen(Request(BASE+path,method='DELETE'),timeout=5) as response:
    assert json.load(response)=={'deleted':saved['id']}
assert json.loads(get('/api/iptv/playlists'))=={'playlists':[]}
assert ET.tostring(ET.fromstring(get('/epg.xml')))==ET.tostring(root)
groups=json.loads(get('/api/channel-groups'))['channels']
assert len(groups)==len(channels) and all(g['revision']==0 for g in groups),groups
group=next(g for g in groups if g['id']=='demo.1')
original_name=group['name']
payload={'name':'Custom demo','aliases':['Demo alias'],'tvg_ids':['demo-playlist-id'],'revision':0}
with urlopen(Request(BASE+'/api/channel-groups/demo.1',data=json.dumps(payload).encode(),
                     method='PUT',headers={'Content-Type':'application/json'}),timeout=5) as response:
    saved=json.load(response)
assert saved['name']=='Custom demo' and saved['revision']==1
assert saved['members'][0]['name']==original_name
assert next(c for c in json.loads(get('/api/channels')) if c['id']=='demo.1')['name']==original_name
assert ET.fromstring(get('/epg.xml')).find("channel[@id='demo.1']/display-name").text==original_name
assert b'id="channel-editor"' in get("/")
assert b'id="channel-merge-dialog"' in get("/")
assert b'id="channel-duplicates-dialog"' in get("/")
assert b'name="group_collection"' in get("/")
assert b'name="group_collection" checked' not in get("/")
assert b'name="auto_channel_merge"' in get("/")
assert b'name="auto_channel_merge" checked' not in get("/")
duplicate_result=json.loads(get('/api/channel-groups/duplicates'))
assert isinstance(duplicate_result['items'],list) and duplicate_result['tolerance_minutes']==5
assert len(json.loads(get('/api/channel-groups'))['channels'])==2
assert b'id="fold-channels"' not in get("/")
def group_post(path,payload):
    with urlopen(Request(BASE+path,data=json.dumps(payload).encode(),
                         method='POST',headers={'Content-Type':'application/json'}),timeout=5) as response:
        return json.load(response)
merged=group_post('/api/channel-groups/merge',{'groups':[{'id':'demo.1','revision':1},{'id':'demo.2','revision':0}],
                  'keep':'demo.1','priority':['demo.2','demo.1']})
assert merged['id']=='demo.1' and merged['primary']=='demo.2' and len(merged['members'])==2
assert len(json.loads(get('/api/channel-groups'))['channels'])==1
assert b'id="channel-audit-dialog"' in get("/")
assert b'id="channel-alias-dialog"' in get("/")
alias_library=json.loads(get('/api/channel-groups/aliases'))
assert alias_library['counts']['channels']==1
assert alias_library['channels'][0]['id']=='demo.1'
audit=json.loads(get('/api/channel-groups/audit'))
assert len(audit['groups'])==1
audit=group_post('/api/channel-groups/audit',{})
assert audit['checked_at'] and len(audit['groups'])==1
assert audit['groups'][0]['id']=='demo.1'
assert len(json.loads(get('/api/channel-groups'))['channels'])==1
alias_xml=ET.fromstring(get('/epg.xml'))
assert {n.get('id') for n in alias_xml.findall('channel')}=={'demo.1','demo.2','demo-playlist-id'}
assert alias_xml.find("channel[@id='demo-playlist-id']/display-name").text=='Custom demo'
def exported_events(root,cid):
    return [(p.get('start'),p.get('stop'),p.findtext('title')) for p in root.findall('programme') if p.get('channel')==cid]
assert exported_events(alias_xml,'demo-playlist-id')==exported_events(alias_xml,'demo.2')
assert exported_events(alias_xml,'demo-playlist-id')
assert ET.tostring(alias_xml)==ET.tostring(ET.fromstring(gzip.decompress(get('/epg.xml.gz'))))
restored=group_post('/api/channel-groups/demo.1/split',{'revision':merged['revision']})
assert len(restored['channels'])==2
assert next(g for g in restored['channels'] if g['id']=='demo.1')['tvg_ids']==['demo-playlist-id']
assert len(json.loads(get('/api/channels')))==2
assert b'name="images"' in get("/")
assert ET.fromstring(gzip.decompress(get("/epg.xml.gz"))).tag == "tv"
sources=json.loads(get("/api/sources"))
demo=next(s for s in sources if s["id"]=="demo")
assert demo["status"]["success"] > 0
assert demo["config"]["interval_hours"] == 48
assert demo["config"]["inherit_interval"] is True
assert demo["config"]["inherit_days_forward"] is True
assert b'action="/settings-common"' in get("/")
assert b'id="source-module-list"' in get("/")
assert {'yandex','tricolor','demo','ostwest'} <= {s['id'] for s in sources}
ostwest=next(s for s in sources if s['id']=='ostwest')
assert ostwest['catalogue_mode']=='single' and ostwest['channel_id']=='1'
assert not ostwest['config']['enabled']
assert ostwest['config']['interval_hours']==24 and not ostwest['config']['inherit_interval']
for name,mode in [('yandex','independent'),('tricolor','grouped')]:
    catalogue=json.loads(get('/api/catalogues/'+name))
    assert catalogue['mode']==mode and catalogue['source']==name and isinstance(catalogue['channels'],list),catalogue
home=get("/")
assert b'data-module="yandex" aria-pressed="true"' in home
assert b'data-module="tricolor"' in home
assert b'data-module="ostwest"' in home and b'data-source="ostwest"' in home
assert b'data-catalogue="ostwest"' not in home
assert b'<option value="yandex" selected>' in home
assert b'<option value="tricolor">' in home
assert b'id="source-picker">' in home
assert ('/static/app.js?v='+state['version']).encode() in home
assert ('/static/app.css?v='+state['version']).encode() in home
assert b'/settings/demo' in get("/") and b'/update/demo' in get("/")
quality=json.loads(get("/api/quality"))["demo"]
assert quality["catalogue_known"] and quality["coverage_percent"] == 100
assert quality["last_success"]
history=json.loads(get("/api/history/demo"))
assert history and history[0]["success"] == history[0]["expected"]
assert b'class="source-module-form"' in home
assert b'class="source-workspace"' in home
assert b'<dialog class="catalogue-editor"' in home
assert b'fold-source-config-' not in home and b'fold-source-stats-' not in home
assert b'<label hidden>\xd0\x98\xd1\x81\xd1\x82\xd0\xbe\xd1\x87\xd0\xbd\xd0\xb8\xd0\xba <select id="source-picker">' in home
assert b'data-source-queue="yandex"' in home and b'data-source-log="tricolor"' in home
assert b'name="test_channel_limit"' in home and b'name="all_channels"' in home
for page in ('overview','sources','channels','picons','guide','queue','logs','export','settings','system'):
    assert ('id="'+page+'"').encode() in get("/")
assert b"timeline" in get("/static/app.css")
assert b"/api/dashboard" in get("/static/app.js")
dashboard=json.loads(get("/api/dashboard"))
assert dashboard["channels"]==2 and dashboard["programmes"]>0
assert dashboard["system"]["disk_total"]>0
assert dashboard["channels_with_schedule"]==2
assert 0<dashboard["described"]<=dashboard["programmes"]
assert dashboard["archive_days"]==7
assert dashboard["system"]["uptime_seconds"]>=0
assert dashboard["export"]["gzip_url"]==BASE+"/epg.xml.gz"
assert dashboard["export"]["last_generation"]["gzip_bytes"]>0
assert dashboard["export"]["cache_state"]=="ready"
assert {s["id"] for s in dashboard["sources"]}=={"demo","yandex","tricolor","ostwest","tv_mail_ru"}
assert next(s for s in dashboard["sources"] if s["id"]=="ostwest")["catalogue_channels"]==1
assert "экспериментальный модуль".encode() not in home
for id in ("total-desc","archive-limit","overview-connection","overview-cache-state","overview-events"):
    assert ('id="'+id+'"').encode() in home
assert json.loads(get("/api/system"))["min_free_mb"]==500
from datetime import datetime
day=programmes[0]["start"][:10]
guide=json.loads(get("/api/guide?day="+day+"&ids=demo.1"))
assert guide and all(p["channel"]=="demo.1" for p in guide)
from urllib.request import Request
from urllib.error import HTTPError
import base64
# Tiny valid PNG fixture from stdlib (no host Pillow dependency).
import struct,zlib
def chunk(kind,data):
    return struct.pack('!I',len(data))+kind+data+struct.pack('!I',zlib.crc32(kind+data)&0xffffffff)
png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',1,1,8,6,0,0,0))+chunk(b'IDAT',zlib.compress(b'\x00\xff\x00\x00\xff'))+chunk(b'IEND',b'')
with urlopen(Request(BASE+'/api/picons/demo.1',data=png,method='PUT',headers={'X-EPG-Upload':'1','Content-Type':'image/png'}),timeout=5) as r:
    assert json.load(r)['picon']=='/picons/demo.1.png'
assert get('/picons/demo.1.png').startswith(b'\x89PNG')
# A ready-made, partially transparent PNG, without Pillow on the runner.
import hashlib
ready=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',2,1,8,6,0,0,0))+chunk(b'IDAT',zlib.compress(b'\x00\xff\x00\x00\xff\x00\x00\x00\x00'))+chunk(b'IEND',b'')
ready_digest=hashlib.sha256(ready).hexdigest()
request=Request(BASE+'/api/picon-library/import?filename=SmokeImport.png',data=ready,method='POST',headers={'Content-Type':'application/octet-stream','X-EPG-Upload':'1'})
with urlopen(request,timeout=120) as r:
    assert json.load(r)['imported']==1
assert get('/api/picon-library/images/'+ready_digest+'.png')==ready
assert json.loads(get('/api/picon-library?q=SmokeImport'))['items'][0]['sha256']==ready_digest
with urlopen(request,timeout=120) as r:
    assert json.load(r)['skipped']==1
with urlopen(Request(BASE+'/api/picon-library/optimize',data=b'',method='POST',headers={'X-EPG-Upload':'1'}),timeout=120) as r:
    optimized=json.load(r)
    assert optimized['imports']['errors']==0 and optimized['assignments']['errors']==0
assert get('/api/picon-library/images/'+ready_digest+'.png')==ready
assert json.loads(get('/api/picon-output'))=={'width':256,'height':256}
assert struct.unpack('!2I',get('/picons/demo.1.png')[16:24])==(256,256)
assert json.loads(get('/api/picon-profile'))['width']==400
original_before=get('/api/picons/demo.1/original')
icon_before=ET.fromstring(get('/epg.xml')).find("channel[@id='demo.1']/icon").get('src')
with urlopen(Request(BASE+'/api/picon-output',data=b'{"width":96,"height":96}',headers={'Content-Type':'application/json'},method='PUT'),timeout=5) as r:
    assert json.load(r)=={'width':96,'height':96}
assert struct.unpack('!2I',get('/picons/demo.1.png')[16:24])==(96,96)
assert get('/api/picons/demo.1/original')==original_before
icon_after=ET.fromstring(get('/epg.xml')).find("channel[@id='demo.1']/icon").get('src')
assert icon_after!=icon_before and icon_after.endswith('-96x96')
assert get(icon_after[len(BASE):])==get('/picons/demo.1.png')
assert struct.unpack('!2I',get('/api/picon-library/images/'+digest+'.png?width=96&height=96')[16:24])==(96,96)
assert get('/api/picons/demo.1/original').startswith(b'\x89PNG')
with urlopen(Request(BASE+'/api/picons/demo.1/preview',data=b'{"width":100,"height":60}',headers={'Content-Type':'application/json'},method='POST'),timeout=5) as r:
    assert struct.unpack('!2I',r.read()[16:24])==(100,60)
with urlopen(Request(BASE+'/api/picon-profile',data=b'{"width":100,"height":60}',headers={'Content-Type':'application/json'},method='PUT'),timeout=5) as r:
    assert json.load(r)['width']==100
with urlopen(Request(BASE+'/api/picons/process',data=b'{"mode":"selected","ids":["demo.1"]}',headers={'Content-Type':'application/json'},method='POST'),timeout=5) as r:
    assert json.load(r)['selected']==1
for _ in range(50):
    if not json.loads(get('/api/picons'))['job']['running']: break
    time.sleep(.2)
else: raise AssertionError('Local processing did not finish')
assert struct.unpack('!2I',get('/picons/demo.1.png')[16:24])==(96,96)
assert json.loads(get('/api/picons'))['local']==1
before=get('/picons/demo.1.png')
with urlopen(Request(BASE+'/api/picon-background',data=b'{"style":{"preset":"graphite","radius":16}}',headers={'Content-Type':'application/json'},method='PUT'),timeout=5) as r:
    assert json.load(r)['preset']=='graphite'
with urlopen(Request(BASE+'/api/picons/process',data=b'{"mode":"background_selected","ids":["demo.1"]}',headers={'Content-Type':'application/json'},method='POST'),timeout=5) as r:
    assert json.load(r)['selected']==1
for _ in range(50):
    if not json.loads(get('/api/picons'))['job']['running']: break
    time.sleep(.2)
else: raise AssertionError('Background processing did not finish')
assert get('/picons/demo.1.png')!=before
assert struct.unpack('!2I',get('/picons/demo.1.png')[16:24])==(96,96)
icon=ET.fromstring(get('/epg.xml')).find("channel[@id='demo.1']/icon").get('src')
assert icon.startswith(BASE+'/picons/demo.1.png?v=')
assert ET.fromstring(gzip.decompress(get('/epg.xml.gz'))).find("channel[@id='demo.1']/icon").get('src')==icon
assert get(icon[len(BASE):])==get('/picons/demo.1.png')
assert json.loads(get('/api/export'))['local_icons']==1
with urlopen(Request(BASE+'/api/export',data=b'{"base_url":"https://epg.example.test/base"}',headers={'Content-Type':'application/json'},method='PUT'),timeout=5) as r:
    assert json.load(r)['xml_url']=='https://epg.example.test/base/epg.xml'
assert ET.fromstring(get('/epg.xml')).find("channel[@id='demo.1']/icon").get('src').startswith('https://epg.example.test/base/picons/demo.1.png?v=')
with urlopen(Request(BASE+'/api/export',data=b'{"base_url":""}',headers={'Content-Type':'application/json'},method='PUT'),timeout=5) as r:
    assert json.load(r)['xml_url']==BASE+'/epg.xml'
with urlopen(Request(BASE+'/api/picons/demo.1',method='DELETE',headers={'X-EPG-Upload':'1'}),timeout=5) as r:
    assert json.load(r)['removed']
assert json.loads(get('/api/picons'))['local']==0
# Explicit approval of a bundled image uses the existing public channel URL.
with urlopen(BASE+'/api/picon-library/matches',timeout=120) as response:
    assignment_rows=json.load(response)['items']
row=next(r for r in assignment_rows if r['id']=='demo.1')
payload={'digest':digest,'revision':row['revision'],'expected':row['expected']}
with urlopen(Request(BASE+'/api/picon-library/assignments/demo.1',data=json.dumps(payload).encode(),method='PUT',headers={'Content-Type':'application/json'}),timeout=10) as r:
    assert json.load(r)['members']==1
assert struct.unpack('!2I',get('/picons/demo.1.png')[16:24])==(96,96)
assert get('/picons/demo.1.png')==get('/api/picon-library/images/'+digest+'.png?width=96&height=96')
assert next(c for c in json.loads(get('/api/picons'))['channels'] if c['id']=='demo.1')['kind']=='library'
channel=next(c for c in json.loads(get('/api/channels')) if c['id']=='demo.1')
assert channel['logo']==channel['picon']=='/picons/demo.1.png'
assert channel['picon_kind']=='library' and channel['remote_logo']==''
with urlopen(BASE+'/api/picon-library/health',timeout=120) as r:
    health=json.load(r)
assert health['total']==2 and health['channels']['library']==1
assert health['channels']['broken']==0 and health['groups']['complete']==1
assert json.loads(get('/api/picons'))['coverage']['assigned']==1
with urlopen(Request(BASE+'/api/picon-library/restore-assigned',data=b'',method='POST',headers={'X-EPG-Upload':'1'}),timeout=120) as r:
    assert json.load(r)['restored']==0
assert channel['picon_revision']==digest+'-96x96'
group_member=next(m for g in json.loads(get('/api/channel-groups'))['channels'] for m in g['members'] if m['id']=='demo.1')
assert group_member['picon']==channel['picon'] and group_member['picon_revision']==channel['picon_revision']
assert group_member['logo']==channel['logo'] and group_member['remote_logo']==''
selection_member=next(c for c in json.loads(get('/api/export/selection'))['channels'] if c['id']=='demo.1')
assert selection_member['picon_revision']==channel['picon_revision']
try:
    get('/api/picon-library/provider/demo.1.png')
except HTTPError as exc:
    assert exc.code==404
else:
    raise AssertionError('Provider preview must not fall back to library PNG')
assert ET.fromstring(get('/epg.xml')).find("channel[@id='demo.1']/icon").get('src').endswith(digest+'-96x96')
payload.update(digest=None,expected={'demo.1':digest})
with urlopen(Request(BASE+'/api/picon-library/assignments/demo.1',data=json.dumps(payload).encode(),method='PUT',headers={'Content-Type':'application/json'}),timeout=10) as r:
    assert json.load(r)['digest'] is None
assert json.loads(get('/api/picons'))['local']==0
print("Docker smoke test passed")

assert b'id="picon-authorized"' not in get('/')
assert b'name="picons_authorized"' not in get('/')
assert b'name="authorized"' not in get('/')
assert json.loads(get('/api/picons'))['download_ready'] is False

assert b'id="diagnostic-output"' in get('/')
assert b'id="queue-tabs" role="tablist"' in get('/')
assert b'id="queue-tab-yandex" role="tab" aria-selected="true"' in get('/')
assert b'id="queue-tab-tricolor" role="tab" aria-selected="false"' in get('/')
assert b'id="diagnostic-source"' not in get('/')
assert b'queueSource' in get('/static/app.js')
for fold in ('queue-current','queue-diagnostics','picons','picon-processing','export','guide','logs','settings-common'):
    assert ('id="fold-'+fold+'"').encode() in get('/')
for pager in ('channels-pager','picons-pager','export-pager'):
    assert ('id="'+pager+'"').encode() in get('/')
assert b'function pageWindow' in get('/static/app.js')
assert b'.queue-table' in get('/static/app.css')
assert len(json.loads(get('/api/channel-diagnostics/demo'))['channels'])==2
