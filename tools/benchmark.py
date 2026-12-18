"""Banc local PDF Chrome. Aucun profil personnel ni televersement.
Usage : python test_fluidite_chrome.py --variants baseline skia oopif_off
Dependances deja presentes ici : playwright, pymupdf, pillow, numpy.
Les mesures video sont celles du flux de capture, pas les FPS physiques de l'ecran.
"""
import argparse, asyncio, base64, functools, io, json, statistics, threading, time
import re
import sys
from pathlib import Path
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import pymupdf as fitz
import numpy as np
from PIL import Image
from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
WORK = HERE.parent / 'work' / 'pdf-benchmark'
CHROME = r'C:\Program Files\Google\Chrome\Application\chrome.exe'
VARIANTS = {
    'baseline': [],
    'skia': ['--enable-features=PdfUseSkiaRenderer'],
    'oopif_off': ['--disable-features=PdfOopif'],
    'ink_off': ['--disable-features=PdfInk2'],
    'angle_gl': ['--use-angle=gl'],
    'raster_off': ['--disable-gpu-rasterization'],
    'dcomp_off': ['--disable-direct-composition'],
    'gpu_off': ['--disable-gpu'],
    'full_paint': ['--enable-blink-features=PaintUnderInvalidationChecking'],
    'no_partial': ['--disable-partial-raster'],
    'js_reraster': [],
}

def fixture():
    WORK.mkdir(parents=True, exist_ok=True)
    path = WORK / 'temoin.pdf'
    if not path.exists():
        doc = fitz.open()
        for n in range(8):
            p = doc.new_page(width=595, height=842)
            p.insert_text((40, 45), f'Test PDF natif Chrome - page {n+1}', fontsize=18)
            for i in range(34):
                y = 85 + i * 19
                p.insert_text((40, y), f'{i+1:02d}. Ligne temoin : zoom, rendu vectoriel et defilement. 0123456789', fontsize=10)
                p.draw_line((40,y+4), (550,y+4),color=(.7,.8,.9),width=.4)
            for i in range(35):
                p.draw_circle((60+i*14,760),5,color=(i/35,.3,.7),fill=(.2,.7,i/35))
        doc.save(path)
        pix = doc[0].get_pixmap(matrix=fitz.Matrix(1,1))
        pix.save(WORK / 'temoin-preview.png')
    return path

class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args): pass

def pct(xs, p):
    return round(float(np.percentile(xs,p)),2) if len(xs) else None

