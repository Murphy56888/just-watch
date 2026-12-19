# 小红书分批抓取的状态管理。状态加密存在 state/xhs.enc（AES-256-GCM，密钥由环境变量 STATE_KEY 提供，base64）。
# 用法（都在仓库根目录运行）：
#   STATE_KEY=... python3 tools/xhs_state.py plan               # 输出本次要做的小批任务（JSON）
#   STATE_KEY=... python3 tools/xhs_state.py apply results.json # 合并本次抓取结果，重建 feed/video.enc、comedy.enc、learn.enc
#   STATE_KEY=... python3 tools/xhs_state.py ext ext.json       # 写入/更新站外集（YouTube / B站），然后重建 feed
#   STATE_KEY=... python3 tools/xhs_state.py show               # 打印状态摘要
import sys, os, json, re, base64, time, random, subprocess, datetime
from urllib.parse import unquote, quote
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SP = os.path.join(ROOT, 'state', 'xhs.enc')
TZ = datetime.timezone(datetime.timedelta(hours=8))
MAX_REQ = 10          # 每次运行最多的小红书请求数（主页 + 详情 + 搜索）
PROFILES_PER_RUN = 4
COMEDY_KW = ['喜人奇妙夜3']   # Comedy 频道按关键词搜切片（没有固定的切片号），每天搜一次
LEARN_KW = ['用Claude做了一个', 'Claude Code 做的', 'Claude 使用感受', 'ChatGPT 真实体验', '用ChatGPT做了', 'Muse 体验', 'AI 做了一个App', 'Claude 工作流']
LISTY = re.compile(r'\d+\s*(个|条|种|招|大|款)|技巧|提示词|指令|干货|必看|保姆级|教程|模板|合集|清单|收藏')
def lscore(heat, title):  # 清单/技巧类标题降到 30%，让真实体验和"我做了什么"排前面
    return heat * (0.3 if LISTY.search(title or '') else 1)


def now(): return datetime.datetime.now(TZ)
def today(): return now().strftime('%Y-%m-%d')
def key(): return base64.b64decode(os.environ['STATE_KEY'])


def load():
    if not os.path.exists(SP):
        return {'bloggers': [], 'items': {}, 'pending': {}, 'rejected': [], 'learn': {}, 'learn_kw': {}}
    e = json.load(open(SP))
    pt = AESGCM(key()).decrypt(base64.b64decode(e['iv']), base64.b64decode(e['ct']), None)
    return json.loads(pt)


def save(S):
    os.makedirs(os.path.dirname(SP), exist_ok=True)
    iv = os.urandom(12)
    ct = AESGCM(key()).encrypt(iv, json.dumps(S, ensure_ascii=False).encode(), None)
    json.dump({'iv': base64.b64encode(iv).decode(), 'ct': base64.b64encode(ct).decode()}, open(SP, 'w'))


def note_time(nid):
    try: return datetime.datetime.fromtimestamp(int(nid[:8], 16), TZ)
    except Exception: return None


def v_exp(v):
    m = re.search(r'[?&]t=([0-9a-f]{8})', v or '')
    return int(m.group(1), 16) if m else 0


def xhs_url(nid, tok, src):
    return f'https://www.xiaohongshu.com/explore/{nid}?xsec_token={quote(tok, safe="")}&xsec_source={src}'


# ---------------- plan ----------------
def dkey(it):
    a = it['src'].split(' · ')[0]
    return f"se:{a}|{it['se']}" if it.get('se') and it.get('ep') is not None else (it.get('_nid') and 'xhs:' + it['_nid'] or it['id'])


