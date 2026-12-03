"""Read-only antenna checks. Monitor connections never count as listeners."""
import array,datetime as dt,hashlib,json,math,os,shutil,subprocess,tempfile,time
from pathlib import Path
from zoneinfo import ZoneInfo
BASE='https://vey-house-audio.vayhouseradio.workers.dev/'
UA='VeyHouse-Monitor/2.0'
PARIS=ZoneInfo('Europe/Paris')


def expected_dj(now):
 p=dt.datetime.fromtimestamp(now,PARIS);day=p.weekday()
 slots={0:[(23,'Solardo','solardo')],1:[(23,'Mr. Belt & Wezol','mr-belt-wezol')],2:[(23,'Franky Rizardo','franky-rizardo')],3:[(23,'Fedde Le Grand','fedde-le-grand')],4:[(23,'David Penn','david-penn')],5:[(20,'Defected Radio','defected'),(22,'Toolroom Radio','toolroom')],6:[(21,'Nora En Pure','nora-en-pure'),(23,'Claptone','claptone')]}
 # Check the beginning, not the end of shows that legitimately finish early.
 for hour,artist,slug in slots[day]:
  start=p.replace(hour=hour,minute=0,second=0,microsecond=0).timestamp()
  if 120<=now-start<=2700:return {'artist':artist,'slug':slug,'start':int(start*1000)}
 return None


def metadata_issues(before,after,start,end):
 issues=[]
 if not isinstance(before,dict) or not isinstance(after,dict):return ['Métadonnées à l’antenne absentes ou invalides.']
 if before.get('file') and before.get('file')==after.get('file'):
  a,b=before.get('offset'),after.get('offset')
  if isinstance(a,(int,float)) and isinstance(b,(int,float)) and end-start>=30 and b-a<end-start-8:
   issues.append('La position du morceau ne progresse pas normalement pendant le contrôle.')
 # A deliberate studio takeover is valid, including during a DJ slot.
 if after.get('program')=='Direct Vey House':return issues
 expected=expected_dj(end)
 if expected and start*1000>=expected['start']+120000:
  actual=after.get('program')
  if actual!=expected['artist']:issues.append('Programme DJ attendu : '+expected['artist']+' ; reçu : '+str(actual)+'.')
  elif abs(after.get('start',0)-expected['start'])>2000:issues.append('Le créneau DJ ne correspond pas à son heure prévue.')
 return issues


def pcm_issues(samples,rate=8000):
 issues=[];width=rate//10;quiet=maximum=0
 for at in range(0,len(samples)-width+1,width):
  window=samples[at:at+width];rms=math.sqrt(sum(v*v for v in window)/width)
  quiet=quiet+1 if rms<32768*10**(-50/20) else 0;maximum=max(maximum,quiet)
 seconds=len(samples)/rate
 if seconds<30:issues.append('Moins de 30 secondes d’audio décodable reçues.')
 if maximum>=120:issues.append('Silence prolongé : '+str(round(maximum/10,1))+' secondes sous −50 dBFS.')
 return issues,{'decodedSeconds':round(seconds,2),'longestSilenceSeconds':maximum/10}


def repeated_audio(data):
 """Detect exact MPEG sequences repeating for about 45 seconds, not similar beats."""
 frames=[];i=0
 while i+4<=len(data):
  h=int.from_bytes(data[i:i+4],'big');sr=(h>>10)&3;br=(h>>12)&15
  if h&0xfffe0000!=0xfffa0000 or sr==3 or br in (0,15):i+=1;continue
  rate=(44100,48000,32000)[sr];bit=(0,32,40,48,56,64,80,96,112,128,160,192,224,256,320)[br];n=144000*bit//rate+((h>>9)&1)
  if i+n>len(data):break
  frames.append(data[i:i+n]);i+=n
 hashes=[hashlib.sha256(b''.join(frames[k:k+600])).digest() for k in range(0,len(frames)-599,600)]
 return any(hashes[k]==hashes[k-1]==hashes[k-2] for k in range(2,len(hashes)))


def fetch_json(path):
 p=subprocess.run(['curl','-fLsS','-A',UA,'--connect-timeout','10','--max-time','20',BASE+path],capture_output=True,timeout=25)
 if p.returncode:raise RuntimeError('Lecture '+path+' impossible : '+p.stderr.decode()[-150:])
 return json.loads(p.stdout)


