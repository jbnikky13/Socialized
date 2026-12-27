from __future__ import annotations
import os, subprocess, tempfile, time, json, re
from pathlib import Path
from urllib.parse import urlparse
from PIL import Image, ImageStat
import requests
from services.thumbnail import generate_thumbnail
from services.scene_motion import make_scene_overlay
from services.captions import add_captions, captions_from_payload
from services.story_video import render_story, story_seconds
from services.remix_video import render_remix, remix_seconds
from services.character_dance import render_character_remix
from services.song_acting import render_song_acting
from services.character_dance import song_seconds as _song_seconds
from services.stick_figure import footage_has_person
DEFAULT_CHARACTER=Path(__file__).resolve().parent.parent/'assets'/'default_character.jpg'

SUPABASE_URL=os.environ['SUPABASE_URL'].rstrip('/')
SUPABASE_SERVICE_ROLE_KEY=os.environ['SUPABASE_SERVICE_ROLE_KEY']
BUCKET=os.getenv('SUPABASE_STORAGE_BUCKET','media-assets')
MAX_IMAGE_MB=int(os.getenv('MAX_IMAGE_MB','20'))
RENDER_JOB_ID=os.getenv('RENDER_JOB_ID','').strip()
HEADERS={'apikey':SUPABASE_SERVICE_ROLE_KEY,'Authorization':f'Bearer {SUPABASE_SERVICE_ROLE_KEY}','Content-Type':'application/json'}

def sb_get(path,params=None):
 r=requests.get(f'{SUPABASE_URL}/rest/v1/{path}',headers=HEADERS,params=params,timeout=30); r.raise_for_status(); return r.json()
def sb_patch(path,params,payload):
 r=requests.patch(f'{SUPABASE_URL}/rest/v1/{path}',headers={**HEADERS,'Prefer':'return=minimal'},params=params,json=payload,timeout=30); r.raise_for_status()
def update_job(job_id,**fields):
 try: sb_patch('render_jobs',{'id':f'eq.{job_id}'},fields)
 except Exception as exc: print(f'Job update warning: {exc}')

def download_image(url,destination):
 p=urlparse(str(url).strip())
 if p.scheme not in {'http','https'} or not p.netloc: raise ValueError('Environment image URL must be a complete public http(s) URL.')
 with requests.get(str(url).strip(),stream=True,timeout=(15,60),headers={'User-Agent':'Socialized-Ambient-Worker/4.0'}) as r:
  r.raise_for_status(); ct=(r.headers.get('content-type') or '').lower()
  if not ct.startswith('image/'): raise ValueError(f'Environment URL did not return an image (content-type: {ct or "unknown"}).')
  total=0
  with destination.open('wb') as fh:
   for chunk in r.iter_content(262144):
    if chunk:
     total+=len(chunk)
     if total>MAX_IMAGE_MB*1024*1024: raise ValueError(f'Environment image exceeds {MAX_IMAGE_MB} MB.')
     fh.write(chunk)

