"""Prepare opposite approved jingle per song; publish catalogue before activation."""
import argparse,collections,concurrent.futures,datetime as dt,hashlib,json,math,os,random,re,subprocess,tempfile,unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo
import boto3, imageio_ffmpeg
from prepare_levels import index_mp3
FF=imageio_ffmpeg.get_ffmpeg_exe();BUCKET='vey-house-audio';BASE='https://vey-house-audio.vayhouseradio.workers.dev/'
PROGRAMS=['after','house','morning','sunday','weekend','live']
CLIENT=boto3.client('s3',endpoint_url=os.environ['R2_ENDPOINT'],aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'],aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'],region_name='auto')
START=(dt.date(2026,12,6)-dt.date(1970,1,1)).days

def get(key):return json.loads(CLIENT.get_object(Bucket=BUCKET,Key=key)['Body'].read())
def put(key,value):CLIENT.put_object(Bucket=BUCKET,Key=key,Body=json.dumps(value,separators=(',',':')).encode(),ContentType='application/json',CacheControl='no-cache')
def run(args):
 p=subprocess.run([FF,'-hide_banner','-nostdin',*args],capture_output=True,text=True,timeout=240)
 if p.returncode:raise RuntimeError(p.stderr[-1000:])
 return p.stderr

def measure(path):
 log=run(['-i',str(path),'-af','loudnorm=I=-14:TP=-2:LRA=11:print_format=json','-f','null','-']);return json.loads(re.search(r'\{\s*"input_i".*?\}',log,re.S)[0])

def daily_orders(program,lib,source,catalog,records):
 durations={i:min(seconds,next(r['seconds'] for r in records if r['id']==i)) for i,seconds in source}
 def names(value):return set(re.sub('[^a-z0-9]','',unicodedata.normalize('NFKD',a).encode('ascii','ignore').decode().lower()) for a in re.split(r',| & | feat\.? | featuring | x ',value,flags=re.I) if a.strip())
 artists={i:names(catalog[lib[i][0]]['artist']) for i,d in source};order=[i for i,d in source];n=len(order)
 def valid(a):
  for pos,i in enumerate(a):
   elapsed=0
   for distance in range(1,n):
    previous=a[(pos-distance)%n];elapsed+=durations[previous]
    if distance>=9 and elapsed>=1800:break
    if artists[i]&artists[previous]:return False
  return True
 days=[]
 for day in range(28):
  rng=random.Random(program+':jingle-alternation:'+str(day))
  for attempt in range(5000):
   remaining=order[:];a=[]
   while remaining:
    blocked=set();elapsed=0
    for distance,previous in enumerate(reversed(a),1):
     elapsed+=durations[previous]
     if distance>=9 and elapsed>=1800:break
     blocked|=artists[previous]
    eligible=[i for i in remaining if not artists[i]&blocked]
    if not eligible:break
    freq=collections.Counter(x for i in remaining for x in artists[i]);weights=[1+max((freq[x] for x in artists[i]),default=0)**2 for i in eligible]
    chosen=rng.choices(eligible,weights=weights,k=1)[0];a.append(chosen);remaining.remove(chosen)
   if len(a)==n and valid(a) and a not in days:days.append(a);break
  else:raise RuntimeError('No valid daily order '+program)
 return days

def check_storage():
 used=sum(x['Size'] for p in CLIENT.get_paginator('list_objects_v2').paginate(Bucket=BUCKET) for x in p.get('Contents',[]));required=0
 for program in PROGRAMS:
  lib,rot=get(program+'-index.json')
  try:existing=get('jingle-alternates/'+program+'.json')
  except CLIENT.exceptions.NoSuchKey:existing=None
  if existing and existing.get('source')==rot and existing.get('keys')==[x[0] for x in lib]:continue
  required+=sum(lib[i][2] for i,d in rot)
 assert used+required+20_000_000<9_000_000_000,('Storage limit',used,required)
 print('Storage budget verified:',used,'existing,',required,'reserved bytes',flush=True)

