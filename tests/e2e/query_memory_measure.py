"""Measure the installed API in fresh processes; all fixture rows are synthetic."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import pysqlite3
sys.modules['sqlite3']=pysqlite3
sys.path.insert(0,'/opt/frigate')
from playhouse.sqlite_ext import SqliteExtDatabase
from frigate.models import Recordings
import frigate.api.record as api
sys.path.insert(0,str(Path(__file__).parent))
# Contract helper reconstructs the exact original source from hash-pinned metadata.
saved=sys.argv;sys.argv=[sys.argv[0]]
from query_memory_contract import original_function
sys.argv=saved


def memory():
    return int(next(l.split()[1] for l in Path('/proc/self/smaps_rollup').read_text().splitlines() if l.startswith('Pss_Anon:')))*1024


def measure(path,mode,camera,after_time,before_time):
    db=SqliteExtDatabase('file:'+path+'?mode=ro',uri=True,pragmas={'query_only':1,'cache_size':-512000})
    db.bind([Recordings]);db.connect()
    fn=api.recordings if mode=='fixed' else original_function(api,'recordings-query.json','recordings')
    before=memory();started=time.monotonic();response=asyncio.run(fn(camera,after_time,before_time));after=memory()
    result={'mode':mode,'rows':len(json.loads(response.body)),'response_sha256':hashlib.sha256(response.body).hexdigest(),'anon_growth_bytes':after-before,'elapsed_ms':(time.monotonic()-started)*1000}
    db.close();return result


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--mode',choices=['original','fixed']);parser.add_argument('--db');parser.add_argument('--camera',default='A');parser.add_argument('--after',type=float,default=996400);parser.add_argument('--before',type=float,default=1000000);args=parser.parse_args()
    if args.mode:
        print(json.dumps(measure(args.db,args.mode,args.camera,args.after,args.before)));return
    with tempfile.TemporaryDirectory() as directory:
        path=str(Path(directory)/'synthetic.db');db=SqliteExtDatabase(path);db.bind([Recordings]);db.create_tables([Recordings])
        db.execute_sql('CREATE INDEX recordings_camera_start_time_end_time ON recordings(camera,start_time,end_time)')
        db.execute_sql('CREATE INDEX recordings_api_recordings_summary ON recordings(camera,start_time,duration,motion,objects)')
        fields=['id','camera','path','start_time','end_time','duration','motion','objects','dBFS','segment_size','regions','motion_heatmap']
        for offset in range(0,100000,500):
            rows=[(str(i),'A' if i%2==0 else 'B','/synthetic/'+str(i)+'.mp4',i*10,i*10+10,10,1,0,0,.1,0,[0]*256) for i in range(offset,offset+500)]
            Recordings.insert_many(rows,fields=fields).execute()
        db.close();results=[]
        for mode in ['original','fixed']:
            results.append(json.loads(subprocess.check_output([sys.executable,__file__,'--mode',mode,'--db',path],text=True,timeout=60)))
        old,new=results;assert old['response_sha256']==new['response_sha256'] and old['rows']>0,results
        assert old['anon_growth_bytes']>32*1024**2,results
        assert new['anon_growth_bytes']<16*1024**2 and new['anon_growth_bytes']<old['anon_growth_bytes']/3,results
        print(json.dumps({'synthetic_rows':100000,'identical_response':True,'results':results}),flush=True)

if __name__=='__main__':main()
