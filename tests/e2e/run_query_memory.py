"""Qualify a candidate in disposable capped containers; never touches fleet apps."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

ROOT=Path(__file__).resolve().parents[2]

def docker(*args,timeout=180):
    return subprocess.check_output(['docker',*args],text=True,stderr=subprocess.STDOUT,timeout=timeout).strip()

def main():
    parser=argparse.ArgumentParser();parser.add_argument('variant',choices=['intel','nvidia']);parser.add_argument('--image');parser.add_argument('--baseline-image');parser.add_argument('--output');args=parser.parse_args()
    manifest=json.loads((ROOT/args.variant/'app.json').read_text());lock=json.loads((ROOT/'upstream-lock.json').read_text())[args.variant]
    image=args.image or manifest['image'];baseline=args.baseline_image or lock['image']+'@'+lock['digest']
    output=Path(args.output) if args.output else ROOT/'e2e-artifacts'/('query-memory-'+args.variant);output.mkdir(parents=True,exist_ok=True)
    code=ROOT/'tests/e2e';prefix='frigate-query-qualification-'+uuid.uuid4().hex[:10]
    limits=['--network=none','--cap-drop=ALL','--security-opt','no-new-privileges','--memory=2g','--memory-swap=2g','--cpus=2','--pids-limit=512']
    qualification=['--rm',*limits,'--read-only','--tmpfs','/tmp:rw,noexec,nosuid,size=256m','--tmpfs','/config:rw,noexec,nosuid,size=64m','-e','HF_HOME=/tmp/huggingface','-v',str(code)+':/qualification:ro']
    log=docker('run',*qualification,'--entrypoint','python3',image,'/qualification/query_memory_contract.py',timeout=210)
    (output/'contracts.log').write_text(log)
    measured=docker('run',*qualification,'--entrypoint','python3',image,'/qualification/query_memory_measure.py',timeout=180)
    (output/'memory.log').write_text(measured+'\n')
    memory_result=json.loads(measured.splitlines()[-1])
    (output/'memory.json').write_text(json.dumps(memory_result,indent=2)+'\n')
    stages=[]
    with tempfile.TemporaryDirectory(prefix='frigate-query-qualification-') as directory:
        data=Path(directory)
        for name in ('config','media','models'):(data/name).mkdir()
        config=data/'config/config.yml';config.write_text('''mqtt: {enabled: false}
auth: {enabled: false}
record:
  enabled: true
  continuous: {days: 1}
  motion: {days: 1}
  alerts: {retain: {days: 7}}
  detections: {retain: {days: 7}}
detect: {enabled: false}
detectors:
  cpu: {type: cpu}
cameras:
  synthetic_live:
    enabled: true
    friendly_name: Preserved synthetic camera
    ffmpeg:
      input_args: [-re, -stream_loop, '-1']
      hwaccel_args: []
      inputs:
        - path: /config/synthetic-input.mp4
          roles: [detect, record]
    detect: {width: 320, height: 180, fps: 5}
version: 0.18-0
''')
        generator="import glob,subprocess; f=sorted(glob.glob('/usr/lib/ffmpeg/*/bin/ffmpeg'))[-1]; subprocess.run([f,'-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=5','-t','4','-c:v','libx264','-pix_fmt','yuv420p','-y','/config/synthetic-input.mp4'],check=True)"
        docker('run','--rm',*limits,'-v',str(data/'config')+':/config','--entrypoint','python3',image,'-c',generator)
        old_media=None;config_sha=None
        for index,stage_image in enumerate((baseline,image,baseline)):
            name=prefix+'-'+str(index);started=time.time()
            try:
                docker('run','-d','--name',name,*limits,'--shm-size=256m','--tmpfs','/tmp:rw,nosuid,size=256m','-e','HF_HOME=/tmp/huggingface','-v',str(data/'config')+':/config','-v',str(data/'media')+':/media/frigate','-v',str(data/'models')+':/models',stage_image)
                deadline=time.monotonic()+150
                while True:
                    try:
                        config_json=json.loads(docker('exec',name,'python3','-c',"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:5000/api/config',timeout=3).read().decode())",timeout=8));break
                    except Exception:
                        if time.monotonic()>deadline:raise AssertionError('Fixture API failed to start')
                        time.sleep(2)
                assert config_json['cameras']['synthetic_live']['friendly_name']=='Preserved synthetic camera'
                assert config_json['cameras']['synthetic_live']['record']['alerts']['retain']['days']==7
                if index==0:
                    docker('exec',name,'python3','-c',"import sqlite3; c=sqlite3.connect('/config/frigate.db'); c.execute('CREATE TABLE synthetic_query_marker(value TEXT)'); c.execute(\"INSERT INTO synthetic_query_marker VALUES ('preserved')\"); c.commit()")
                else:
                    docker('exec',name,'python3','-c',"import sqlite3; c=sqlite3.connect('/config/frigate.db'); assert c.execute('SELECT value FROM synthetic_query_marker').fetchone()[0]=='preserved'; assert c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'")
                if index==1:
                    docker('exec',name,'python3','-c',"import sqlite3; c=sqlite3.connect('/config/frigate.db'); assert [r[2] for r in c.execute('PRAGMA index_info(event_cleanup_camera_end_time)')]==['camera','end_time']; assert [r[2] for r in c.execute('PRAGMA index_info(event_cleanup_media_flags)')]==['has_clip','has_snapshot']")
                deadline=time.monotonic()+90;fresh=None
                while time.monotonic()<deadline:
                    code_probe="import sqlite3,json; c=sqlite3.connect('/config/frigate.db'); print(json.dumps(c.execute(\"SELECT path,start_time,end_time FROM recordings WHERE camera='synthetic_live' AND start_time>? AND end_time-start_time>=2 ORDER BY start_time DESC LIMIT 1\",("+repr(started)+",)).fetchone()))"
                    fresh=json.loads(docker('exec',name,'python3','-c',code_probe))
                    if fresh:break
                    time.sleep(2)
                assert fresh,'Fixture did not save a fresh recording'
                file=data/'media'/Path(fresh[0]).relative_to('/media/frigate');assert file.is_file()
                if old_media:assert old_media[0].is_file() and hashlib.sha256(old_media[0].read_bytes()).hexdigest()==old_media[1]
                else:old_media=(file,hashlib.sha256(file.read_bytes()).hexdigest())
                decode="import glob,subprocess,sys; f=sorted(glob.glob('/usr/lib/ffmpeg/*/bin/ffmpeg'))[-1]; subprocess.run([f,'-v','error','-i',sys.argv[1],'-frames:v','2','-f','null','-'],check=True,timeout=20)"
                docker('exec',name,'python3','-c',decode,fresh[0])
                probe_api="import json,urllib.request,time; r=json.load(urllib.request.urlopen('http://127.0.0.1:5000/api/synthetic_live/recordings?after="+str(started-1)+"&before='+str(time.time()),timeout=5)); assert r"
                docker('exec',name,'python3','-c',probe_api)
                current_sha=hashlib.sha256(config.read_bytes()).hexdigest()
                if config_sha:assert current_sha==config_sha,'Fixture config changed'
                else:config_sha=current_sha
                state=json.loads(docker('inspect',name))[0]['State'];assert not state['OOMKilled']
                stages.append({'stage':['baseline','candidate','rollback'][index],'image':stage_image,'fresh_recording_decoded':True,'api_recordings_nonempty':True,'database_and_media_preserved':True,'config_preserved':True})
                (output/'recording-upgrade.json').write_text(json.dumps(stages,indent=2))
            finally:
                try:(output/('stage-'+str(index)+'.log')).write_text(docker('logs','--tail','100',name))
                except Exception:pass
                subprocess.run(['docker','rm','-f',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False)
    print(json.dumps({'variant':args.variant,'contracts':'passed','memory':memory_result,'recording_stages':stages}),flush=True)

if __name__=='__main__':main()