def choose_sound(image_path,title=''):
 """Choose the visual effect from the uploaded image first.

    This deliberately does NOT let a generic title such as 'cozy night' override
    the photo. We score image color/brightness/contrast features, then use title
    words only as a small tie-breaker. This prevents rain/fire effects from being
    selected just because the title contains a keyword.
 """
 title_text=(title or '').lower()
 img=Image.open(image_path).convert('RGB').resize((128,128))
 pixels=list(img.getdata())
 n=max(1,len(pixels))
 r=sum(p[0] for p in pixels)/n; g=sum(p[1] for p in pixels)/n; b=sum(p[2] for p in pixels)/n
 brightness=(r+g+b)/3
 warm=sum(1 for rr,gg,bb in pixels if rr>gg*1.12 and rr>bb*1.25 and rr>85)/n
 blue=sum(1 for rr,gg,bb in pixels if bb>rr*1.12 and bb>gg*1.03)/n
 green=sum(1 for rr,gg,bb in pixels if gg>rr*1.08 and gg>bb*1.08)/n
 bright=sum(1 for rr,gg,bb in pixels if (rr+gg+bb)/3>205)/n
 dark=sum(1 for rr,gg,bb in pixels if (rr+gg+bb)/3<85)/n
 gray=sum(1 for rr,gg,bb in pixels if max(rr,gg,bb)-min(rr,gg,bb)<22)/n
 scores={k:0.0 for k in ('rain','fireplace','forest','snow','cafe')}
 # Image evidence gets the dominant weight.
 scores['rain'] += blue*4.5 + dark*1.3 + (0.7 if brightness<125 else 0)
 scores['fireplace'] += warm*5.0 + dark*1.0 + (0.8 if brightness<170 else 0)
 scores['forest'] += green*5.0 + (0.5 if g>r and g>b else 0)
 scores['snow'] += bright*2.7 + gray*1.4 + (0.8 if b>=r*0.95 and brightness>170 else 0)
 scores['cafe'] += warm*1.0 + gray*1.1 + (0.5 if 90<brightness<210 else 0)

 # Explicit visual keywords are only a small tie-breaker, never the main signal.
 keyword_groups={
  'rain':('rain','rainy','storm','wet','puddle','downpour','drizzle','monsoon'),
  'fireplace':('fireplace','fire','hearth','flame','campfire','bonfire','candle'),
  'forest':('forest','woods','jungle','garden','trees','nature','greenery'),
  'snow':('snow','winter','ice','frost','blizzard'),
  'cafe':('cafe','coffee','library','study','book','restaurant')
 }
 for kind,words in keyword_groups.items():
  if any(re.search(r'\b'+re.escape(w)+r'\b',title_text) for w in words): scores[kind]+=1.25

 kind=max(scores,key=scores.get)
 # Avoid forcing a dramatic overlay on genuinely ambiguous images.
 ranked=sorted(scores.values(),reverse=True)
 confidence=(ranked[0]-ranked[1]) if len(ranked)>1 else ranked[0]
 if confidence<0.45 and brightness>210 and blue<0.12:
  kind='cafe'
 source='image+title-tiebreaker'
 print(f'Scene classifier: {kind} | scores={{{", ".join(f"{k}:{v:.2f}" for k,v in scores.items())}}} | brightness={brightness:.1f} blue={blue:.2f} green={green:.2f} warm={warm:.2f}')
 return kind,source

def audio_filter(kind):
 if kind=='rain':return 'anoisesrc=color=white:amplitude=0.055:sample_rate=44100,highpass=f=900,lowpass=f=9000,volume=0.72'
 if kind=='fireplace':return 'anoisesrc=color=brown:amplitude=0.07:sample_rate=44100,lowpass=f=1800,highpass=f=90,volume=0.78'
 if kind=='forest':return 'anoisesrc=color=pink:amplitude=0.055:sample_rate=44100,lowpass=f=1400,highpass=f=120,volume=0.72'
 if kind=='snow':return 'anoisesrc=color=pink:amplitude=0.045:sample_rate=44100,lowpass=f=850,volume=0.70'
 if kind=='cafe':return 'anoisesrc=color=brown:amplitude=0.045:sample_rate=44100,lowpass=f=2400,highpass=f=100,volume=0.68'
 return 'anoisesrc=color=brown:amplitude=0.038:sample_rate=44100,lowpass=f=900,volume=0.68'