def capture(target,seconds=50):
 started=time.monotonic()
 p=subprocess.run(['curl','-fLsS','-A',UA,'--connect-timeout','10','--max-time',str(seconds),'--max-filesize','5000000',BASE+'live.mp3','-o',str(target)],capture_output=True,timeout=seconds+15)
 # curl 28 is the intentional end of this finite sample, not a radio failure.
 if p.returncode not in (0,28) or not target.exists() or target.stat().st_size<4096:raise RuntimeError('Flux MP3 indisponible ou interrompu.')
 if p.returncode==28 and time.monotonic()-started<seconds-2:raise RuntimeError('Le flux s’est bloqué avant la fin du contrôle.')
 return target.read_bytes()


def audio_check(data,ffmpeg,root):
 src=root/'capture.mp3';src.write_bytes(data);dst=root/'decoded.pcm'
 p=subprocess.run([ffmpeg,'-hide_banner','-nostdin','-v','error','-y','-i',str(src),'-vn','-ar','8000','-ac','1','-f','s16le',str(dst)],capture_output=True,timeout=35)
 if p.returncode or not dst.exists():return ['Le flux MP3 ne peut pas être décodé.'],{}
 samples=array.array('h');samples.frombytes(dst.read_bytes())
 import sys
 if sys.byteorder!='little':samples.byteswap()
 issues,stats=pcm_issues(samples)
 if repeated_audio(data):issues.append('La même séquence MP3 se répète pendant environ 45 secondes.')
 return issues,stats


def broadcast_check(meta,now,client):
 expected=expected_dj(now)
 if not client or not expected or meta.get('program')=='Direct Vey House':return []
 try:
  obj=client.get_object(Bucket='vey-house-audio',Key='broadcast-latest/'+expected['slug']+'.json');entry=json.loads(obj['Body'].read())
 except client.exceptions.NoSuchKey:return ['Aucun départ de diffusion confirmé pour le DJ attendu.']
 if not entry.get('confirmed') or entry.get('start')!=expected['start'] or entry.get('artist')!=expected['artist']:
  return ['La lecture du set prévu n’a pas été confirmée sur le flux commun.']
 return []


def main():
 ffmpeg=os.getenv('FFMPEG') or shutil.which('ffmpeg')
 if not ffmpeg:
  import imageio_ffmpeg
  ffmpeg=imageio_ffmpeg.get_ffmpeg_exe()
 client=None
 if os.getenv('R2_ENDPOINT'):
  import boto3
  client=boto3.client('s3',endpoint_url=os.environ['R2_ENDPOINT'],aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'],aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'],region_name='auto')
 report={'checkedAt':dt.datetime.now(dt.timezone.utc).isoformat(),'attempts':[]};healthy=False
 for attempt in range(2):
  start=time.time();result={'attempt':attempt+1,'issues':[]}
  try:
   before=fetch_json('now-playing.json');start=time.time()
   with tempfile.TemporaryDirectory() as td:
    root=Path(td);data=capture(root/'stream.mp3');end=time.time();after=fetch_json('now-playing.json');issues,stats=audio_check(data,ffmpeg,root)
   if stats.get('decodedSeconds',0)<end-start-10:issues.append('Le flux ne fournit pas assez d’audio pendant le contrôle.')
   issues+=metadata_issues(before,after,start,end);issues+=broadcast_check(after,end,client)
   result.update(stats,issues=issues,program=after.get('program'),bytes=len(data),expectedDJ=expected_dj(end))
  except Exception as error:result['issues']=[str(error)]
  report['attempts'].append(result);print(json.dumps(result,ensure_ascii=False),flush=True)
  if not result['issues']:healthy=True;break
  if attempt==0:time.sleep(10)
 report['healthy']=healthy;Path('monitor-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
 if not healthy:
  for issue in report['attempts'][-1]['issues']:print('::error::Vey House : '+issue,flush=True)
  raise SystemExit(1)
 print('Vey House : flux décodable, pas de silence prolongé ni de blocage détecté ; programmation vérifiée.',flush=True)

if __name__=='__main__':main()