def plan():
    S = load(); t = today(); ts = time.time(); hour = now().hour
    DIS = set(S.get('disliked', []))
    jobs = {'max_requests': MAX_REQ, 'profiles': [], 'learn_keyword': None, 'details': [], 'pending_to_review': []}
    budget = MAX_REQ
    # 1) 博主主页：今天还没查过的，最久没查的优先
    def is_due(b):
        if b.get('skip') or b.get('last_check') == t: return False
        if not b.get('last_check'): return True
        days = (now().date() - datetime.date.fromisoformat(b['last_check'])).days
        active = b.get('last_new') and (now().date() - datetime.date.fromisoformat(b['last_new'])).days <= 14
        return days >= (1 if active else 3)
    due = [b for b in S['bloggers'] if is_due(b)]
    due.sort(key=lambda b: b.get('last_check') or '')
    for b in due[:PROFILES_PER_RUN]:
        jobs['profiles'].append({k: b[k] for k in ('uid', 'name', 'kind')})
    budget -= len(jobs['profiles'])
    # 2) AI学习 关键词：每次 1 个，下午 3 点前做完
    done_today = sum(1 for k in LEARN_KW if S['learn_kw'].get(k) == t)
    ck = [k for k in COMEDY_KW if S['learn_kw'].get(k) != t]
    if budget > 2 and ck:
        jobs['learn_keyword'] = ck[0]; budget -= 1
    elif hour < 22 and budget > 2 and done_today < 4:
        left = sorted([k for k in LEARN_KW if S['learn_kw'].get(k) != t], key=lambda k: S['learn_kw'].get(k, ''))
        if left:
            jobs['learn_keyword'] = left[0]; budget -= 1
    # 3) 待处理的新笔记（要判断是不是正片），列出来给 agent 先按标题筛
    pend = sorted(S['pending'].values(), key=lambda p: p['nid'], reverse=True)
    jobs['pending_to_review'] = [{'nid': p['nid'], 'title': p.get('title', ''), 'type': p.get('type'), 'blogger': p.get('name'), 'kind': p['kind'],
                                  'date': (note_time(p['nid']) or now()).strftime('%m-%d')} for p in pend]
    # 4) 详情：先新笔记，再快过期（36 小时内）的链接
    det = []
    for p in pend:
        if len(det) >= budget: break
        det.append({'nid': p['nid'], 'tok': p['tok'], 'src': p.get('xsrc', 'pc_user'), 'why': 'new', 'title': p.get('title', '')})
    exp = sorted([it for it in S['items'].values() if it.get('_tok') and it.get('v') and v_exp(it['v']) < ts + 36 * 3600 and dkey(it) not in DIS],
                 key=lambda it: v_exp(it['v']))
    for it in exp:
        if len(det) >= budget: break
        det.append({'nid': it['_nid'], 'tok': it['_tok'], 'src': it.get('_xsrc', 'pc_user'), 'why': 'refresh', 'title': it.get('t', '')})
    jobs['details'] = det
    W = "await new Promise(r=>setTimeout(r,5000+Math.random()*10000));"
    P = "const P=h=>{const m=h.match(/window\\.__INITIAL_STATE__=(\\{.*?\\})<\\/script>/s);if(!m)return null;return JSON.parse(m[1].replace(/:undefined/g,':null').replace(/new Map\\(\\[.*?\\]\\)/g,'{}').replace(/new Set\\(\\[.*?\\]\\)/g,'[]'))};"
    for j in jobs['profiles']:
        j['code'] = ("await (async()=>{" + W + P + f"const s=P(await (await fetch('/user/profile/{j['uid']}')).text());"
                     "if(!s)return 'STOP: 拿不到页面数据';return JSON.stringify({uid:'" + j['uid'] + "',notes:(s.user.notes||[]).flat().map(x=>{const c=x.noteCard||x;"
                     "return {noteId:c.noteId||x.id,tok:c.xsecToken||x.xsecToken,title:c.displayTitle||'',type:c.type,sticky:!!(c.interactInfo&&c.interactInfo.sticky)}})})})()")
    for j in jobs['details']:
        base = ("await (async()=>{" + W + P + f"const s=P(await (await fetch('/explore/{j['nid']}?xsec_token='+encodeURIComponent('{j['tok']}')+'&xsec_source={j['src']}')).text());"
                "if(!s)return 'STOP: 拿不到页面数据';const n=Object.values(s.note.noteDetailMap)[0].note;let v='';const st=n.video&&n.video.media&&n.video.media.stream;"
                "if(st)for(const k in st)for(const q of (st[k]||[]))if(!v&&q.masterUrl&&q.masterUrl.includes('.mp4?'))v=q.masterUrl.replace(/^http:/,'https:');"
                "const imgs=(n.imageList||[]).slice(0,9).map(i=>(i.urlDefault||'').replace(/^http:/,'https:'));")
        if j['why'] == 'refresh':
            j['code'] = base + f"return JSON.stringify({{nid:'{j['nid']}',ok:!!v,v,img:imgs[0]||'',liked:n.interactInfo.likedCount,collected:n.interactInfo.collectedCount}})}})()"
        else:
            j['code'] = base + (f"return JSON.stringify({{nid:'{j['nid']}',ok:true,title:n.title,desc:(n.desc||'').slice(0,1500),type:n.type,tags:(n.tagList||[]).map(t=>t.name),"
                                "liked:n.interactInfo.likedCount,collected:n.interactInfo.collectedCount,duration:n.video&&n.video.capa&&n.video.capa.duration,v,img:imgs[0]||'',imgs})})()")
    if jobs['learn_keyword']:
        jobs['learn_url'] = 'https://www.xiaohongshu.com/search_result?keyword=' + quote(jobs['learn_keyword'], safe='') + '&source=web_search_result_notes'
        jobs['learn_code'] = ("await new Promise(r=>setTimeout(r,4000));const f=window.__INITIAL_STATE__&&window.__INITIAL_STATE__.search.feeds;const a=f&&(f._rawValue||f._value||f)||[];"
                              "JSON.stringify({kw:" + json.dumps(jobs['learn_keyword'], ensure_ascii=False) + ",feeds:a.filter(x=>x.noteCard).map(x=>({id:x.id,tok:x.xsecToken,title:x.noteCard.displayTitle||'',"
                              "type:x.noteCard.type,liked:x.noteCard.interactInfo.likedCount,collected:x.noteCard.interactInfo.collectedCount,author:(x.noteCard.user||{}).nickname||''}))})")
    jobs['login_code'] = ("await new Promise(r=>setTimeout(r,3000));const u=window.__INITIAL_STATE__&&window.__INITIAL_STATE__.user.userInfo;const v=u&&(u._rawValue||u._value||u);"
                          "[v&&v.nickname,document.body.innerText.slice(0,300).replace(/\\s+/g,' ')]")
    jobs['nothing'] = not (jobs['profiles'] or jobs['learn_keyword'] or jobs['details'])
    jobs['stats'] = {'items': len(S['items']), 'pending': len(S['pending']), 'expiring_36h': len(exp),
                     'bloggers_left_today': len(due)}
    print(json.dumps(jobs, ensure_ascii=False, indent=1))