def run_ffmpeg(image,output,duration_hours,sound_kind,scene_overlay=None,job_id=None,width=1280,height=720,song_path=None):
 duration=max(15.0,min(float(duration_hours or 1.0)*3600,6*3600)); audio_duration=duration+2
 size=f'{width}:{height}'
 audio_in=['-stream_loop','-1','-i',str(song_path)] if song_path else ['-f','lavfi','-t',str(audio_duration),'-i',audio_filter(sound_kind)]
 inputs=['-loop','1','-i',str(image),*audio_in]
 if scene_overlay: inputs += ['-stream_loop','-1','-i',str(scene_overlay)]
 atail='[1:a]atrim=0:%s,asetpts=PTS-STARTPTS,afade=t=in:st=0:d=1,afade=t=out:st=%s:d=1,loudnorm=I=-15:LRA=7:TP=-1.5[a]'%(audio_duration,duration-1)
 if scene_overlay:
  filter_complex=f'[0:v]scale={size}:force_original_aspect_ratio=decrease,pad={size}:(ow-iw)/2:(oh-ih)/2[base];[2:v]scale={size}:flags=bilinear[scene];[base][scene]overlay=shortest=1:format=auto,format=yuv420p[v];'+atail
 else:
  filter_complex=f'[0:v]scale={size}:force_original_aspect_ratio=decrease,pad={size}:(ow-iw)/2:(oh-ih)/2,format=yuv420p[v];'+atail
 cmd=['ffmpeg','-y',*inputs,'-filter_complex',filter_complex,'-map','[v]','-map','[a]','-t',str(duration),'-r','30','-c:v','libx264','-preset','veryfast','-crf','28','-pix_fmt','yuv420p','-profile:v','main','-level','4.0','-c:a','aac','-b:a','128k','-ar','44100','-movflags','+faststart','-progress','pipe:1','-nostats',str(output)]
 proc=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,bufsize=1)
 last_progress=42
 if proc.stdout:
  for line in proc.stdout:
   line=line.strip()
   if line.startswith('out_time_ms='):
    try: out_time=int(line.split('=',1)[1])/1_000_000
    except ValueError: continue
    pct_int=int(42+min(33,max(0,(out_time/max(duration,1))*33)))
    if job_id and pct_int>=last_progress+2:
     update_job(job_id,progress=pct_int); last_progress=pct_int
 rc=proc.wait(); stderr=proc.stderr.read() if proc.stderr else ''
 if rc!=0: raise RuntimeError(f'ffmpeg failed with exit code {rc}: {stderr[-6000:]}')
 if not output.exists() or output.stat().st_size < 1024: raise RuntimeError('FFmpeg reported success but produced an empty or tiny MP4.')
 if job_id: update_job(job_id,progress=75)

MAX_AUDIO_MB=int(os.getenv('MAX_AUDIO_MB','80'))
MAX_VIDEO_MB=int(os.getenv('MAX_SOURCE_VIDEO_MB','500'))

def download_video(url,destination):
 p=urlparse(str(url).strip())
 if p.scheme not in {'http','https'} or not p.netloc: raise ValueError('Video URL must be a complete public http(s) URL.')
 total=0
 with requests.get(str(url).strip(),stream=True,timeout=(15,300),headers={'User-Agent':'Socialized-Ambient-Worker/4.0'}) as r:
  r.raise_for_status()
  with destination.open('wb') as fh:
   for chunk in r.iter_content(262144):
    if chunk:
     total+=len(chunk)
     if total>MAX_VIDEO_MB*1024*1024: raise ValueError(f'Source video exceeds {MAX_VIDEO_MB} MB.')
     fh.write(chunk)
 if total==0: raise ValueError('Source video download was empty.')
 return destination

def download_audio(url,destination):
 p=urlparse(str(url).strip())
 if p.scheme not in {'http','https'} or not p.netloc: raise ValueError('Song URL must be a complete public http(s) URL.')
 total=0
 with requests.get(str(url).strip(),stream=True,timeout=(15,120),headers={'User-Agent':'Socialized-Ambient-Worker/4.0'}) as r:
  r.raise_for_status()
  with destination.open('wb') as fh:
   for chunk in r.iter_content(262144):
    if chunk:
     total+=len(chunk)
     if total>MAX_AUDIO_MB*1024*1024: raise ValueError(f'Song exceeds {MAX_AUDIO_MB} MB.')
     fh.write(chunk)
 if total==0: raise ValueError('Song download was empty.')
 return destination

