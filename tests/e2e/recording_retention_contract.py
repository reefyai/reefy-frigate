"""Exercise installed recording code and reproduce both pinned pre-fix retainers."""
import ast
import asyncio
from collections import defaultdict
import datetime as dt
import gc
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import tracemalloc
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, '/opt/frigate')
import frigate.record.maintainer as m
from frigate.config import RetainModeEnum


def original(name):
    source=Path(m.__file__).read_text()
    for meta_name in ('recording-success-cache','recording-metadata-retention'):
        meta=json.loads(Path('/opt/reefy-frigate/patches/'+meta_name+'.json').read_text())
        assert hashlib.sha256(source.encode()).hexdigest()==meta['after_sha256']
        for r in reversed(meta['replacements']):
            assert source.count(r['after'])==1
            source=source.replace(r['after'],r['before'])
        assert hashlib.sha256(source.encode()).hexdigest()==meta['before_sha256']
    cls=next(n for n in ast.parse(source).body if isinstance(n,ast.ClassDef) and n.name=='RecordingMaintainer')
    node=next(n for n in cls.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name==name)
    ns=dict(m.__dict__)
    exec(compile(ast.Module(body=[node],type_ignores=[]),'<pinned-before>','exec'),ns)
    return ns[name]


def worker():
    w=m.RecordingMaintainer.__new__(m.RecordingMaintainer)
    w.stop_event=threading.Event()
    w.config=NS(cameras={k:NS(record=NS(enabled=k!='disabled'),detect=NS(width=640,height=360)) for k in ('cam','disabled')},ffmpeg=NS(ffmpeg_path=ffmpeg()))
    w.object_recordings_info=defaultdict(list)
    w.audio_recordings_info=defaultdict(list)
    w.end_time_cache={}
    for name in ('requestor','config_subscriber','recordings_publisher'):setattr(w,name,Mock())
    async def finish():w.stop_event.set()
    w.move_files=finish
    return w


def ffmpeg():
    return shutil.which('ffmpeg') or next(str(p) for p in Path('/usr/lib/ffmpeg').glob('*/bin/ffmpeg'))


def run_messages(w,messages,run=None):
    w.detection_subscriber=Mock()
    iterator=iter(messages)
    w.detection_subscriber.check_for_update.side_effect=lambda **kw:next(iterator,None)
    with patch.object(m.time,'sleep'):
        (run or m.RecordingMaintainer.run)(w)


def video(camera,t,objects,boxes=None,regions=None):
    return (m.DetectionTypeEnum.video.value,(camera,'frame',t,objects,boxes or [],regions or []))