# ---------------- apply ----------------
def apply(path):
    S = load(); R = json.load(open(path, encoding='utf-8')); t = today()
    byuid = {b['uid']: b for b in S['bloggers']}
    known = set(S['items']) | set(S['pending']) | set(S['rejected'])
    for pr in R.get('profiles', []):
        b = byuid.get(pr['uid'])
        if not b: continue
        b['last_check'] = t
        has = any(it.get('_uid') == b['uid'] or it['src'].split(' · ')[0] == b['name'] for it in S['items'].values())
        for n in pr.get('notes', []):
            nid = n['noteId']
            if nid in known or n.get('sticky') or n.get('type') != 'video':
                continue
            nt = note_time(nid)
            if has and nt and (now() - nt).days > 30:   # 已经收录过的博主，30 天前的旧笔记不再逐条打开
                continue
            if not has and nt and (now() - nt).days > 14:   # 新加的博主只收最近两周，免得一下子刷屏
                continue
            S['pending'][nid] = {'nid': nid, 'tok': n['tok'], 'title': n.get('title', ''), 'type': n.get('type'), 'uid': b['uid'],
                                 'name': b['name'], 'kind': b['kind'], 'xsrc': 'pc_user'}
            known.add(nid)
    for lk in R.get('learn', []):
        S['learn_kw'][lk['kw']] = t
        if lk['kw'] in COMEDY_KW:
            # 只要 5 天内的视频、点赞+收藏≥200，每天最多新增 4 条，按热度挑
            room = 4 - sum(1 for q in S['pending'].values() if q.get('xkw') == lk['kw'])
            cands = []
            for f in lk.get('feeds', []):
                nid = f['id']; nt = note_time(nid)
                if nid in known or (f.get('type') and f['type'] != 'video') or not nt or (now() - nt).days > 5: continue
                heat = num(f.get('liked')) + num(f.get('collected'))
                if heat >= 200: cands.append((heat, f))
            for heat, f in sorted(cands, key=lambda x: -x[0])[:max(room, 0)]:
                S['pending'][f['id']] = {'nid': f['id'], 'tok': f['tok'], 'title': f.get('title', ''), 'type': 'video', 'name': lk['kw'],
                                         'kind': 'comedy', 'xsrc': 'pc_search', 'xkw': lk['kw'], 'author': f.get('author', '')}
                known.add(f['id'])
            continue
        for f in lk.get('feeds', []):
            nid = f['id']; heat = num(f.get('liked')) + num(f.get('collected'))
            nt = note_time(nid)
            if not nt or (now() - nt).days > 7: continue
            c = S['learn'].setdefault(nid, {'nid': nid})
            c.update({'tok': f['tok'], 'title': f.get('title', ''), 'heat': heat, 'author': f.get('author', '')})
    # 只在“还没处理过、4 天内发的”候选里挑热度前 6 名放进待处理
    # （以前是全部候选的前 12 名，名额被已收录/已淘汰的老帖占满，新帖永远轮不上）
    fresh = [c for c in S['learn'].values() if c['nid'] not in known and c.get('tok')
             and note_time(c['nid']) and (now() - note_time(c['nid'])).days <= 4]
    room = 6 - sum(1 for q in S['pending'].values() if q.get('kind') == 'learn')
    if fresh and room > 0:
        top = sorted(fresh, key=lambda c: -lscore(c.get('heat', 0), c.get('title', '')))[:room]
        for c in top:
            if True:
                S['pending'][c['nid']] = {'nid': c['nid'], 'tok': c['tok'], 'title': c['title'], 'type': 'learn', 'name': c['author'],
                                          'kind': 'learn', 'xsrc': 'pc_search'}
                known.add(c['nid'])
    for nid in R.get('reject', []):
        S['pending'].pop(nid, None)
        if nid not in S['rejected']: S['rejected'].append(nid)
    for d in R.get('details', []):
        nid = d['nid']
        if not d.get('ok'):
            continue
        if nid in S['items']:                       # 刷新
            it = S['items'][nid]
            for k_src, k_dst in (('v', 'v'), ('img', 'img'), ('liked', 'l'), ('collected', 'k')):
                if d.get(k_src): it[k_dst] = d[k_src]
            if d.get('imgs'): it['imgs'] = d['imgs']
            continue
        p = S['pending'].pop(nid, None)
        if not p: continue
        if not d.get('keep'):
            S['rejected'].append(nid); continue
        nt = note_time(nid) or now()
        it = {'id': d.get('id') or nid, 'c': d['c'], 'd': nt.strftime('%m-%d'), 'img': d.get('img', ''), 'h': '', 't': d.get('t') or d.get('title', ''),
              's': d.get('s', ''), 'src': d['src'], 'u': xhs_url(nid, p['tok'], p.get('xsrc', 'pc_user')), 'l': d.get('liked', ''), 'k': d.get('collected', ''),
              '_nid': nid, '_tok': p['tok'], '_xsrc': p.get('xsrc', 'pc_user'), '_uid': p.get('uid', '')}
        for k in ('v', 'se', 'ep', 'el', 'body', 'imgs'):
            if d.get(k) not in (None, '', []): it[k] = d[k]
        if dkey(it) in set(S.get('disliked', [])):
            S['rejected'].append(nid); continue
        if d['c'] == 'learn':
            it['_heat'] = num(d.get('liked')) + num(d.get('collected'))
        S['items'][nid] = it
        for b in S['bloggers']:
            if b['uid'] == p.get('uid'): b['last_new'] = t
    S['rejected'] = S['rejected'][-3000:]
    notify(S); save(S); build(S)