def prepare(program):
 name=program+'-index.json';lib,source=get(name);catalog=get('app-catalog.json');key='jingle-alternates/'+program+'.json'
 try:old=get(key)
 except CLIENT.exceptions.NoSuchKey:old=None
 if old and old.get('profile')=='approved-alternates-v1' and old.get('source')==source and old.get('keys')==[x[0] for x in lib]:
  put('staged-jingle-alternates/'+program+'.json',old);print(program,'already prepared',flush=True);return
 assert len({i for i,d in source})==len(source)
 intros={i:float(catalog[lib[i][0]]['introSeconds']) for i,d in source};lo=min(intros.values());hi=max(intros.values());assert hi-lo>.2
 kind={i:int(abs(intros[i]-hi)<abs(intros[i]-lo)) for i,d in source};templates={v:next(i for i,d in source if kind[i]==v) for v in (0,1)}
 assert all(min(abs(x-lo),abs(x-hi))<.15 for x in intros.values()),'Unknown jingle variants'
 used=sum(x['Size'] for p in CLIENT.get_paginator('list_objects_v2').paginate(Bucket=BUCKET) for x in p.get('Contents',[]))
 # Three concurrent jobs reserve their entire source size below the free quota.
 required=sum(lib[i][2] for i,d in source)
 if used+required>9_000_000_000:raise RuntimeError('Storage safety limit; nothing activated')
 with tempfile.TemporaryDirectory() as td:
  root=Path(td);wavs={};lengths={}
  for v,i in templates.items():
   src=root/('template-'+str(v)+'.mp3');CLIENT.download_file(BUCKET,lib[i][0],str(src));wav=root/('template-'+str(v)+'.wav')
   trim='silenceremove=start_periods=1:start_duration=0.005:start_threshold=-55dB:start_silence=0.005:detection=peak,areverse,silenceremove=start_periods=1:start_duration=0.005:start_threshold=-55dB:start_silence=0.005:detection=peak,areverse'
   run(['-v','error','-y','-i',str(src),'-af',f'atrim=end={intros[i]-.003},asetpts=PTS-STARTPTS,'+trim,'-ar','44100','-ac','2','-c:a','pcm_s24le',str(wav)])
   pcm=subprocess.check_output([FF,'-v','error','-i',str(wav),'-f','s16le','-acodec','pcm_s16le','-']);lengths[v]=len(pcm)/(44100*4);wavs[v]=wav
   stats=measure(wav);assert -15.5<float(stats['input_i'])< -12.5,(program,v,stats)
  def process(item):
   i,seconds=item;src_key=lib[i][0];target_kind=1-kind[i];folder=root/str(i);folder.mkdir();src=folder/'source.mp3';CLIENT.download_file(BUCKET,src_key,str(src));target=folder/'opposite.mp3';gain=0
   for attempt in range(3):
    filt=f'[1:a]atrim=start={intros[i]},asetpts=PTS-STARTPTS[m];[0:a][m]concat=n=2:v=0:a=1,volume={gain}dB[out]'
    run(['-v','error','-y','-i',str(wavs[target_kind]),'-i',str(src),'-filter_complex',filt,'-map','[out]','-map_metadata','-1','-ar','44100','-ac','2','-c:a','libmp3lame','-b:a','192k','-write_xing','0','-id3v2_version','0',str(target)])
    stats=measure(target)
    if float(stats['input_tp'])<=-1:break
    gain+=-1.3-float(stats['input_tp'])
   assert -15.5<=float(stats['input_i'])<=-13 and float(stats['input_tp'])<=-1,(src_key,stats)
   size,points,duration=index_mp3(target);assert abs(duration-seconds-(lengths[target_kind]-intros[i]))<.15
   audio_key='mix/'+hashlib.sha256(target.read_bytes()).hexdigest()[:24]+'.mp3';CLIENT.upload_file(str(target),BUCKET,audio_key,ExtraArgs={'ContentType':'audio/mpeg'})
   assert CLIENT.head_object(Bucket=BUCKET,Key=audio_key)['ContentLength']==size
   metadata=dict(catalog[src_key],introSeconds=round(lengths[target_kind]+1152/44100,6))
   row={'id':i,'original':src_key,'variant':kind[i],'row':[audio_key,44100,size,points],'seconds':duration,'metadata':metadata,'lufs':float(stats['input_i']),'peak':float(stats['input_tp'])}
   for p in folder.iterdir():p.unlink()
   folder.rmdir();print(program,i+1,'/',len(source),'validated',flush=True);return row
  with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:records=list(pool.map(process,source))
 data={'profile':'approved-alternates-v1','startDay':START,'program':name,'keys':[x[0] for x in lib],'source':source,'records':records,'days':daily_orders(program,lib,source,catalog,records)}
 put('staged-jingle-alternates/'+program+'.json',data);print(program,'STAGED',len(records),flush=True)

def publish():
 staged={p:get('staged-jingle-alternates/'+p+'.json') for p in PROGRAMS};catalog=get('app-catalog.json')
 for p,d in staged.items():
  lib,rot=get(p+'-index.json');assert d['source']==rot and d['keys']==[x[0] for x in lib],'Source changed; no activation'
  assert len(d['records'])==len(rot) and d['profile']=='approved-alternates-v1'
  for r in d['records']:catalog[r['row'][0]]=r['metadata']
 put('app-catalog.json',catalog)
 for p,d in staged.items():put('jingle-alternates/'+p+'.json',d)
 print('Published catalogue and all six approved jingle maps.',flush=True)

if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('--program',choices=PROGRAMS);parser.add_argument('--publish',action='store_true');parser.add_argument('--check-storage',action='store_true');args=parser.parse_args()
 if args.check_storage:check_storage()
 elif args.publish:publish()
 elif args.program:prepare(args.program)
 else:parser.error('Select programme or publish')