class RecordingRetention(unittest.TestCase):
    def test_statistics_retention_heatmap_audio_and_time_boundaries_match(self):
        stamp=dt.datetime(2026,1,1,tzinfo=dt.UTC).timestamp()
        msgs=[]
        objects=[{'false_positive':False,'motionless_count':0,'path_data':[[1,2]]*50,'snapshot':{'path_data':[[2,3]]*100}}, {'false_positive':True,'motionless_count':0}, {'false_positive':False,'motionless_count':2}]
        for t in (stamp-1,stamp,stamp+2,stamp+10,stamp+11):
            msgs.append(video('cam',t,objects,[[1,2,30,40],[100,100,200,200]],[[0,0,640,360]]))
        msgs += [(m.DetectionTypeEnum.audio.value,('cam',stamp+2,-20,['bark'])) ,video('disabled',stamp,objects)]
        old,new=worker(),worker()
        run_messages(old,msgs,original('run'));run_messages(new,msgs)
        start,end=dt.datetime.fromtimestamp(stamp,dt.UTC),dt.datetime.fromtimestamp(stamp+10,dt.UTC)
        a,b=old.segment_stats('cam',start,end),new.segment_stats('cam',start,end)
        self.assertEqual(vars(a),vars(b));self.assertEqual(a.active_object_count,4)
        self.assertEqual(a.motion_count,6);self.assertEqual(a.region_count,3)
        self.assertEqual(a.average_dBFS,-20);self.assertTrue(a.motion_heatmap)
        for mode in RetainModeEnum:self.assertEqual(a.should_discard_segment(mode),b.should_discard_segment(mode))
        self.assertNotIn('disabled',new.object_recordings_info)
        self.assertIs(new.object_recordings_info['cam'][0][2],msgs[0][1][4])
        self.assertEqual(len(objects[0]['path_data']),50)
        self.assertIn('snapshot',objects[0]) # Other consumers keep original payloads.
        self.assertEqual(set(new.object_recordings_info['cam'][0][1][0]),{'false_positive','motionless_count'})

    def test_json_history_copies_are_retained_on_baseline_only(self):
        # Each message owns independent decoded trajectory and snapshot lists,
        # as in the live ZMQ JSON channel; fixture keeps no decoded references.
        def measure(run):
            w=worker();payload=json.dumps(video('cam',1,[{'false_positive':False,'motionless_count':0,'path_data':[[[.1,.2],float(i)] for i in range(2000)],'snapshot':{'path_data':[[[.2,.3],float(i)] for i in range(2000)]}}]))
            def messages():
                for _ in range(60):yield json.loads(payload)
            gc.collect();tracemalloc.start()
            run_messages(w,messages(),run)
            gc.collect();retained=tracemalloc.get_traced_memory()[0];tracemalloc.stop()
            self.assertEqual(len(w.object_recordings_info['cam']),60)
            return retained
        before=measure(original('run'));after=measure(m.RecordingMaintainer.run)
        print(json.dumps({'baseline_retained_bytes':before,'fixed_retained_bytes':after}),flush=True)
        self.assertGreater(before,32*1024**2);self.assertLess(after,1024**2);self.assertLess(after,before/20)

    def test_success_cache_bounded_over_repeated_segments(self):
        async def perform(method):
            w=worker();proc=NS(returncode=0,wait=AsyncMock(),stderr=None)
            start=dt.datetime(2026,1,1,tzinfo=dt.UTC);end=start+dt.timedelta(seconds=10)
            with patch.object(m.os,'makedirs'),patch.object(m.os.path,'exists',return_value=False),patch.object(m.os.path,'getsize',return_value=1024),patch.object(m.os,'remove'),patch.object(m.asyncio,'create_subprocess_exec',AsyncMock(return_value=proc)):
                for i in range(1000):
                    path='/cache/synthetic-'+str(i)+'.mp4';w.end_time_cache[path]=(end,10)
                    row=await method(w,'cam',start,end,10,path,m.SegmentInfo(1,2,3,-20,{'1':2}))
                    self.assertEqual(row['objects'],2);self.assertEqual(row['motion_heatmap'],{'1':2})
            return len(w.end_time_cache)
        self.assertEqual(asyncio.run(perform(original('move_segment'))),1000)
        self.assertEqual(asyncio.run(perform(m.RecordingMaintainer.move_segment)),0)

    def test_real_remux_metadata_duplicate_and_failure_paths(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(m,'RECORD_DIR',folder+'/recordings'):
            start=dt.datetime(2026,1,1,tzinfo=dt.UTC);end=start+dt.timedelta(seconds=2)
            fixture=folder+'/fixture.mp4'
            subprocess.run([ffmpeg(),'-hide_banner','-loglevel','error','-f','lavfi','-i','testsrc2=size=320x180:rate=5','-t','2','-c:v','libx264','-threads','1',fixture],check=True)
            async def move(method,label):
                w=worker();src=folder+'/'+label+'.mp4';shutil.copyfile(fixture,src);w.end_time_cache[src]=(end,2)
                row=await method(w,label,start,end,2,src,m.SegmentInfo(3,4,5,-20,{'2':7}))
                self.assertFalse(Path(src).exists());self.assertTrue(Path(row['path']).is_file())
                subprocess.run([ffmpeg(),'-v','error','-i',row['path'],'-f','null','-'],check=True)
                return w,row
            old,a=asyncio.run(move(original('move_segment'),'old'));new,b=asyncio.run(move(m.RecordingMaintainer.move_segment,'new'))
            self.assertEqual(len(old.end_time_cache),1);self.assertFalse(new.end_time_cache)
            for key in set(a)-{'id','camera','path'}:self.assertEqual(a[key],b[key])
            # Existing-destination behavior is preserved: no new row, evict cache.
            src=folder+'/duplicate.mp4';shutil.copyfile(fixture,src);new.end_time_cache[src]=(end,2)
            self.assertIsNone(asyncio.run(new.move_segment('new',start,end,2,src,m.SegmentInfo(0,0,0,0))))
            self.assertNotIn(src,new.end_time_cache)
            # Failed FFmpeg conversion retains the source/cache for its retry.
            bad=folder+'/corrupt.mp4';Path(bad).write_bytes(b'not video');new.end_time_cache[bad]=(end,2)
            self.assertIsNone(asyncio.run(new.move_segment('bad',start,end,2,bad,m.SegmentInfo(0,0,0,0))))
            self.assertIn(bad,new.end_time_cache);self.assertTrue(Path(bad).exists())
            # Exception cleanup still evicts and removes abandoned cache files.
            src=folder+'/exception.mp4';shutil.copyfile(fixture,src);new.end_time_cache[src]=(end,2)
            with patch.object(m.asyncio,'create_subprocess_exec',AsyncMock(side_effect=OSError('fixture failure'))):
                self.assertIsNone(asyncio.run(new.move_segment('exception',start,end,2,src,m.SegmentInfo(0,0,0,0))))
            self.assertNotIn(src,new.end_time_cache);self.assertFalse(Path(src).exists())

if __name__=='__main__':unittest.main(verbosity=2)