def validate_mp4(path,duration_hours,width=1280,height=720,min_seconds=15.0):
 if not path.exists(): raise RuntimeError('Rendered MP4 does not exist.')
 size=path.stat().st_size
 if size < 10240: raise RuntimeError(f'Rendered MP4 is suspiciously small ({size} bytes).')
 probe=['ffprobe','-v','error','-show_entries','format=format_name,duration,size:stream=index,codec_type,codec_name,width,height,r_frame_rate','-of','json',str(path)]
 p=subprocess.run(probe,capture_output=True,text=True,timeout=120)
 if p.returncode!=0: raise RuntimeError(f'ffprobe rejected the rendered MP4: {p.stderr[-3000:]}')
 try: info=json.loads(p.stdout)
 except Exception as exc: raise RuntimeError(f'ffprobe returned invalid JSON: {exc}')
 fmt=info.get('format') or {}; streams=info.get('streams') or []
 video=next((s for s in streams if s.get('codec_type')=='video'),None); audio=next((s for s in streams if s.get('codec_type')=='audio'),None)
 if not video: raise RuntimeError('Rendered MP4 has no video stream.')
 if video.get('codec_name')!='h264': raise RuntimeError(f'Rendered MP4 video codec is {video.get("codec_name")}, expected h264.')
 if int(video.get('width') or 0)!=width or int(video.get('height') or 0)!=height: raise RuntimeError(f'Rendered MP4 has unexpected video dimensions: {video.get("width")}x{video.get("height")}.')
 if audio and audio.get('codec_name')!='aac': raise RuntimeError(f'Rendered MP4 audio codec is {audio.get("codec_name")}, expected aac.')
 duration=float(fmt.get('duration') or 0); expected=max(min_seconds,float(duration_hours or 1.0)*3600)
 if duration < min(expected*0.98,expected-1): raise RuntimeError(f'Rendered MP4 duration is too short: {duration:.2f}s vs expected about {expected:.2f}s.')
 decode=['ffmpeg','-v','error','-i',str(path),'-map','0:v:0','-map','0:a:0?','-f','null','-']
 d=subprocess.run(decode,capture_output=True,text=True,timeout=max(180,int(duration/2)))
 if d.returncode!=0: raise RuntimeError(f'Rendered MP4 decode validation failed: {d.stderr[-4000:]}')
 print(f'Validated MP4: {size/1024/1024:.1f} MB, {duration/3600:.2f}h, h264/aac, {width}x{height}')

def _public_url(storage_path): return f'{SUPABASE_URL}/storage/v1/object/public/{BUCKET}/{storage_path}'

def _standard_upload(path,storage_path,content_type,job_id=None,progress_start=75,progress_end=95):
 url=f'{SUPABASE_URL}/storage/v1/object/{BUCKET}/{storage_path}'; size=path.stat().st_size
 for attempt in range(5):
  try:
   with path.open('rb') as fh:
    rr=requests.post(url,headers={'Authorization':f'Bearer {SUPABASE_SERVICE_ROLE_KEY}','apikey':SUPABASE_SERVICE_ROLE_KEY,'Content-Type':content_type,'x-upsert':'true'},data=fh,timeout=900)
   if rr.status_code in (200,201): break
   if attempt==4: raise RuntimeError(f'Supabase upload failed ({rr.status_code}): {rr.text[:1000]}')
   print(f'Supabase upload attempt {attempt+1} failed ({rr.status_code}); retrying.')
  except requests.RequestException as exc:
   if attempt==4: raise RuntimeError(f'Supabase upload request failed: {exc}')
   print(f'Supabase upload attempt {attempt+1} failed: {exc}; retrying.')
  time.sleep(2**attempt)
 public=_public_url(storage_path)
 for attempt in range(5):
  try:
   head=requests.head(public,timeout=30)
   if head.status_code==200:
    remote_size=int(head.headers.get('content-length','0') or 0)
    if remote_size and remote_size != size: raise RuntimeError(f'Uploaded object size mismatch: local {size}, remote {remote_size}.')
    if content_type=='video/mp4':
     probe=requests.get(public,headers={'Range':'bytes=0-31'},timeout=30)
     if probe.status_code not in (200,206) or len(probe.content)<12 or probe.content[4:8]!=b'ftyp': raise RuntimeError('Uploaded MP4 failed storage playback probe: missing MP4 ftyp header.')
    return public
   print(f'Upload verification attempt {attempt+1}: HTTP {head.status_code}')
  except requests.RequestException as exc: print(f'Upload verification warning: {exc}')
  time.sleep(2**attempt)
 raise RuntimeError('Supabase upload completed but the stored object could not be verified.')

