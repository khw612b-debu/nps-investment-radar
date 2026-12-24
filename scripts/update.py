"""NPS 투자레이더 자동 갱신.
  python scripts/update.py            새 자료를 확인하고, 있으면 저장한 뒤 화면을 다시 만든다
  python scripts/update.py --render   저장된 자료로 화면만 다시 만든다
환경 변수 SEC_CONTACT: SEC가 요구하는 연락처 이메일. 없으면 미국 종목 확인은 건너뛴다.
"""
import csv, datetime as dt, html, io, json, os, re, statistics, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA, F13, KR, KRY = ROOT / 'data', ROOT / 'data' / '13f', ROOT / 'data' / 'kr', ROOT / 'data' / 'kr_year'
CIK = '1608046'
NPS = 'https://fund.nps.or.kr'
FUND_URL = NPS + '/oprtprcn/ivsmprcn/getOHED0016M0.do'
KR_URL = NPS + '/oprtprcn/ivsmprcn/getOHED0003M0.do'
BOARD_URL = NPS + '/impa/edwmpblnt/getOHEF0001M0.do?cat=QUA'
MEET_URL = NPS + '/impa/edwmpblnt/getOHEF0011M0.do?menuId=MN24000637'
AGENT = 'Mozilla/5.0 (compatible; NPS-Radar)'
QUARTERS = 8
ASSETS = ['국내주식', '국내채권', '해외주식', '해외채권', '대체투자', '단기자금']
esc = html.escape


def load(name, default=None):
    p = DATA / name
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else default