def dislike(path):
    # 文本里每行形如 "- 艺一《困兽之战》  [se:艺一|困兽之战]"，取方括号里的 key
    S = load(); keys = re.findall(r'\[((?:se:|xhs:)[^\]]+)\]', open(path, encoding='utf-8').read())
    S.setdefault('disliked', [])
    for k in keys:
        if k not in S['disliked']: S['disliked'].append(k)
    print('disliked', S['disliked']); save(S); build(S)


def ext(path):
    S = load()
    for it in json.load(open(path, encoding='utf-8')):
        it = dict(it); it['yt'] = 1; it['c'] = 'video'
        S['items'][it['id']] = it
    notify(S); save(S); build(S)


def num(s):
    s = str(s or '0').replace('+', '')
    try:
        return int(float(s[:-1]) * 10000) if s.endswith('万') else int(float(s))
    except Exception:
        return 0


def clean(it):
    return {k: v for k, v in it.items() if not k.startswith('_')}


def build(S):
    gen = now().strftime('%Y-%m-%dT%H:%M+08:00'); ts = now()
    DIS = set(S.get('disliked', []))
    items = [it for it in S['items'].values() if dkey(it) not in DIS]
    for it in items:
        nt = note_time(it.get('_nid', '')) if it.get('_nid') else None
        if nt is None:
            try: nt = datetime.datetime.strptime(f"{ts.year}-{it['d']}", '%Y-%m-%d').replace(tzinfo=TZ)
            except Exception: nt = ts
            if nt > ts + datetime.timedelta(days=2): nt = nt.replace(year=ts.year - 1)
        it['_dt'] = nt.timestamp()
        it.pop('n', None)
        if (ts - nt).days < 2: it['n'] = 1
    bl = {b['name']: b for b in S['bloggers']}
    author = lambda it: it['src'].split(' · ')[0]
    # ---- video ----
    vids = [it for it in items if it['c'] == 'video']
    out, chips = [], []
    series = {}
    singles = {}
    for it in vids:
        if it.get('se') and it.get('ep') is not None:
            series.setdefault((author(it), it['se']), []).append(it)
        else:
            singles.setdefault(author(it), []).append(it)
    for (a, se), L in series.items():
        b = bl.get(a, {})
        L.sort(key=lambda x: (x['ep'], x['_dt']))
        if b.get('limit'):                      # 单元剧（美妖姐姐）只要最近 N 集，按时间重新编号
            L = sorted(L, key=lambda x: x['_dt'])[-b['limit']:]
            for i, x in enumerate(L): x['ep'] = i + 1
        for i, x in enumerate(L):
            x.pop('bk', None)
            if i < len(L) - 6: x['bk'] = 1
        out += L
        last = max(L, key=lambda x: x['_dt'])
        chips.append(f"{a}《{se}》{int(last['d'][:2])}/{int(last['d'][3:])}")
    for a, L in singles.items():
        L = sorted(L, key=lambda x: -x['_dt'])[:6]
        out += L
        chips.append(f"{a}《{L[0]['t'][:10]}》{int(L[0]['d'][:2])}/{int(L[0]['d'][3:])}")
    write('video', gen, chips, out)
    # ---- comedy ----
    com = {}
    for it in items:
        if it['c'] == 'comedy': com.setdefault(author(it), []).append(it)
    cout = []
    for a, L in com.items(): cout += sorted(L, key=lambda x: -x['_dt'])[:6]
    write('comedy', gen, ['喜人奇妙夜3', '俊俊大俊俊', '71脱口秀', '71脱口秀（普通话）', '脱口秀现场', '付航脱口秀', '三个火呛手', '林简七', '脱口秀小荟'], cout)
    # ---- learn：最近 7 天，热度前 10 ----
    L = [it for it in items if it['c'] == 'learn' and (ts.timestamp() - it['_dt']) < 7.5 * 86400]
    L.sort(key=lambda x: -lscore(x.get('_heat') or num(x.get('l')) + num(x.get('k')), x.get('t', '')))
    write('learn', gen, ['GPT', 'Claude', 'Muse', '近 7 天 · 按点赞+收藏排序'], L[:10])
    # 太老的 learn 条目从状态里删掉
    for nid in [k for k, it in S['items'].items() if it['c'] == 'learn' and (ts.timestamp() - it['_dt']) > 8 * 86400]:
        S['items'].pop(nid)
    for it in S['items'].values(): it.pop('_dt', None)
    save(S)


    # 给 app 后台通知用的明文集数表（只有剧名和集数）：key \t 最新集数 \t 剧名
    try:
        M = max_eps(S)
        lines = []
        for k, ep in sorted(M.items()):
            se = k[3:].split('|', 1)[1]
            lines.append(f"{k}\t{int(ep) if float(ep).is_integer() else ep}\t{se}")
        open(os.path.join(ROOT, 'feed', 'eps.txt'), 'w', encoding='utf-8').write('\n'.join(lines) + '\n')
    except Exception as e:
        print('eps.txt 失败', e)