def upload(path,storage_path,content_type,job_id=None,progress_start=75,progress_end=95): return _standard_upload(path,storage_path,content_type,job_id,progress_start,progress_end)

def claim_job(job_id=None):
 params={'select':'*','status':'eq.queued','limit':'1'}
 if job_id: params['id']=f'eq.{job_id}'
 else: params['order']='created_at.asc'
 rows=sb_get('render_jobs',params)
 if not rows:return None
 job=rows[0]; update_job(job['id'],status='processing',progress=5); return job

def process_lyrics(job):
 job_id=job['id']; payload=job.get('payload') or {}; remix=payload.get('remix') or {}; title=str(payload.get('title') or 'Lyric Acting'); label=str(payload.get('thumbnail_label') or 'SOCIALIZED LYRICS')
 audio_spec=remix.get('audio') or {}
 if str(audio_spec.get('type') or '')!='song' or not audio_spec.get('url'): raise ValueError('Lyric acting needs a song.')
 W,H=(720,1280) if str(payload.get('orientation','landscape')).lower()=='portrait' else (1280,720)
 with tempfile.TemporaryDirectory(prefix='socialized-') as td:
  root=Path(td); output=root/'lyrics.mp4'; frame=root/'frame.jpg'; thumb=root/'thumbnail.jpg'
  update_job(job_id,progress=10); song=download_audio(str(audio_spec['url']),root/'song.audio'); update_job(job_id,progress=25)
  seconds=min(300.0,_song_seconds(song,cap=300.0))
  backgrounds=[]
  for i,b in enumerate(remix.get('backgrounds') or []):
   kind='image' if str(b.get('kind'))=='image' else 'video'
   dest=root/f'background_{i}.{"img" if kind=="image" else "mp4"}'
   (download_image if kind=='image' else download_video)(str(b.get('url')),dest)
   backgrounds.append({'path':str(dest),'kind':kind})
  update_job(job_id,progress=20)
  render_song_acting(song,output,W,H,seconds,genre=str(remix.get('genre') or 'auto'),figures=int(remix['figures']) if remix.get('figures') is not None else 1,title=title,backgrounds=backgrounds); update_job(job_id,progress=85)
  validate_mp4(output,seconds/3600,W,H,min_seconds=0.5)
  subprocess.run(['ffmpeg','-v','error','-y','-ss','1','-i',str(output),'-frames:v','1',str(frame)],check=True)
  generate_thumbnail(frame,thumb,title,label); update_job(job_id,progress=90)
  video_path=f'jobs/{job_id}/lyrics.mp4'; thumb_path=f'jobs/{job_id}/thumbnail.jpg'
  video_url=upload(output,video_path,'video/mp4',job_id,90,96); thumb_url=upload(thumb,thumb_path,'image/jpeg',job_id,96,99)
  update_job(job_id,status='completed',progress=100,result={'title':title,'public_url':video_url,'video_url':video_url,'thumbnail_url':thumb_url,'video_storage_path':video_path,'thumbnail_storage_path':thumb_path,'duration_seconds':seconds,'soundscape':'lyrics','style':'stick','kind':'lyric_acting'})