def save(name, obj):
    (DATA / name).write_text(json.dumps(obj, ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')


def get(url, agent, form=None):
    data = urllib.parse.urlencode(form).encode() if form else None
    req = urllib.request.Request(url, data=data, headers={'User-Agent': agent})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read()
        get.name = urllib.parse.unquote(r.headers.get('Content-Disposition') or '')
        return body


# ---------- 자료 받기 ----------
def parse_13f(xml):
    """같은 종목코드는 합치고 옵션(PUT/CALL)은 뺀다."""
    rows = {}
    for e in ET.fromstring(xml).iter():
        if e.tag.split('}')[-1] != 'infoTable':
            continue
        v = {x.tag.split('}')[-1]: (x.text or '').strip() for x in e.iter()}
        if v.get('putCall') or v.get('sshPrnamtType') != 'SH':
            continue
        r = rows.setdefault(v['cusip'].upper(), [v['nameOfIssuer'], 0, 0])
        r[1] += int(float(v['value'])); r[2] += int(float(v['sshPrnamt']))
    return rows


def fetch_13f(contact):
    """새 분기 신고서를 받는다. 새로 받은 분기 목록을 돌려준다."""
    agent = f'NPS-Radar {contact}'
    f = json.loads(get(f'https://data.sec.gov/submissions/CIK{CIK.zfill(10)}.json', agent))['filings']['recent']
    meta, added = load('filings.json', {}), []
    want = sorted({p for form, p in zip(f['form'], f['reportDate']) if form == '13F-HR'})[-QUARTERS:]  # 추이용으로 지난 분기도 채운다
    for form, acc, period, filed in zip(f['form'], f['accessionNumber'], f['reportDate'], f['filingDate']):
        if form != '13F-HR' or period not in want or period in meta:
            continue
        base = f'https://www.sec.gov/Archives/edgar/data/{CIK}/{acc.replace("-", "")}/'
        time.sleep(0.5)
        names = [i['name'] for i in json.loads(get(base + 'index.json', agent))['directory']['item']]
        xml = [n for n in names if n.lower().endswith('.xml') and n != 'primary_doc.xml']
        if len(xml) != 1:
            raise RuntimeError(f'{period} 신고서의 보유 목록 파일을 찾지 못했습니다: {names}')
        time.sleep(0.5)
        rows = parse_13f(get(base + xml[0], agent))
        if len(rows) < 100:
            raise RuntimeError(f'{period} 신고서에서 {len(rows)}종목만 읽혔습니다')
        write_13f(period, rows)
        meta[period] = {'filed': filed, 'url': f'{base}xslForm13F_X02/{xml[0]}'}
        added.append(period)
    if added:
        save('filings.json', dict(sorted(meta.items())))
    return added


def write_13f(period, rows):
    with open(F13 / f'{period}.csv', 'w', encoding='utf-8', newline='') as fp:
        w = csv.writer(fp, lineterminator='\n')
        w.writerow(['cusip', 'name', 'value', 'shares'])
        w.writerows([c, *r] for c, r in sorted(rows.items()))


def read_13f(period):
    with open(F13 / f'{period}.csv', encoding='utf-8', newline='') as fp:
        return {r['cusip']: [r['name'], int(r['value']), int(r['shares'])] for r in csv.DictReader(fp)}


def parse_fund(text):
    y, m = re.search(r'(20\d\d)년\s*(\d+)월\s*말 기준', text).groups()
    row = re.search(rf'<td>\s*{y}\s*</td>' + r'\s*<td>\s*([\d,]+)\s*</td>' * 6, text)
    if not row:
        raise RuntimeError('국민연금 자산 표를 읽지 못했습니다. 홈페이지 구조가 바뀐 것 같습니다')
    v = [int(x.replace(',', '')) for x in row.groups()]
    if not 500_000 < sum(v) < 10_000_000:
        raise RuntimeError(f'국민연금 자산 합계가 이상합니다: {sum(v)}')
    whole = re.search(r'전체자산.{0,300}?([\d,]+\.\d)\s*(?:<[^>]*>\s*)*조\s*원', text, re.S)
    whole = round(float(whole.group(1).replace(',', '')) * 1000) if whole else 0
    if not .97 < sum(v) / (whole or 1) < 1.001:
        raise RuntimeError(f'국민연금 전체 자산을 읽지 못했습니다: {whole}')
    return f'{y}-{int(m):02d}', {**dict(zip(ASSETS, v)), '전체': whole}


def fetch_fund():
    month, v = parse_fund(get(FUND_URL, AGENT).decode('utf-8'))
    fund = load('fund.json', {})
    if month in fund and all(fund[month].get(k) == n for k, n in v.items()):
        return None
    if fund and month < max(fund):
        return None
    fund[month] = v
    save('fund.json', dict(sorted(fund.items())))
    return month


def parse_kr(pdf):
    """대량보유 보고 PDF. 한 종목이 여러 번 보고했으면 마지막 것만 남긴다. {종목코드: [이름, 기준일, 지분율]}"""
    from pypdf import PdfReader
    text = '\n'.join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)
    rows = re.findall(r'^\s*(\d+)\s+([0-9A-Z]{6})\s+(.+?)\s+(20\d\d-\d\d-\d\d)\s+(\d+(?:\.\d+)?)\s*$', text, re.M)
    if len(rows) < 30 or [int(r[0]) for r in rows] != list(range(1, len(rows) + 1)):
        raise RuntimeError(f'대량보유 표를 빠짐없이 읽지 못했습니다({len(rows)}줄). 파일 양식이 바뀐 것 같습니다')
    return {c: [n, d, float(p)] for _, c, n, d, p in sorted(rows, key=lambda r: r[3])}


def write_kr(period, rows):
    KR.mkdir(exist_ok=True)
    with open(KR / f'{period}.csv', 'w', encoding='utf-8', newline='') as fp:
        w = csv.writer(fp, lineterminator='\n')
        w.writerow(['code', 'name', 'date', 'stake'])
        w.writerows([c, *r] for c, r in sorted(rows.items()))


def read_kr(period):
    with open(KR / f'{period}.csv', encoding='utf-8', newline='') as fp:
        return {r['code']: [r['name'], r['date'], float(r['stake'])] for r in csv.DictReader(fp)}


def kr_periods():
    return sorted(p.stem for p in KR.glob('*.csv'))


def fetch_kr(since=None):
    """기금공시 게시판에서 새 분기의 '주식 대량보유 내역'을 받는다."""
    have = since or max(kr_periods())
    posts = {}
    for page in range(1, 25):
        t = get(f'{BOARD_URL}&pageIndex={page}', AGENT).decode('utf-8')
        found = re.findall(r"fnc_goBbsDetail\('?(\w+)'?\)[^>]*>\s*[^<]*대량보유[^<]*?(20\d\d)\.\s*(\d)\s*분기", t)
        for sn, y, q in found:
            posts[f'{y}-{int(q) * 3:02d}'] = sn
        if posts and min(posts) <= have:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError('기금공시 게시판에서 주식 대량보유 내역을 찾지 못했습니다')
    new = sorted(p for p in posts if p > have)
    for p in new:
        t = get(NPS + '/impa/edwmpblnt/getOHEF0006M0.do', AGENT, {'tmpltdataSn': posts[p], 'cat': 'QUA', 'pageIndex': 1}).decode('utf-8')
        f = re.search(r"fncAtchFileDownload\('(\w+)',\s*'(\d+)'\)", t)
        if not f:
            raise RuntimeError(f'{p} 대량보유 내역의 첨부파일을 찾지 못했습니다')
        write_kr(p, parse_kr(get(f'{NPS}/fileDown.do?atchFileId={f[1]}&atchFileSn={f[2]}', AGENT)))
        time.sleep(0.5)
    return new


def fetch_kr_year():
    """해마다 3분기에 나오는 국내주식 종목별 투자 현황(연말 기준)을 받는다."""
    t = get(KR_URL, AGENT).decode('utf-8')
    f = {int(y): h for h, y in re.findall(r'href="(/fileDown\.do\?[^"]+)"[^>]*>\s*(20\d\d)\s*</a>', t)}
    if not f:
        raise RuntimeError('국내주식 종목별 파일을 찾지 못했습니다')
    KRY.mkdir(exist_ok=True)
    new = [y for y in sorted(f)[-5:] if not (KRY / f'{y}.csv').exists()]
    from openpyxl import load_workbook
    for y in new:
        ws = load_workbook(io.BytesIO(get(NPS + html.unescape(f[y]), AGENT)), data_only=True).worksheets[0]
        # 해마다 표기가 다르다: 0.0753, '7.28%', 제목이 '지분율(%)'이고 8.52
        num = lambda x: float(x.strip().rstrip('%')) / 100 if isinstance(x, str) else x or 0
        body = list(ws.iter_rows(values_only=True))
        unit = 100 if any(r[4] and '지분율(%)' in str(r[4]).replace(' ', '') for r in body[:12]) else 1
        rows = [(r[1], r[2], num(r[3]), num(r[4]) / (1 if isinstance(r[4], str) else unit)) for r in body if isinstance(r[0], int) and r[1]]
        if len(rows) < 300 or not .95 < sum(r[2] or 0 for r in rows) < 1.01 or len({r[0] for r in rows}) != len(rows) or not .05 < max(r[3] for r in rows) < .3:
            raise RuntimeError(f'국내주식 종목별 파일을 제대로 읽지 못했습니다({len(rows)}종목)')
        with open(KRY / f'{y}.csv', 'w', encoding='utf-8', newline='') as fp:
            w = csv.writer(fp, lineterminator='\n')
            w.writerow(['name', 'eok', 'weight', 'stake'])
            w.writerows([n.strip(), round(v or 0, 1), round((g or 0) * 100, 3), round((s or 0) * 100, 2)] for n, v, g, s in sorted(rows, key=lambda r: -(r[1] or 0)))
        time.sleep(0.5)
    return new


def read_kr_year(y):
    with open(KRY / f'{y}.csv', encoding='utf-8', newline='') as fp:
        return [[r['name'], float(r['eok']), float(r['weight']), float(r['stake'])] for r in csv.DictReader(fp)]


def parse_target(pdf):
    """기금운용현황 보고서의 '기금운용계획상 'YY년말 비중' 칸을 읽는다. (연도, {자산: 비중})"""
    from pypdf import PdfReader
    money, pct = r'\d{1,3}(?:,\d{3})*', r'\d{1,2}\.\d'
    for page in PdfReader(io.BytesIO(pdf)).pages:
        t = re.sub(r'\s+', '', page.extract_text())
        y = re.search(r"기금운용계획상\D{0,2}(\d\d)년말비중", t)
        if not y:
            continue
        out, t = {}, t[y.end():]
        for name, label in (('국내주식', '국내주식'), ('해외주식', '해외주식'), ('국내채권', '국내채권'), ('해외채권', '해외채권'), ('대체투자', '대체투자')):
            r = re.search(rf'{label}(?:\d\))?({money})({pct})({money})({pct})[△▲−–-]?{money}[△▲−–-]?((?:{pct}|0)+?)(?=[가-힣])', t)
            if not r:
                raise RuntimeError(f'목표 비중 표에서 {name} 줄을 읽지 못했습니다')
            move = abs(float(r[4]) - float(r[2]))  # 숫자가 붙어 나와서 증감 값으로 나눌 자리를 찾는다
            fit = [m[2] for m in (re.fullmatch(rf'(\d{{{n}}}\.\d)({pct})', r[5]) for n in (1, 2)) if m and abs(float(m[1]) - move) < .11]
            if len(fit) != 1:
                raise RuntimeError(f'목표 비중 표에서 {name} 숫자를 나누지 못했습니다: {r[5]}')
            out[name] = float(fit[0])
        if abs(sum(out.values()) - 100) > .15:
            raise RuntimeError(f'목표 비중 합계가 100%가 아닙니다: {out}')
        return 2000 + int(y[1]), out
    raise RuntimeError('기금운용현황 보고서에서 목표 비중 표를 찾지 못했습니다')


def fetch_target():
    """기금운용위원회 회의자료가 새로 올라오면 그 안의 기금운용현황 보고서에서 목표 비중을 읽는다."""
    tg = load('targets.json')
    t = re.sub(r'<!--.*?-->', '', get(MEET_URL, AGENT).decode('utf-8'), flags=re.S)
    posts = [(m[1], m[2]) for tr in re.findall(r'<tr.*?</tr>', t, re.S) if '회의자료' in tr for m in [re.search(r"fnc_goBbsDetail\('(\w+)',\s*'(\w+)'\)", tr)] if m]
    if not posts:
        raise RuntimeError('기금운용위원회 회의자료 목록을 읽지 못했습니다')
    changed = []
    for sn, board in sorted(p for p in posts if p[0] > tg['checked']):
        d = get(NPS + '/impa/edwmpblnt/getOHEF0012M0.do', AGENT, {'pstId': sn, 'hmpgBbsCd': board, 'pageIndex': 1}).decode('utf-8')
        files = list(dict.fromkeys(re.findall(r"ncAtchFileDownload\('(\w+)',\s*'(\d+)'\)", d)))
        if not files:
            raise RuntimeError('기금운용위원회 회의자료의 첨부파일을 찾지 못했습니다')
        for a, b in files:
            time.sleep(0.5)
            pdf = get(f'{NPS}/fileDown.do?atchFileId={a}&atchFileSn={b}', AGENT)
            if '기금운용현황' in get.name.replace(' ', ''):
                y, w = parse_target(pdf)
                if tg['years'].get(str(y)) != w:
                    tg['years'][str(y)] = w; changed.append(y)
        tg['checked'] = sn
    if tg != load('targets.json'):
        save('targets.json', tg)
    return sorted(set(changed))


# ---------- 분기 비교 ----------
def kr_changes():
    """마지막 분기에 보고한 종목마다 그 전 분기까지의 마지막 보고와 비교한다. [(이름, 변화, 지금 지분율, 이전 지분율)]"""
    ps, last = kr_periods(), {}
    for p in ps[:-1]:
        last.update(read_kr(p))
    return [(kr_name(n), round(s - last[c][2], 2), s, last[c][2]) for c, (n, _, s) in read_kr(ps[-1]).items() if c in last]


def kr_name(n):
    n = re.sub(r'\(주\)|㈜|\s+', ' ', n).strip()
    for a, b in (('에이치디씨', 'HDC'), ('에이치디', 'HD'), ('지에스', 'GS'), ('에스케이', 'SK'), ('엘지', 'LG'), ('씨제이', 'CJ'), ('디엘', 'DL'),
                 ('엘엑스', 'LX'), ('비지에프', 'BGF'), ('오씨아이', 'OCI'), ('케이씨씨', 'KCC'), ('엔에이치엔', 'NHN'), ('디엔', 'DN')):
        if n.startswith(a):
            return b + n[len(a):]
    return {'현대해상화재보험': '현대해상'}.get(n, n)


def key(name):
    n = re.sub(r'\b(NEW|DEL|INC|CORP|CORPORATION|CO|LTD|PLC|HOLDINGS?|HLDGS|THE|COM)\b|[^A-Z0-9 ]', ' ', name.upper())
    return n.replace(' ', '')


def split_ratio(r, p):
    """주식 수 배수 r과 주가 배수 p로 분할 배수를 추정한다. 분할이 아니면 0"""
    if .53 < r < 1.9 or (p >= .75 if r > 1 else p <= 1.33):  # 분할이면 주가가 반대로 움직인다
        return 0
    ks = [k if r > 1 else 1 / k for k in (2, 3, 4, 5, 8, 10, 15, 20, 25, 30, 50)]
    k = min(ks, key=lambda x: abs(r / x - 1))
    off, fit = abs(r / k - 1), p * k  # fit: 분할을 뺀 주가 변화
    big = max(k, 1 / k) >= 4  # 큰 배수는 우연히 나오기 어려워 매매가 조금 섞여도 분할로 본다
    if (off < .02 and .4 < fit < 2.5) or (off < .06 and .85 < fit < 1.18) or (big and off < .06 and .4 < fit < 2.5) or (big and off < .25 and .6 < fit < 1.6):
        return k
    return 0


def compare(cur, old, period):
    """[{c,n,v,s,v0,s0,f,o,k}] f: s=분할 추정, c=종목코드 변경, m=합병 등으로 비교 불가. o=지난 분기 종목코드, k=분할 배수"""
    was = {}
    old, over = dict(old), load('overrides.json', {}).get(period, {})
    new = [c for c in cur if c not in old]
    gone = {key(old[c][0]): c for c in old if c not in cur}
    flag = {}
    for c in new:
        o = gone.get(key(cur[c][0]))
        if o and o in old and .5 < cur[c][2] / old[o][2] < 2:
            old[c] = old.pop(o); flag[c] = 'c'; was[c] = o
    for c, v in over.items():
        flag[c] = v['f']
        for o in v.get('absorbs', []):
            if o in old:
                p = old.pop(o); q = old.setdefault(c, [p[0], 0, 0]); q[1] += p[1]
    out, doubts = [], []
    for c in {**cur, **old}:
        n, v, s = cur.get(c, (old.get(c, [''])[0], 0, 0))
        _, v0, s0 = old.get(c, ('', 0, 0))
        f, split = flag.get(c, ''), 1
        if s and s0 and f != 'm':
            r, p = s / s0, (v / s) / (v0 / s0)
            k = split_ratio(r, p)
            if k:
                s0, f, split = round(s0 * k), 's', k
            elif not .1 < p < 10 or (r >= 1.9 and p < .6) or (r <= .53 and p > 1.7):
                # 주식 수와 주가가 함께 크게 어긋난 경우. 신고서에 주식 수가 잘못 적힌 때도 있다
                if not .1 < p < 10 or max(v, v0) >= 5e7:
                    f = 'm'
                if max(v, v0) >= 5e7:
                    doubts.append(f'{n}: 주식 수가 {r:.2f}배, 주가가 {p:.2f}배로 바뀌었습니다. 분할과 매매가 섞였는지 확인해 주세요')
        out.append(dict(c=c, n=n, v=v, s=s, v0=v0, s0=0 if f == 'm' else s0, f=f, o=was.get(c, c), k=split))
    out.sort(key=lambda x: (-x['v'], -x['v0'], x['c']))
    t, t0 = sum(x['v'] for x in out), sum(x['v0'] for x in out)
    if abs(t / t0 - 1) > .3:
        doubts.append(f'미국 주식 총액이 {t / t0 - 1:+.0%} 바뀌었습니다')
    if abs(len(cur) / len(old) - 1) > .15:
        doubts.append(f'종목 수가 {len(old)}개에서 {len(cur)}개로 바뀌었습니다')
    return out, doubts


def us_history(ps):
    """종목마다 분기별 주식 수를 지금 기준(분할 반영)으로 맞춘다. 합병 전처럼 비교할 수 없으면 None"""
    data = {p: read_13f(p) for p in ps}
    steps = [{x['c']: x for x in compare(data[b], data[a], b)[0]} for a, b in zip(ps, ps[1:])]
    out = {}
    for c0 in {**data[ps[-1]], **data[ps[-2]]}:
        c, k, h = c0, 1, [data[ps[-1]].get(c0, ('', 0, 0))[2]]
        for p, step in zip(ps[-2::-1], steps[::-1]):
            x = step.get(c)
            if h[0] is None or (x and x['f'] == 'm'):
                h.insert(0, None); continue
            if x:
                c, k = x['o'], k * x['k']
            h.insert(0, round(data[p].get(c, ('', 0, 0))[2] * k))
        out[c0] = h
    return out


def streak(h, ok):
    """최근 값부터 거꾸로, 앞 값과 비교해 ok(앞 값, 값)이 이어진 횟수"""
    n = 0
    for i in range(len(h) - 1, 0, -1):
        if not h[i - 1] or not h[i] or not ok(h[i - 1], h[i]):
            break
        n += 1
    return n


def steady_us(hist, value, name, sign):
    """3분기 이상 이어서 주식 수를 1% 넘게 늘리거나 줄인 5천만 달러 이상 종목. [(이름, 횟수, 처음, 지금, 평가액)]"""
    out = []
    for c, h in hist.items():
        n = streak(h, lambda a, b: (b / a - 1) * sign > .01)
        if n >= 3 and value.get(c, 0) >= 5e7:
            out.append((name[c], n, h[-n - 1], h[-1], value[c]))
    return sorted(out, key=lambda x: (-x[1], -x[4]))


def steady_kr(years, hold, sign):
    """3년 이상 이어서 연말 지분율이 0.1%p 이상 늘거나 준 1천억 원 이상 종목"""
    out = []
    for name, eok, _, now in hold:
        h = [y.get(name) for y in years]
        n = streak(h, lambda a, b: round((b - a) * sign, 2) >= .1)
        if n >= 3 and eok >= 1000:
            out.append((name, n, h[-n - 1], now, eok))
    return sorted(out, key=lambda x: (-x[1], -x[4]))


def growth(rows):
    return {x['c']: (x['s'] / x['s0'] - 1) * 100 for x in rows if x['s'] and x['s0']}


# ---------- 화면 만들기 ----------
SMALL = set('AT&T PG&E S&P MSCI PLC NV SA ADR US CSX CVS CF CDW CME CMS EQT EOG F5 HCA HP IBM KKR KLA LPL NRG NVR ON PNC PPG PPL PTC RTX SBA TE TJX WEC WP XP XPO NXP GE JBS CRH ETF SLB FTAI CNH DTE CBRE CBOE II'.split())


def title(n):
    n = re.sub(r' (NEW|DEL|\(THE\))$', '', n)
    return ' '.join(w if w in SMALL else w.capitalize() for w in n.split())


def quarter(period):
    return f'{period[:4]}년 {int(period[5:7]) // 3}분기'


def day(d):
    return f'{int(d[5:7])}월 {int(d[8:10])}일'


def sgn(v, d=1, unit='%'):
    return ('+' if v > 0 else '−' if v < 0 else '') + f'{abs(v):.{d}f}{unit}'


def fill(text, **kw):
    for k, v in kw.items():
        text = text.replace(f'[[{k}]]', str(v))
    left = re.findall(r'\[\[\w+\]\]', text)
    if left:
        raise RuntimeError(f'채우지 못한 자리: {left}')
    return text


def items(lst):
    if not lst:
        return '<p class="note">이번 분기에는 없습니다.</p>'
    return '<ul>' + ''.join(f'<li><span>{esc(a)}{f"<small>{esc(n)}</small>" if n else ""}</span><span class="{c}">{b}</span></li>' for a, b, c, n in lst) + '</ul>'


def bars(lst, unit):
    m = max(abs(v) for _, v in lst)
    return '<div class="bars">' + ''.join(
        f'<div class="r"><span>{esc(n)}</span><i><b class="{"p" if v > 0 else "n"}" style="width:{max(abs(v) / m * 50, .6):.1f}%"></b></i><em>{sgn(v, 1, unit)}</em></div>'
        for n, v in lst) + '</div>'


def render():
    names, meta, fund, tg = (load(f'{n}.json') for n in ('names', 'filings', 'fund', 'targets'))
    y1 = max(int(p.stem) for p in KRY.glob('*.csv')); hold = read_kr_year(y1)
    ps = sorted(meta)
    cur, prev = ps[-1], ps[-2]
    rows, doubts = compare(read_13f(cur), read_13f(prev), cur)
    before = growth(compare(read_13f(prev), read_13f(ps[-3]), prev)[0]) if len(ps) > 2 else {}
    nm = lambda x: (names.get(x['c']) or ['', ''])[1] or title(x['n'])
    T, T0 = sum(x['v'] for x in rows), sum(x['v0'] for x in rows)
    g = growth(rows)
    med = statistics.median(g.values())
    medb = statistics.median(before.values()) if before else 0

    # 자세히 보기 화면
    hp = ps[-QUARTERS:]
    hist = us_history(hp)
    value, label = {x['c']: x['v'] for x in rows}, {x['c']: nm(x) for x in rows}
    us_up, us_down = (steady_us(hist, value, label, s) for s in (1, -1))
    us_items = lambda L: items([(n, sgn((b / a - 1) * 100, 0), 'up' if b > a else 'down', f'{k}분기 연속') for n, k, a, b, _ in L])
    D = [[x['c'], title(x['n']), *(names.get(x['c']) or ['', '']), x['v'], x['s'], x['v0'], x['s0'], x['f'], hist.get(x['c'], [])] for x in rows]
    notes = []
    for f, msg in (('s', '주식 수가 배수로 바뀌고 주가가 그만큼 움직여 주식분할로 보입니다. 분할을 반영해 비교했습니다.'),
                   ('c', '종목코드(CUSIP)가 바뀌었습니다. 새로 사거나 모두 판 것이 아니어서 같은 종목으로 이어 붙였습니다.'),
                   ('m', '합병처럼 회사 구조가 바뀐 것으로 보여 주식 수를 비교하지 않았습니다.')):
        who = [nm(x) for x in rows if x['f'] == f]
        if who:
            notes.append(f'<dt>{esc(", ".join(who))}</dt><dd>{msg}</dd>')
    us = fill((ROOT / 'templates/us.html').read_text(encoding='utf-8'),
              quarter=quarter(cur), filed=day(meta[cur]['filed']), total=f'{T / 1e8:,.0f}', count=sum(x['v'] > 0 for x in rows),
              up=us_items(us_up), down=us_items(us_down), nup=len(us_up), ndown=len(us_down),
              notes=''.join(notes) or '<dd>이번 분기에는 없습니다.</dd>', url=meta[cur]['url'], url0=meta[prev]['url'],
              label=quarter(cur), label0=quarter(prev), quarters=json.dumps([quarter(p) for p in hp], ensure_ascii=False),
              data=json.dumps(D, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/'))
    (ROOT / 'us.html').write_text(us, encoding='utf-8', newline='\n')

    # 국민연금이 힘을 싣는 종목: 전체 중앙값보다 1.5%p 넘게 늘리거나 줄인 5천만 달러 이상 종목
    def moved(sign):
        c = [x for x in rows if x['c'] in g and not x['f'] and max(x['v'], x['v0']) >= 5e7 and (g[x['c']] - med) * sign > 1.5 and g[x['c']] * sign > 0]
        def before_note(x):
            b = before.get(x['c'])
            if b is None or abs(b - medb) <= 1.5:
                return ''
            return '두 분기 연속' if (b - medb) * sign > 0 else '지난 분기엔 반대'
        c.sort(key=lambda x: -sign * g[x['c']])
        amount = lambda v: f'{v / 100 + 1:.0f}배' if v >= 200 else sgn(v)
        return [(nm(x), amount(g[x['c']]), 'up' if sign > 0 else 'down', before_note(x)) for x in c[:5]]
    held = [(nm(x), f'{x["v"] / T * 100:.1f}%', '', '') for x in rows[:5]]
    kc = kr_changes()
    doubts += [f'{n}의 국민연금 지분율이 {b}%에서 {s}%로 크게 바뀌었습니다' for n, d, s, b in kc if abs(d) > 10]
    krl = lambda sign: [(n, sgn(d, 2, '%p'), 'up' if sign > 0 else 'down', f'지분 {s:.2f}%') for n, d, s, _ in sorted(kc, key=lambda x: (-sign * x[1], x[0]))[:5] if d * sign > 0]
    dv = sorted(((nm(x), (x['v'] - x['v0']) / 1e8) for x in rows if x['v'] and x['v0'] and x['f'] != 'm'), key=lambda x: -x[1])
    still = sum(abs(v) <= 1 for v in g.values()) / len(g) * 100
    big = {x['c'] for x in rows if max(x['v'], x['v0']) >= 5e7 and not x['f']}
    pair = [(g[c] - med, before[c] - medb) for c in g if c in before and c in big and abs(g[c] - med) > 1.5 and abs(before[c] - medb) > 1.5]
    flip = f'{len(pair)}종목 중 {sum(a * b < 0 for a, b in pair)}종목' if pair else ''

    # 총액: 석 달 전 자료가 있으면 그것과, 없으면 바로 앞 자료와 비교
    m = max(fund); y, mo = map(int, m.split('-'))
    m3 = f'{y - (mo <= 3)}-{(mo - 4) % 12 + 1:02d}'
    m0 = m3 if m3 in fund else sorted(k for k in fund if k < m)[-1]
    K, F, K0, F0 = (fund[a][b] / 1000 for a in (m, m0) for b in ('국내주식', '해외주식'))
    S, S0 = K + F, K0 + F0
    lab = lambda a: (f'{a[:4]}년 ' if a[:4] != m[:4] else '') + f'{int(a[5:])}월 말'
    ud = lambda v: '늘었습니다' if v > 0 else '줄었습니다'
    allf = fund[m]['전체']
    ty = m[:4] if m[:4] in tg['years'] else max(tg['years'])  # 총액 자료와 같은 해의 목표
    nxt = tg['years'].get(str(int(ty) + 1))
    gap = []
    for a in ('국내주식', '해외주식', '국내채권', '해외채권', '대체투자'):
        w, t = fund[m][a] / allf * 100, tg['years'][ty][a]
        d = round(w - t, 1)
        gap.append((a, w, t, d))
    top = max(gap, key=lambda x: x[3]); low = min(gap, key=lambda x: x[3])
    mx = max(max(w, t) for _, w, t, _ in gap)
    target = ''.join(f'<div class="g"><b>{a}</b><i><u style="width:{w / mx * 100:.1f}%"></u><s style="left:{t / mx * 100:.1f}%"></s></i><span>{w:.1f}%</span><span>{t:.1f}%</span><span>{"비슷" if abs(d) < .5 else sgn(d, 1, "%p")}</span></div>' for a, w, t, d in gap)
    kr_up = render_kr(y1, hold, kc)
    page = fill((ROOT / 'templates/index.html').read_text(encoding='utf-8'),
                asof=f'{y}년 {mo}월 말 기준', total=f'{S:,.0f}',
                line1=f'{lab(m0)}보다 <b>{abs(S - S0):,.0f}조 원({abs(S / S0 - 1) * 100:.1f}%)</b> {ud(S - S0)}. 국내 {sgn(K - K0, 0, "조")}, 해외 {sgn(F - F0, 0, "조")} 원입니다.',
                line2=f'{ty}년 목표와 비교하면 <b>{top[0]}은 {top[3]:.1f}%p 많고</b>, {low[0]}은 {-low[3]:.1f}%p 적습니다.',
                line3=f'미국에서는 <b>{esc(held[0][0])}, {esc(held[1][0])}, {esc(held[2][0])}</b>에 가장 많이 넣었습니다.',
                k=f'{K:.3f}', f=f'{F:.3f}', kt=f'{K:,.0f}', ft=f'{F:,.0f}',
                kc=f'{lab(m0)}보다 {sgn((K / K0 - 1) * 100)}', fc=f'{lab(m0)}보다 {sgn((F / F0 - 1) * 100)}',
                kbg='var(--up)' if K > K0 else 'var(--down)', fbg='var(--u1)' if F > F0 else 'var(--d1)',
                held=items(held), more=items(moved(1)) , less=items(moved(-1)), usq=quarter(cur), krq=quarter(kr_periods()[-1]), kry=y1, krheld=items([(n, f'{w:.1f}%', '', '') for n, _, w, _ in hold[:5]]),
                krmore=items(krl(1)), krless=items(krl(-1)),
                usup=us_items(us_up[:5]), krup=kr_up,
                still=f'{still:.0f}', flip=f'<li>두 분기 모두 크게 움직인 {flip}은 방향이 서로 반대였습니다. 한 분기 변화만 보고 판단하기는 어렵습니다.</li>' if flip else '', filed=day(meta[cur]['filed']), qend=day(cur),
                year=ty, target=target, tsrc=MEET_URL,
                next=f' {int(ty) + 1}년 목표는 {", ".join(f"{a} {v:.1f}%" for a, v in nxt.items())}입니다(보건복지부 발표).' if nxt else '',
                usbars=bars(dv[:3] + dv[-3:], '억 달러'),
                ustot=f'{T / 1e8:,.0f}억 달러, 지난 분기보다 {sgn((T / T0 - 1) * 100)}',
                url=meta[cur]['url'], krurl=KR_URL, board=BOARD_URL.replace('&', '&amp;'))
    (ROOT / 'index.html').write_text(page, encoding='utf-8', newline='\n')
    return doubts


def render_kr(y1, hold, changes):
    ys = sorted(int(p.stem) for p in KRY.glob('*.csv'))[-5:]
    years = [{r[0]: r[3] for r in read_kr_year(y)} for y in ys]
    before = years[-2]
    kr_items = lambda L: items([(n, sgn(b - a, 2, '%p'), 'up' if b > a else 'down', f'{k}년 연속') for n, k, a, b, _ in L])
    up, down = (steady_kr(years, hold, s) for s in (1, -1))
    P = kr_periods()
    known = {c: v for p in P[:-1] for c, v in read_kr(p).items()}
    each = [read_kr(p) for p in P[-QUARTERS - 1:]]
    reports = [[kr_name(n), c, d, s, known[c][2] if c in known else None, known[c][1] if c in known else '', [q[c][2] if c in q else None for q in each]] for c, (n, d, s) in read_kr(P[-1]).items()]
    dump = lambda x: json.dumps(x, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    page = fill((ROOT / 'templates/kr.html').read_text(encoding='utf-8'), year=y1, year0=y1 - 1, count=f'{len(hold):,}', total=f'{sum(r[1] for r in hold) / 1e4:,.0f}',
                quarter=quarter(P[-1]), reports=len(reports), krurl=KR_URL, board=BOARD_URL.replace('&', '&amp;'),
                hold=dump([[*r, before.get(r[0]), [y.get(r[0]) for y in years]] for r in hold]), rep=dump(reports),
                up=kr_items(up), down=kr_items(down), nup=len(up), ndown=len(down),
                years=dump([f'{y}년 말' for y in ys]), quarters=dump([quarter(p) for p in P[-QUARTERS - 1:]]))
    (ROOT / 'kr.html').write_text(page, encoding='utf-8', newline='\n')
    return kr_items(up[:5])


def main():
    if '--render' in sys.argv:
        print('\n'.join(render()) or '화면을 다시 만들었습니다'); return
    errors, news, doubts = [], [], []
    contact = os.environ.get('SEC_CONTACT', '').strip()
    old = load('fund.json', {})
    if contact:
        try:
            news += [f'{quarter(p)} 미국 종목' for p in fetch_13f(contact)]
        except Exception as e:
            errors.append(f'SEC: {type(e).__name__}: {e}'.replace(contact, '***'))
    else:
        print('SEC_CONTACT가 없어 미국 종목 확인을 건너뜁니다')
    new13 = bool(news)
    try:
        m = fetch_fund()
        if m:
            news.append(f'{m} 자산 총액')
            now, last = load('fund.json')[m], old[max(old)]
            doubts += [f'{a}이 {now[a] / last[a] - 1:+.0%} 바뀌었습니다' for a in ('국내주식', '해외주식') if abs(now[a] / last[a] - 1) > .25]
    except Exception as e:
        errors.append(f'국민연금: {type(e).__name__}: {e}')
    newkr = False
    for name, fn in (('국내 지분율', lambda: [f'{quarter(p)} 국내 지분율' for p in fetch_kr()]),
                     ('목표 비중', lambda: [f'{y}년 목표 비중' for y in fetch_target()]),
                     ('국내 보유 종목', lambda: [f'{y}년 말 국내 보유 종목' for y in fetch_kr_year()])):
        try:
            n = fn(); news += n; newkr = newkr or bool(n)
        except Exception as e:
            errors.append(f'{name}: {type(e).__name__}: {e}')
    if news:
        d = render()
        doubts += d if new13 or newkr else []
    month = dt.date.today().strftime('%Y-%m')  # 60일 동안 변화가 없으면 GitHub가 예약을 멈추므로 달마다 기록
    if load('last_check.json') != month and not errors:
        save('last_check.json', month)
    print('새 자료: ' + (', '.join(news) or '없음')); print('\n'.join(doubts + errors))
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as fp:
            fp.write(f'news={", ".join(news)}\nreview={"yes" if doubts else ""}\nfailed={"yes" if errors else ""}\n')
        Path(os.environ['RUNNER_TEMP'], 'review.md').write_text(
            '자동 판단이 어려운 변화가 있어 사이트에 바로 올리지 않았습니다.\n\n' + '\n'.join(f'- {x}' for x in doubts) + '\n', encoding='utf-8')
    elif errors:
        sys.exit(1)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    main()