def stable_v(u):
    """小红书视频的签名链接几天就过期；备用 CDN 的无签名地址长期有效（2026-12-19 实测）。"""
    m = re.match(r'https?://sns-[\w-]+\.xhscdn\.com/(stream/[^?]+\.mp4)', u or '')
    return f'https://sns-bak-v1.xhscdn.com/{m.group(1)}' if m else u


def stable_img(u):
    """sns-webpic 带时间戳签名的封面也会过期，换成 sns-img 的长期地址。"""
    m = re.match(r'https?://sns-webpic[\w-]*\.xhscdn\.com/\d{12}/[0-9a-f]{32}/([^!?]+)', u or '')
    return f'https://sns-img-qc.xhscdn.com/{m.group(1)}?imageView2/2/w/540/format/jpg' if m else u


def write(name, gen, chips, items):
    if not items:
        print('skip', name, '(empty)'); return
    items = [clean(x) for x in items]
    for x in items:
        if x.get('v'): x['v'] = stable_v(x['v'])
        if x.get('img'): x['img'] = stable_img(x['img'])
    doc = {'generated': gen, 'chips': chips, 'items': items}
    tmp = f'/tmp/{name}.json'
    json.dump(doc, open(tmp, 'w'), ensure_ascii=False)
    subprocess.run([sys.executable, os.path.join(ROOT, 'tools', 'seal.py'), tmp, os.path.join(ROOT, 'feed', f'{name}.enc')], check=True)
    os.makedirs(os.path.join(ROOT, 'feed', 'hist'), exist_ok=True)
    import shutil
    shutil.copy(os.path.join(ROOT, 'feed', f'{name}.enc'), os.path.join(ROOT, 'feed', 'hist', f'{name}-{today()}.enc'))


