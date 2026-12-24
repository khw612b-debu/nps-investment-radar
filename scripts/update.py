"""NPS 투자레이더 자동 갱신.
  python scripts/update.py            새 자료를 확인하고, 있으면 저장한 뒤 화면을 다시 만든다
  python scripts/update.py --render   저장된 자료로 화면만 다시 만든다
환경 변수 SEC_CONTACT: SEC가 요구하는 연락처 이메일. 없으면 미국 종목 확인은 건너뛴다.
"""
import csv, datetime as dt, html, json, os, re, statistics, sys, time, urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA, F13 = ROOT / 'data', ROOT / 'data' / '13f'
CIK = '1608046'
FUND_URL = 'https://fund.nps.or.kr/oprtprcn/ivsmprcn/getOHED0016M0.do'
ASSETS = ['국내주식', '국내채권', '해외주식', '해외채권', '대체투자', '단기자금']
esc = html.escape


def load(name, default=None):
    p = DATA / name
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else default


def save(name, obj):
    (DATA / name).write_text(json.dumps(obj, ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')


def get(url, agent):
    req = urllib.request.Request(url, headers={'User-Agent': agent})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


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
    have = max(meta) if meta else ''
    for form, acc, period, filed in zip(f['form'], f['accessionNumber'], f['reportDate'], f['filingDate']):
        if form != '13F-HR' or period <= have or period in added:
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
    month, v = parse_fund(get(FUND_URL, 'Mozilla/5.0 (compatible; NPS-Radar)').decode('utf-8'))
    fund = load('fund.json', {})
    if month in fund and all(fund[month].get(k) == n for k, n in v.items()):
        return None
    if fund and month < max(fund):
        return None
    fund[month] = v
    save('fund.json', dict(sorted(fund.items())))
    return month


# ---------- 분기 비교 ----------
def key(name):
    n = re.sub(r'\b(NEW|DEL|INC|CORP|CORPORATION|CO|LTD|PLC|HOLDINGS?|HLDGS|THE|COM)\b|[^A-Z0-9 ]', ' ', name.upper())
    return n.replace(' ', '')


def compare(cur, old, period):
    """[{c,n,v,s,v0,s0,f}] f: s=분할 추정, c=종목코드 변경, m=합병 등으로 비교 불가"""
    old, over = dict(old), load('overrides.json', {}).get(period, {})
    new = [c for c in cur if c not in old]
    gone = {key(old[c][0]): c for c in old if c not in cur}
    flag = {}
    for c in new:
        o = gone.get(key(cur[c][0]))
        if o and o in old and .5 < cur[c][2] / old[o][2] < 2:
            old[c] = old.pop(o); flag[c] = 'c'
    for c, v in over.items():
        flag[c] = v['f']
        for o in v.get('absorbs', []):
            if o in old:
                p = old.pop(o); q = old.setdefault(c, [p[0], 0, 0]); q[1] += p[1]
    out, doubts = [], []
    for c in {**cur, **old}:
        n, v, s = cur.get(c, (old.get(c, [''])[0], 0, 0))
        _, v0, s0 = old.get(c, ('', 0, 0))
        f = flag.get(c, '')
        if s and s0 and f != 'm':
            r, p = s / s0, (v / s) / (v0 / s0)
            k = round(r) if r >= 1.9 else 1 / round(1 / r) if r <= .53 else 1
            # 수량이 배수로 바뀌고 주가가 반대로 움직이면 분할. 수량만 크게 바뀐 것은 실제 매매로 흔하다
            opposite = p < .75 if k > 1 else p > 1.33
            if k != 1 and opposite and .4 < p * k < 2.5:
                if abs(r / k - 1) < .06:
                    s0, f = round(s0 * k), 's'
                elif max(v, v0) >= 5e7:
                    f = 'm'; doubts.append(f'{n}: 주식 수가 {r:.2f}배, 주가가 {p:.2f}배로 바뀌었습니다. 분할과 매매가 섞였는지 확인해 주세요')
        out.append(dict(c=c, n=n, v=v, s=s, v0=v0, s0=0 if f == 'm' else s0, f=f))
    out.sort(key=lambda x: (-x['v'], -x['v0'], x['c']))
    t, t0 = sum(x['v'] for x in out), sum(x['v0'] for x in out)
    if abs(t / t0 - 1) > .3:
        doubts.append(f'미국 주식 총액이 {t / t0 - 1:+.0%} 바뀌었습니다')
    if abs(len(cur) / len(old) - 1) > .15:
        doubts.append(f'종목 수가 {len(old)}개에서 {len(cur)}개로 바뀌었습니다')
    return out, doubts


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
    names, meta, fund, kr, tg = (load(f'{n}.json') for n in ('names', 'filings', 'fund', 'kr_stocks', 'targets'))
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
    D = [[x['c'], title(x['n']), *(names.get(x['c']) or ['', '']), x['v'], x['s'], x['v0'], x['s0'], x['f']] for x in rows]
    notes = []
    for f, msg in (('s', '주식 수가 배수로 바뀌고 주가가 그만큼 움직여 주식분할로 보입니다. 분할을 반영해 비교했습니다.'),
                   ('c', '종목코드(CUSIP)가 바뀌었습니다. 새로 사거나 모두 판 것이 아니어서 같은 종목으로 이어 붙였습니다.'),
                   ('m', '합병처럼 회사 구조가 바뀐 것으로 보여 주식 수를 비교하지 않았습니다.')):
        who = [nm(x) for x in rows if x['f'] == f]
        if who:
            notes.append(f'<dt>{esc(", ".join(who))}</dt><dd>{msg}</dd>')
    us = fill((ROOT / 'templates/us.html').read_text(encoding='utf-8'),
              quarter=quarter(cur), filed=day(meta[cur]['filed']), total=f'{T / 1e8:,.0f}', count=sum(x['v'] > 0 for x in rows),
              notes=''.join(notes) or '<dd>이번 분기에는 없습니다.</dd>', url=meta[cur]['url'], url0=meta[prev]['url'],
              label=quarter(cur), label0=quarter(prev),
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
    krl = lambda k, c: [(n, sgn(v, 2, '%p'), c, '') for n, v in kr[k]]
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
    gap = []
    for a in ('국내주식', '해외주식', '국내채권', '해외채권', '대체투자'):
        w, t = fund[m][a] / allf * 100, tg['weights'][a]
        d = round(w - t, 1)
        gap.append((a, w, t, d))
    top = max(gap, key=lambda x: x[3]); low = min(gap, key=lambda x: x[3])
    mx = max(max(w, t) for _, w, t, _ in gap)
    target = ''.join(f'<div class="g"><b>{a}</b><i><u style="width:{w / mx * 100:.1f}%"></u><s style="left:{t / mx * 100:.1f}%"></s></i><span>{w:.1f}%</span><span>{t:.1f}%</span><span>{"비슷" if abs(d) < .5 else sgn(d, 1, "%p")}</span></div>' for a, w, t, d in gap)
    page = fill((ROOT / 'templates/index.html').read_text(encoding='utf-8'),
                asof=f'{y}년 {mo}월 말 기준', total=f'{S:,.0f}',
                line1=f'{lab(m0)}보다 <b>{abs(S - S0):,.0f}조 원({abs(S / S0 - 1) * 100:.1f}%)</b> {ud(S - S0)}. 국내 {sgn(K - K0, 0, "조")}, 해외 {sgn(F - F0, 0, "조")} 원입니다.',
                line2=f'새 목표와 비교하면 <b>{top[0]}은 {top[3]:.1f}%p 많고</b>, {low[0]}은 {-low[3]:.1f}%p 적습니다.',
                line3=f'미국에서는 <b>{esc(held[0][0])}, {esc(held[1][0])}, {esc(held[2][0])}</b>에 가장 많이 넣었습니다.',
                k=f'{K:.3f}', f=f'{F:.3f}', kt=f'{K:,.0f}', ft=f'{F:,.0f}',
                kc=f'{lab(m0)}보다 {sgn((K / K0 - 1) * 100)}', fc=f'{lab(m0)}보다 {sgn((F / F0 - 1) * 100)}',
                kbg='var(--up)' if K > K0 else 'var(--down)', fbg='var(--u1)' if F > F0 else 'var(--d1)',
                held=items(held), more=items(moved(1)) , less=items(moved(-1)), usq=quarter(cur), krb=kr['basis'],
                krmore=items(krl('stake_up', 'up')), krless=items(krl('stake_down', 'down')),
                still=f'{still:.0f}', flip=f'<li>두 분기 모두 크게 움직인 {flip}은 방향이 서로 반대였습니다. 한 분기 변화만 보고 판단하기는 어렵습니다.</li>' if flip else '', filed=day(meta[cur]['filed']), qend=day(cur),
                year=tg['year'], target=target, tsrc=tg['source'],
                krbars=bars(kr['value_change'], '조 원'), usbars=bars(dv[:3] + dv[-3:], '억 달러'),
                ustot=f'{T / 1e8:,.0f}억 달러, 지난 분기보다 {sgn((T / T0 - 1) * 100)}', ktot=f'{K:.1f}조 원, {lab(m0)}보다 {sgn(K - K0, 0, "조 원")}',
                url=meta[cur]['url'], krsrc=kr['source'])
    (ROOT / 'index.html').write_text(page, encoding='utf-8', newline='\n')
    return doubts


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
    if news:
        d = render()
        doubts += d if new13 else []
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