def process_remix(job):
 job_id=job['id']; payload=job.get('payload') or {}; remix=payload.get('remix') or {}; title=str(payload.get('title') or 'Remix'); label=str(payload.get('thumbnail_label') or 'SOCIALIZED REMIX')
 if remix.get('mode')=='lyrics': return process_lyrics(job)
 clips_in=remix.get('clips') or []
 if not clips_in: raise ValueError('Remix job has no clips.')
 if len(clips_in)>30: raise ValueError('Remixes are limited to 30 clips.')
 W,H=(720,1280) if str(payload.get('orientation','landscape')).lower()=='portrait' else (1280,720)
 with tempfile.TemporaryDirectory(prefix='socialized-') as td:
  root=Path(td); sources={}; clips=[]
  update_job(job_id,progress=8)
  for c in clips_in:
   url=str(c.get('source_url') or '').strip()
   if url not in sources: sources[url]=download_video(url,root/f'source_{len(sources):02d}.mp4'); update_job(job_id,progress=min(35,8+5*len(sources)))
   clips.append({'source':str(sources[url]),'start':float(c['start']),'end':float(c['end'])})
  audio_spec=remix.get('audio') or {'type':'none'}; kind=str(audio_spec.get('type') or 'none')
  if kind=='song':
   audio={'type':'song','path':str(download_audio(str(audio_spec['url']),root/'song.audio'))}
  elif kind=='video':
   url=str(audio_spec['url']).strip()
   path=sources[url] if url in sources else download_video(url,root/'audio_source.mp4')
   audio={'type':'video','path':str(path),'start':float(audio_spec.get('start',0) or 0)}
  else:
   audio={'type':'none'}
  update_job(job_id,progress=40)
  output=root/'remix.mp4'; thumb=root/'thumbnail.jpg'; frame=root/'frame.jpg'
  style=str(remix.get('style') or 'cartoon'); character_url=str(remix.get('character_url') or '').strip(); total_seconds=remix_seconds(clips)
  use_character=style=='cartoon' or (style=='stick' and not footage_has_person(clips))
  if use_character:
   if total_seconds>300: raise ValueError('Remixes with our character are limited to 5 minutes.')
   character=root/'remix_character.img'
   if character_url: download_image(character_url,character)
   else:
    import shutil; shutil.copy(DEFAULT_CHARACTER,character)
   soundtrack=None
   if audio['type']=='song': soundtrack=audio['path']
   elif audio['type']=='video':
    soundtrack=str(root/'soundtrack.m4a')
    subprocess.run(['ffmpeg','-v','error','-y','-ss',str(audio.get('start',0)),'-i',audio['path'],'-t',str(total_seconds),'-vn','-c:a','aac','-b:a','160k',soundtrack],check=True)
   render_character_remix(character,soundtrack,total_seconds,output,W,H)
  else:
   render_remix(clips,audio,output,W,H,style=style)
  update_job(job_id,progress=80)
  total=remix_seconds(clips)
  validate_mp4(output,total/3600,W,H,min_seconds=0.5)
  subprocess.run(['ffmpeg','-v','error','-y','-ss','0.5','-i',str(output),'-frames:v','1',str(frame)],check=True)
  generate_thumbnail(frame,thumb,title,label); update_job(job_id,progress=86)
  video_path=f'jobs/{job_id}/remix.mp4'; thumb_path=f'jobs/{job_id}/thumbnail.jpg'
  video_url=upload(output,video_path,'video/mp4',job_id,86,95); thumb_url=upload(thumb,thumb_path,'image/jpeg',job_id,95,99)
  update_job(job_id,status='completed',progress=100,result={'title':title,'public_url':video_url,'video_url':video_url,'thumbnail_url':thumb_url,'video_storage_path':video_path,'thumbnail_storage_path':thumb_path,'duration_seconds':total,'clip_count':len(clips),'soundscape':kind,'style':str(remix.get('style') or 'cartoon'),'kind':'remix'})