# ---------------- 追剧：名单同步 + 钉钉更新提醒 ----------------
# 钉钉机器人的地址和加签密钥不放仓库（仓库是公开的），由定时任务通过环境变量 DING_WEBHOOK / DING_SECRET 传入。


def follow(path):
    # path: ntfy 轮询结果（每行一条 JSON），取 t 最新的一条消息里的完整名单
    best = None
    for line in open(path, encoding='utf-8').read().splitlines():
        line = line.strip()
        if not line: continue
        try:
            m = json.loads(line)
            body = json.loads(m['message']) if 'message' in m else m
            if 'f' in body and (best is None or body.get('t', 0) > best.get('t', 0)): best = body
        except Exception:
            continue
    S = load()
    if best and best.get('t', 0) > S.get('follow_ts', 0):
        S['follow'] = [k for k in best['f'] if isinstance(k, str) and k.startswith('se:')]
        S['follow_ts'] = best['t']
        print('追剧名单已更新：', S['follow'])
    else:
        print('追剧名单无变化：', S.get('follow', []))
    notify(S); save(S)


def max_eps(S):
    DIS = set(S.get('disliked', [])); M = {}
    for it in S['items'].values():
        if it.get('se') and isinstance(it.get('ep'), (int, float)) and dkey(it) not in DIS:
            k = dkey(it); M[k] = max(M.get(k, 0), it['ep'])
    return M