async def capture_trial(page, session, action, label, directory):
    frames=[]
    pending=set()
    def on_frame(ev):
        # Timestamp of compositor capture; receipt times are also retained.
        frames.append((ev['metadata']['timestamp'],time.perf_counter(),ev['data']))
        task=asyncio.create_task(session.send('Page.screencastFrameAck',{'sessionId':ev['sessionId']}))
        pending.add(task); task.add_done_callback(pending.discard)
    session.on('Page.screencastFrame',on_frame)
    await session.send('Page.startScreencast',{'format':'jpeg','quality':65,'maxWidth':800,'maxHeight':600,'everyNthFrame':1})
    await asyncio.sleep(.35)
    start=time.perf_counter()
    try:
        await action()
    finally:
        end=time.perf_counter()
    await asyncio.sleep(.8)
    await session.send('Page.stopScreencast')
    session.remove_listener('Page.screencastFrame',on_frame)
    if pending: await asyncio.gather(*pending,return_exceptions=True)
    active=[f for f in frames if start<=f[1]<=end]
    images=[]; changed=[]; prev=None
    # Crop toolbar and scrollbar; compare page content, excluding cursor.
    for ts,receipt,data in frames:
        im=Image.open(io.BytesIO(base64.b64decode(data))).convert('RGB')
        a=np.array(im.crop((35,65,im.width-35,im.height-20)).resize((240,160)),dtype=np.int16)
        delta=float(np.mean(np.abs(a-prev))) if prev is not None else 0
        if delta>1.0: changed.append(receipt)
        prev=a
        images.append(im)
    active_changes=[x for x in changed if start<=x<=end]
    gaps=np.diff([start]+active_changes+[end])*1000
    result={'scenario':label,'input_duration_ms':round((end-start)*1000,1),
            'captured_frames_during_input':len(active),'content_changes_during_input':len(active_changes),
            'capture_change_rate_hz':round(len(active_changes)/max(.001,end-start),1),
            'capture_content_gap_p95_ms':pct(gaps,95),'capture_content_gap_max_ms':pct(gaps,100),
            'first_content_change_ms':round((active_changes[0]-start)*1000,1) if active_changes else None,
            'capture_frame_interval_p95_ms':pct(np.diff([f[0] for f in active])*1000,95),
            'capture_frame_count':len(frames)}
    if images:
        # Contact sheet: first / one-third / two-thirds / final, with times.
        from PIL import ImageDraw
        idxs=sorted(set([0,len(images)//3,2*len(images)//3,len(images)-1]))
        sheet=Image.new('RGB',(800,len(idxs)*320),'#dddddd')
        draw=ImageDraw.Draw(sheet)
        for j,i in enumerate(idxs):
            im=images[i].copy(); im.thumbnail((780,290)); sheet.paste(im,(10,j*320+25))
            draw.text((10,j*320+5),f'{label} t={frames[i][1]-start:.3f}s',fill='black')
        sheet.save(directory / f'{label}.jpg')
    return result

def viewer_phases(pack):
    # Keep the optional injection experiment on the same protocol as the pack.
    sys.path.insert(0, str(HERE.parent))
    from install_pdf_zoom import find_pack
    from patch_pdf_zoom import detect_viewer, unpack
    source = pack or find_pack(Path(CHROME))
    _, resources, aliases = unpack(source.read_bytes())
    _, viewer = detect_viewer(resources, aliases)
    return {"zoomIn": viewer.zoom_in, "end": viewer.end}


async def run_variant(pw, name, url, repeat, trace_enabled=False, scenarios=None, phases=None):
    folder=WORK / f'{name}-{repeat}-{int(time.time())}'
    folder.mkdir(parents=True)
    context=await pw.chromium.launch_persistent_context(str(folder/'profile'),executable_path=CHROME,
        headless=False, viewport={'width':1200,'height':780},device_scale_factor=2,
        chromium_sandbox=True,
        args=['--no-first-run','--no-default-browser-check','--disable-extensions',*VARIANTS[name]])
    try:
        page=context.pages[0]
        session=await context.new_cdp_session(page)
        version=await session.send('Browser.getVersion')
        await page.goto(url,wait_until='load')
        await asyncio.sleep(2)
        await page.screenshot(path=str(folder/'initial.png'))
        frames=[{'name':f.name,'url':f.url} for f in page.frames]
        if trace_enabled:
            await session.send('Tracing.start',{'categories':'-*,toplevel,benchmark,cc,input,latency,viz',
                                               'transferMode':'ReturnAsStream'})
        rows=[]
        async def reset():
            await page.reload(wait_until='load'); await asyncio.sleep(.8)
            if name=='js_reraster':
                viewer=next(f for f in page.frames if f.url.startswith('chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/'))
                installed=await viewer.evaluate('''({zoomIn, end}) => {
                  const viewer=document.querySelector('pdf-viewer');
                  const c=viewer?.currentController;
                  if (!c || typeof c.postMessage_!=='function') {
                    return {ok:false, keys:viewer ? Object.keys(viewer):[], controllerKeys:c?Object.keys(c):[]};
                  }
                  const original=c.postMessage_.bind(c);
                  c.pdfLagFixCount=0;
                  c.postMessage_=message=>{
                    if (message?.type==='viewport' && message.pinchPhase===zoomIn) {
                      ++c.pdfLagFixCount;
                      message={...message,pinchPhase:end};
                    }
                    original(message);
                  };
                  return {ok:true};
                }''', phases)
                (folder/'js-patch-status.json').write_text(json.dumps(installed,indent=2),encoding='utf-8')
                if not installed.get('ok'): raise RuntimeError('Controleur JS non accessible : '+json.dumps(installed))
        async def wheel(direction=1,ctrl=False):
            await page.mouse.move(650,420)
            if ctrl: await page.keyboard.down('Control')
            try:
                t=time.perf_counter()
                for i in range(60):
                    await page.mouse.wheel(0, direction*(3 if ctrl else 14))
                    await asyncio.sleep(max(0,t+(i+1)/30-time.perf_counter()))
            finally:
                if ctrl: await page.keyboard.up('Control')
        async def pinch(scale):
            await session.send('Input.synthesizePinchGesture',{'x':650,'y':420,'scaleFactor':scale,
                              'relativeSpeed':120,'gestureSourceType':'touch'})
        async def touch_scroll():
            await session.send('Input.synthesizeScrollGesture',{'x':650,'y':420,'yDistance':-1000,
                              'speed':700,'gestureSourceType':'touch','preventFling':True})
        async def smooth_scroll():
            await session.send('Input.synthesizeScrollGesture',{'x':650,'y':420,'yDistance':-1000,
                              'speed':700,'gestureSourceType':'mouse','preventFling':True})
        async def keyboard_zoom():
            await page.mouse.click(650,420)
            for i in range(6):
                await page.keyboard.press('Control+='); await asyncio.sleep(.2)
        async def toolbar_zoom():
            viewer=next(f for f in page.frames if f.url.startswith('chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/'))
            buttons=await viewer.get_by_role('button').evaluate_all('(els)=>els.map(e=>({label:e.getAttribute("aria-label"),title:e.title,id:e.id}))')
            (folder/'toolbar-buttons.json').write_text(json.dumps(buttons,indent=2),encoding='utf-8')
            b=viewer.get_by_role('button',name=re.compile(r'^(Zoom in|Zoom avant)$'))
            for i in range(6):
                await b.click(timeout=3000); await asyncio.sleep(.2)
        tests=[('scroll_down',lambda:wheel()),('ctrl_zoom_in',lambda:wheel(-1,True)),
                             ('ctrl_zoom_out',lambda:wheel(1,True)),('touch_pinch_in',lambda:pinch(1.7)),
                             ('touch_pinch_out',lambda:pinch(.65)),('keyboard_zoom_in',keyboard_zoom),
                             ('toolbar_zoom_in',toolbar_zoom),('touch_scroll',touch_scroll),('smooth_scroll',smooth_scroll)]
        for label,action in tests:
            if scenarios and label not in scenarios: continue
            if not scenarios and label in ('keyboard_zoom_in','toolbar_zoom_in','touch_scroll','smooth_scroll'): continue
            await reset()
            try: rows.append(await asyncio.wait_for(capture_trial(page,session,action,label,folder),45))
            except Exception as e:
                rows.append({'scenario':label,'error':str(e) or type(e).__name__})
                print(json.dumps({'variant':name,**rows[-1]}),flush=True)
                (folder/'partial-result.json').write_text(json.dumps({'variant':name,'measurements':rows},indent=2),encoding='utf-8')
                continue
            print(json.dumps({'variant':name,'repeat':repeat,**rows[-1]}),flush=True)
            (folder/'partial-result.json').write_text(json.dumps({'variant':name,'measurements':rows},indent=2),encoding='utf-8')
        result={'variant':name,'repeat':repeat,'version':version,'launch_args':VARIANTS[name],
                'url':url,'frames':frames,'measurements':rows,'artifact_directory':str(folder)}
        if not trace_enabled:
            (folder/'result.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
            return result
        done=asyncio.get_running_loop().create_future()
        session.once('Tracing.tracingComplete',lambda ev:done.set_result(ev))
        await session.send('Tracing.end')
        stream=(await asyncio.wait_for(done,30))['stream']
        chunks=[]
        while True:
            part=await session.send('IO.read',{'handle':stream})
            chunks.append(part['data'])
            if part.get('eof'): break
        await session.send('IO.close',{'handle':stream})
        trace=json.loads(''.join(chunks))
        import gzip
        with gzip.open(folder/'trace.json.gz','wt',encoding='utf-8',compresslevel=1) as f: f.write(''.join(chunks))
        events=trace.get('traceEvents',[])
        durations={}
        for ev in events:
            if ev.get('ph')=='X' and 'dur' in ev:
                durations.setdefault(ev.get('name',''),[]).append(ev['dur']/1000)
        trace_summary=[{'name':k,'count':len(v),'p95_ms':pct(v,95),'max_ms':pct(v,100)}
                       for k,v in durations.items() if any(x in k.lower() for x in ('pdf','draw','raster','latency','frame','task'))]
        trace_summary.sort(key=lambda x:x['max_ms'],reverse=True)
        result={'variant':name,'repeat':repeat,'version':version,'launch_args':VARIANTS[name],
                'url':url,'frames':frames,'measurements':rows,'trace_events':len(events),
                'trace_summary':trace_summary[:45],'artifact_directory':str(folder)}
        (folder/'result.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
        return result
    finally:
        await context.close()

async def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--variants',nargs='+',choices=VARIANTS,default=['baseline','skia','oopif_off','ink_off'])
    ap.add_argument('--repeat',type=int,default=1)
    ap.add_argument('--trace',action='store_true',help='Collecter aussi une trace Chromium complete')
    ap.add_argument('--scenarios',nargs='+',help='Restreindre les scenarios, par exemple ctrl_zoom_in toolbar_zoom_in')
    ap.add_argument('--chrome',type=Path,help='Binaire Chrome/Chromium a tester, par exemple une compilation corrigee')
    ap.add_argument('--pak',type=Path,help='resources.pak non modifie pour la variante js_reraster')
    ap.add_argument('--assert-no-freeze',action='store_true',help='Code de sortie 1 si un zoom avant continu gele plus de 250 ms')
    ap.add_argument('--pdf',type=Path,help='PDF local reel, copie dans le repertoire de test')
    ap.add_argument('--output',type=Path,default=HERE/'resultats-fluidite.json')
    args=ap.parse_args()
    global CHROME
    if args.chrome: CHROME=str(args.chrome.resolve(strict=True))
    phases = viewer_phases(args.pak) if 'js_reraster' in args.variants else None
    fixture()
    filename='temoin.pdf'
    if args.pdf:
        import shutil
        shutil.copy2(args.pdf,WORK/'document-test.pdf'); filename='document-test.pdf'
    server=ThreadingHTTPServer(('127.0.0.1',0),functools.partial(QuietHandler,directory=str(WORK)))
    threading.Thread(target=server.serve_forever,daemon=True).start()
    url=f'http://127.0.0.1:{server.server_port}/{filename}'
    results=[]
    try:
        async with async_playwright() as pw:
            for repeat in range(args.repeat):
                for name in args.variants:
                    try: results.append(await asyncio.wait_for(run_variant(pw,name,url,repeat,args.trace,args.scenarios,phases),150))
                    except Exception as e:
                        results.append({'variant':name,'repeat':repeat,'error':str(e)})
                        print(json.dumps(results[-1]),flush=True)
                    args.output.write_text(json.dumps(results,indent=2),encoding='utf-8')
    finally: server.shutdown()
    print(f'Resultats : {args.output}',flush=True)
    if args.assert_no_freeze:
        failures=[]
        for result in results:
            if result.get('error'): failures.append(result['variant']+': erreur'); continue
            for m in result.get('measurements',[]):
                if m.get('error') or (m['scenario'] in ('ctrl_zoom_in','touch_pinch_in') and
                    (m.get('capture_content_gap_max_ms',0)>250 or m.get('content_changes_during_input',0)<4)) or (
                    m['scenario'] in ('scroll_down','touch_scroll','smooth_scroll') and m.get('content_changes_during_input',0)<4):
                    failures.append(result['variant']+': '+m['scenario'])
        if failures:
            print('ECHEC du test de fluidite : '+', '.join(failures),flush=True)
            raise SystemExit(1)
        print('Aucun gel detecte dans les scenarios executes.',flush=True)

if __name__=='__main__': asyncio.run(main())