def process_story(job):
 job_id=job['id']; payload=job.get('payload') or {}; story=payload.get('story') or {}; title=str(payload.get('title') or 'Illustrated Story'); label=str(payload.get('thumbnail_label') or 'SOCIALIZED STORIES')
 scenes_in=story.get('scenes') or []
 if not scenes_in: raise ValueError('Story render job has no scenes.')
 W,H=(720,1280) if str(payload.get('orientation','portrait')).lower()=='portrait' else (1280,720)
 with tempfile.TemporaryDirectory(prefix='socialized-') as td:
  root=Path(td); scenes=[]
  update_job(job_id,progress=10)
  for i,sc in enumerate(scenes_in):
   img=root/f'scene_{i:02d}.jpg'; download_image(str(sc.get('image_url') or ''),img)
   spec={k:v for k,v in sc.items() if k!='image_url'}; spec['image']=str(img); scenes.append(spec)
   update_job(job_id,progress=10+int(25*(i+1)/len(scenes_in)))
  output=root/'story.mp4'; thumb=root/'thumbnail.jpg'
  render_story(scenes,output,W,H,ambience=bool(story.get('ambience',True)))
  update_job(job_id,progress=70)
  validate_mp4(output,story_seconds(scenes)/3600,W,H)
  generate_thumbnail(Path(scenes[0]['image']),thumb,title,label); update_job(job_id,progress=78)
  video_path=f'jobs/{job_id}/story.mp4'; thumb_path=f'jobs/{job_id}/thumbnail.jpg'
  video_url=upload(output,video_path,'video/mp4',job_id,78,94); thumb_url=upload(thumb,thumb_path,'image/jpeg',job_id,94,99)
  update_job(job_id,status='completed',progress=100,result={'title':title,'public_url':video_url,'video_url':video_url,'thumbnail_url':thumb_url,'video_storage_path':video_path,'thumbnail_storage_path':thumb_path,'duration_seconds':story_seconds(scenes),'scene_count':len(scenes),'orientation':'portrait' if H>W else 'landscape','kind':'illustrated_story'})

def process_dance(job):
 import cv2
 from services.character_dance import cutout, audio_energy, render_dance, add_song, song_seconds
 job_id=job['id']; payload=job.get('payload') or {}; dance=payload.get('dance') or {}; title=str(payload.get('title') or 'Character Dance'); label=str(payload.get('thumbnail_label') or 'SOCIALIZED DANCE')
 if not dance.get('character_url') or not dance.get('audio_url'): raise ValueError('Dance job needs a character image and a song.')
 W,H=(720,1280) if str(payload.get('orientation','landscape')).lower()=='portrait' else (1280,720)
 with tempfile.TemporaryDirectory(prefix='socialized-') as td:
  root=Path(td); char_file=root/'character.img'; output=root/'dance_silent.mp4'; final=root/'dance.mp4'; thumb=root/'thumbnail.jpg'; frame=root/'frame.jpg'
  update_job(job_id,progress=10); download_image(str(dance['character_url']),char_file)
  img=cv2.imread(str(char_file), cv2.IMREAD_COLOR)
  if img is None: raise ValueError('Could not read the character image.')
  character=cutout(img); update_job(job_id,progress=20)
  song=download_audio(str(dance['audio_url']),root/'song.audio'); update_job(job_id,progress=30)
  seconds=min(300.0,song_seconds(song))
  energy=audio_energy(song,seconds); update_job(job_id,progress=40)
  render_dance(character,energy,output,W,H); update_job(job_id,progress=70)
  add_song(output,song,final); update_job(job_id,progress=78)
  validate_mp4(final,seconds/3600,W,H,min_seconds=0.5)
  subprocess.run(['ffmpeg','-v','error','-y','-ss','0.2','-i',str(final),'-frames:v','1',str(frame)],check=True)
  generate_thumbnail(frame,thumb,title,label); update_job(job_id,progress=84)
  video_path=f'jobs/{job_id}/dance.mp4'; thumb_path=f'jobs/{job_id}/thumbnail.jpg'
  video_url=upload(final,video_path,'video/mp4',job_id,84,95); thumb_url=upload(thumb,thumb_path,'image/jpeg',job_id,95,99)
  update_job(job_id,status='completed',progress=100,result={'title':title,'public_url':video_url,'video_url':video_url,'thumbnail_url':thumb_url,'video_storage_path':video_path,'thumbnail_storage_path':thumb_path,'duration_seconds':seconds,'kind':'character_dance'})