def ding(text):
    import hmac, hashlib, urllib.parse, urllib.request, time
    hook, sec = os.environ.get('DING_WEBHOOK'), os.environ.get('DING_SECRET')
    if not hook or not sec: return '未设置 DING_WEBHOOK / DING_SECRET，跳过'
    ts = str(round(time.time() * 1000))
    sign = urllib.parse.quote_plus(base64.b64encode(hmac.new(sec.encode(), f"{ts}\n{sec}".encode(), hashlib.sha256).digest()))
    payload = {"msgtype": "markdown", "markdown": {"title": "追剧更新", "text": text}}
    req = urllib.request.Request(f"{hook}&timestamp={ts}&sign={sign}", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=15).read().decode()


def notify(S):
    """追的剧集数变大了就发钉钉；刚追的剧只记下当前集数，不发。没发出去的下次再发。"""
    if os.environ.get('DING_ENABLE') != '1': return   # Murphy 2026-12-09：先不用钉钉提醒，改由 app 后台发系统通知
    M = max_eps(S); N = S.setdefault('notified', {}); lines = []; upd = {}
    for k in S.get('follow', []):
        cur = M.get(k)
        if cur is None: continue
        if k not in N:
            N[k] = cur; continue
        if cur > N[k]:
            a, se = k[3:].split('|', 1)
            ep = int(cur) if float(cur).is_integer() else cur
            lines.append(f"- 《{se}》更新到第 {ep} 集（{a}）"); upd[k] = cur
    if lines:
        text = "#### 📺 追剧更新\n" + "\n".join(lines) + "\n\n打开「只看」→ AIGC 就能看"
        try:
            r = ding(text); print('钉钉：', r)
            if '"errcode":0' in r.replace(' ', ''): N.update(upd)
        except Exception as e:
            print('钉钉发送失败：', e)


def series():
    S = load(); out = {}
    for it in S['items'].values():
        if it['c'] == 'video' and it.get('se') and it.get('ep') is not None:
            k = it['src'].split(' · ')[0] + '《' + it['se'] + '》'
            o = out.setdefault(k, {'max_ep': 0, 'eps': 0, 'external': []})
            o['eps'] += 1; o['max_ep'] = max(o['max_ep'], it['ep'])
            if it.get('yt'): o['external'].append(it['id'])
    print(json.dumps(out, ensure_ascii=False, indent=1))


def show():
    S = load()
    from collections import Counter
    print('items', len(S['items']), Counter(it['c'] for it in S['items'].values()))
    print('pending', len(S['pending']), [p['title'][:15] for p in S['pending'].values()][:20])
    print('bloggers', [(b['name'], b.get('last_check')) for b in S['bloggers']])
    exp = sorted(v_exp(it.get('v')) for it in S['items'].values() if it.get('_tok') and it.get('v'))
    if exp: print('earliest link expiry', datetime.datetime.fromtimestamp(exp[0], TZ))


if __name__ == '__main__':
    cmd = sys.argv[1]
    {'plan': plan, 'show': show, 'series': series}.get(cmd, lambda: None)() if cmd in ('plan', 'show', 'series') else {'apply': apply, 'ext': ext, 'dislike': dislike, 'follow': follow}[cmd](sys.argv[2])
