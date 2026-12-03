"""Prepare official DJ audio at station level; publish only validated files.
Two rotating slots per show bound storage and retain last week's replay.
No credentials are written to disk or printed.
"""
import argparse, datetime as dt, email.utils, hashlib, json, math, os, re, subprocess, tempfile
from pathlib import Path
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

BASE='https://vey-house-audio.vayhouseradio.workers.dev/'
SHOWS={
 'solardo': (0,'Solardo','https://portal-api.thisisdistorted.com/xml/solardo-presents-the-spot',r'Solardo presents The Spot #\d+',False),
 'mr-belt-wezol': (1,'Mr. Belt & Wezol','https://portal-api.thisisdistorted.com/xml/the-cuckoo-s-nest-radio-mr-belt-and-wezol',r"The Cuckoo['’]s Nest Radio \d+",False),
 'franky-rizardo': (2,'Franky Rizardo','https://portal-api.thisisdistorted.com/xml/franky-rizardo-presents-flow',r'FLOW \d+',False),
 'fedde-le-grand': (3,'Fedde Le Grand','https://feddelegrand.libsyn.com/rss',r'Darklight Sessions \d+',False),
 'defected': (5,'Defected Radio','https://portal-api.thisisdistorted.com/xml/defected-in-the-house',r'Defected Radio Show.*',True),
 'toolroom': (5,'Toolroom','https://portal-api.thisisdistorted.com/xml/toolroom-radio',r'Toolroom Radio EP\d+',True),
 'nora-en-pure': (6,'Nora En Pure','https://portal-api.thisisdistorted.com/xml/nora-en-pure-purified-radio',r'Purified Radio \d+',False),
 'claptone': (6,'Claptone','https://portal-api.thisisdistorted.com/xml/clapcast',r'Clapcast \d+',False),
}

def command(args,timeout=900):
 p=subprocess.run(args,capture_output=True,text=True,timeout=timeout)
 if p.returncode: raise RuntimeError('Command failed: '+p.stderr[-1200:])
 return p.stderr

def measure(path):
 s=command(['ffmpeg','-hide_banner','-nostdin','-i',str(path),'-af','loudnorm=I=-14:TP=-2:LRA=11:print_format=json','-f','null','-'])
 m=re.search(r'\{\s*"input_i".*?\}',s,re.S)
 if not m: raise ValueError('Missing loudness measurement')
 d=json.loads(m[0])
 if not all(math.isfinite(float(d[k])) for k in ('input_i','input_tp','input_lra','input_thresh','target_offset')): raise ValueError('Non-finite measurement')
 return d

def download(url,path,limit):
 command(['curl','-fL','--retry','2','--connect-timeout','20','--max-time','240','--max-filesize',str(limit),url,'-o',str(path)],300)
 if not 0<path.stat().st_size<=limit: raise ValueError('File size outside limit')

def duration(item):
 text=item.findtext('{http://www.itunes.com/dtds/podcast-1.0.dtd}duration') or '0'
 try:
  n=0
  for x in text.strip().split(':'): n=n*60+float(x)
  return n
 except ValueError:return 0

def select_episode(xml,config,now):
 _,artist,_,pattern,two_hours=config; candidates=[]
 for item in ET.fromstring(xml).findall('./channel/item'):
  title=item.findtext('title') or ''; enc=item.find('enclosure')
  if not re.search(pattern,title,re.I) or enc is None:continue
  try: published=int(email.utils.parsedate_to_datetime(item.findtext('pubDate')).timestamp()*1000)
  except (TypeError,ValueError,AttributeError):continue
  if published>now or now-published>21*86400000:continue
  if two_hours and not 7195<=duration(item)<=7205:continue
  url=enc.get('url',''); parsed=urlparse(url)
  allowed=parsed.scheme=='https' and (parsed.hostname=='audio.thisisdistorted.com' or (artist=='Fedde Le Grand' and parsed.hostname=='traffic.libsyn.com' and parsed.path.startswith('/secure/feddelegrand/')))
  if allowed:candidates.append({'title':title,'sourceUrl':url,'publishedAt':published,'artist':artist})
 if not candidates:raise ValueError('No eligible official episode')
 return max(candidates,key=lambda x:x['publishedAt'])

def index_mp3(path):
 data=path.read_bytes();offset=frames=0;points=[]
 while offset+4<=len(data):
  h=int.from_bytes(data[offset:offset+4],'big')
  if h&0xfffe0000!=0xfffa0000:raise ValueError('Invalid MPEG header')
  sr=(h>>10)&3;br=(h>>12)&15
  if sr!=0 or br!=11:raise ValueError('Expected 44.1 kHz 192 kb/s')
  if frames%300==0:points.append(offset)
  offset+=144000*192//44100+((h>>9)&1);frames+=1
 if offset!=len(data) or not frames:raise ValueError('Truncated MPEG audio')
 return len(data),points,frames*1152/44100