def process(job):
 if (job.get('payload') or {}).get('remix'): return process_remix(job)
 if (job.get('payload') or {}).get('dance'): return process_dance(job)
 if (job.get('payload') or {}).get('story'): return process_story(job)
 job_id=job['id']; payload=job.get('payload') or {}; image_url=str(payload.get('image_url') or ''); duration_hours=float(payload.get('duration_hours',1.0)); title=str(payload.get('title') or 'Ambient World'); label=str(payload.get('thumbnail_label') or 'SOCIALIZED AMBIENT WORLDS')
 W,H=(720,1280) if str(payload.get('orientation','landscape')).lower()=='portrait' else (1280,720)
 with tempfile.TemporaryDirectory(prefix='socialized-') as td:
  root=Path(td); image=root/'environment.jpg'; output=root/'ambient.mp4'; thumb=root/'thumbnail.jpg'; scene=None
  update_job(job_id,progress=10); download_image(image_url,image); update_job(job_id,progress=25); sound_kind,sound_source=choose_sound(image,title); update_job(job_id,progress=30); generate_thumbnail(image,thumb,title,label); update_job(job_id,progress=35)
  if sound_kind in {'rain','snow','fireplace','candle','forest','cafe'}:
   scene=root/'scene_overlay.mov'; make_scene_overlay(scene,sound_kind,width=W//2,height=H//2); update_job(job_id,progress=42)
  song_path=None
  if payload.get('audio_url'):
   song_path=download_audio(str(payload['audio_url']),root/'song.audio'); update_job(job_id,progress=40)
  run_ffmpeg(image,output,duration_hours,sound_kind,scene,job_id,W,H,song_path); cap_spec=payload.get('captions')
  if cap_spec:
   burned=root/'ambient_captioned.mp4'; add_captions(output,burned,captions_from_payload(cap_spec,max(15.0,float(duration_hours or 1.0)*3600))); burned.replace(output); print('Captions burned in.')
  validate_mp4(output,duration_hours,W,H); update_job(job_id,progress=76)
  video_path=f'jobs/{job_id}/ambient.mp4'; thumb_path=f'jobs/{job_id}/thumbnail.jpg'; video_url=upload(output,video_path,'video/mp4',job_id,76,96); thumb_url=upload(thumb,thumb_path,'image/jpeg',job_id,96,99)
  motion={'rain':'falling_rain','snow':'falling_snow','fireplace':'fire_glow','candle':'candle_flicker','forest':'forest_sway','cafe':'rising_steam'}.get(sound_kind,'static')
  update_job(job_id,status='completed',progress=100,result={'title':title,'public_url':video_url,'video_url':video_url,'thumbnail_url':thumb_url,'video_storage_path':video_path,'thumbnail_storage_path':thumb_path,'duration_hours':duration_hours,'soundscape':sound_kind,'sound_source':sound_source,'loop_ready':True,'visual_motion':motion})

def main():
 job=claim_job(RENDER_JOB_ID or None)
 if not job: print('No target/queued ambient render jobs.'); return
 print(f'Processing render job {job["id"]}')
 try: process(job); print(f'Completed render job {job["id"]}')
 except Exception as exc: print(f'Render job failed: {exc}'); update_job(job['id'],status='failed',progress=0,error=str(exc)); raise

if __name__=='__main__':main()