def prepare(slug,client,bucket):
 config=SHOWS[slug];now=int(dt.datetime.now(dt.timezone.utc).timestamp()*1000)
 manifest='normalized-djs/'+slug+'.json'
 with tempfile.TemporaryDirectory() as td:
  root=Path(td);download(config[2],root/'feed.xml',5_000_000)
  episode=select_episode((root/'feed.xml').read_bytes(),config,now)
  try: previous=json.loads(client.get_object(Bucket=bucket,Key=manifest)['Body'].read())
  except client.exceptions.NoSuchKey:previous=None
  if previous and previous.get('sourceUrl')==episode['sourceUrl'] and previous.get('profile')=='station-lufs-v1':
   if client.head_object(Bucket=bucket,Key=previous['library'][0][0])['ContentLength']==previous['library'][0][2]:
    print(slug,'already prepared',flush=True);return
  # Alternate by source publication week, retaining the preceding episode.
  slot=(episode['publishedAt']//(7*86400000))%2
  slot_key=lambda n:'mix/'+hashlib.sha256(('station-lufs-v1:'+slug+':'+str(n)).encode()).hexdigest()[:24]+'.mp3'
  try: broadcast=json.loads(client.get_object(Bucket=bucket,Key='broadcast-latest/'+slug+'.json')['Body'].read())
  except client.exceptions.NoSuchKey: broadcast=None
  if broadcast and broadcast.get('endedAt',0)>now and broadcast.get('url') in [BASE+slot_key(0),BASE+slot_key(1)]:
   print(slug,'currently on air; keeping both replay slots intact',flush=True);return
  key=slot_key(slot)
  if broadcast and broadcast.get('url')==BASE+key:key=slot_key(1-slot)
  used=sum(x['Size'] for p in client.get_paginator('list_objects_v2').paginate(Bucket=bucket) for x in p.get('Contents',[]))
  if used+270_000_000>9_000_000_000:raise ValueError('Storage safety limit: keeping original source')
  original=root/'source.mp3';target=root/'normalized.mp3';download(episode['sourceUrl'],original,500_000_000)
  before=measure(original)
  filt='loudnorm=I=-14:TP=-2:LRA=11:measured_I={input_i}:measured_TP={input_tp}:measured_LRA={input_lra}:measured_thresh={input_thresh}:offset={target_offset}:linear=true'.format(**before)
  gain=0
  for attempt in range(3):
   command(['ffmpeg','-v','error','-nostdin','-y','-i',str(original),'-vn','-map_metadata','-1','-af',filt+f',volume={gain}dB','-ar','44100','-ac','2','-c:a','libmp3lame','-b:a','192k','-write_xing','0','-id3v2_version','0',str(target)])
   after=measure(target)
   if float(after['input_tp'])<=-1:break
   gain+=-1.3-float(after['input_tp'])
  if not -15<=float(after['input_i'])<=-13 or float(after['input_tp'])>-1:raise ValueError('Encoded loudness outside tolerance')
  size,points,seconds=index_mp3(target)
  if not 1800<=seconds<=10800:raise ValueError('Unexpected duration')
  if config[4] and not 7190<=seconds<=7210:raise ValueError('Expected two-hour edition')
  record=dict(episode,url=BASE+key,seconds=seconds,library=[[key,44100,size,points]],profile='station-lufs-v1',beforeLUFS=float(before['input_i']),loudnessLUFS=float(after['input_i']),truePeakDBTP=float(after['input_tp']))
  # Audio is atomically replaced in the inactive slot before publishing metadata.
  client.upload_file(str(target),bucket,key,ExtraArgs={'ContentType':'audio/mpeg','CacheControl':'public, max-age=86400'})
  if client.head_object(Bucket=bucket,Key=key)['ContentLength']!=size:raise ValueError('Upload size mismatch')
  client.put_object(Bucket=bucket,Key=manifest,Body=json.dumps(record,separators=(',',':')).encode(),ContentType='application/json',CacheControl='no-cache')
  print(slug,round(float(before['input_i']),2),'->',after['input_i'],'LUFS; peak',after['input_tp'],'dBTP; seconds',round(seconds),flush=True)

if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('--all',action='store_true');parser.add_argument('--show',choices=list(SHOWS));args=parser.parse_args()
 import boto3
 client=boto3.client('s3',endpoint_url=os.environ['R2_ENDPOINT'],aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'],aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'],region_name='auto')
 errors=[];day=dt.datetime.now(dt.timezone.utc).weekday()
 for slug,config in SHOWS.items():
  if args.show and slug!=args.show:continue
  if not args.show and not args.all and config[0]!=day:continue
  try:prepare(slug,client,'vey-house-audio')
  except Exception as e:errors.append(slug);print(slug,'FAILED',str(e),flush=True)
 if errors:raise SystemExit('Not published: '+', '.join(errors))
