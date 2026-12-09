"""
B2B Pendency dashboard refresh.

1. Exports the pendency data from Zoho Analytics through the API (no browser).
2. Builds the dashboard data from the CSV exactly the way the dashboard's
   "Browse file" button does (same columns, same grouping, same compressed parts).
3. Publishes it to Supabase (bucket b2b-pendency + table b2b_pendency_uploads):
   uploads the new parts into a new u<time>_<id> folder, records the upload,
   then deletes uploads older than the latest two. The remarks/ folder is never touched.

Run from Anaconda Prompt:
    python refresh_b2b.py --dry-run          # export + build, show counts, publish nothing
    python refresh_b2b.py                    # real run
    python refresh_b2b.py --csv "C:\\path\\export.csv"   # skip Zoho, publish a CSV you exported by hand

See README.md in this folder for the one-time Zoho setup.
"""

import argparse
import configparser
import datetime as dt
import gzip
import json
import math
import os
import random
import re
import string
import sys
import threading
import unicodedata
import time
from concurrent.futures import ThreadPoolExecutor

import csv

try:
    import requests
except ImportError:  # requests ships with Anaconda; this is only for plain Python installs
    sys.exit("The 'requests' package is missing. Run:  pip install requests")

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "refresh_b2b.ini")

# ---------------------------------------------------------------------------
# Dashboard constants. These mirror index.html; if index.html changes them, change them here too.
# ---------------------------------------------------------------------------
AGE_ORDER = ['0 Day', '1 Day', '2 Day', '3 Day', '4 to 5 Days', '6 to 10 Days', '11 to 15 Days',
             '16 to 20 Days', '21 to 90 Days', '90 to 120 Days', '120+ Days']
REQ = {'lr': 'lor_number', 'age': 'Ageing', 'stage': 'Current_Liablity', 'status': 'Lr_status',
       'mode': 'mode', 'client': 'Client', 'origin': 'origin_dc', 'dest': 'Destination_dc'}
SHOW = ['packet_id', 'lor_number', 'Client', 'Ageing', 'Current_Liablity', 'Lr_status', 'mode', 'origin_dc',
        'Destination_dc', 'Current_Location', 'Lr_created_date', 'Lr_dispatched_Date', 'lor_last_updated',
        'vehicle_number']
KEEP = SHOW + ['shipment_code', 'Consignee Name', 'received_at_source_dc', 'EDD_Date', 'invoice_number', 'value',
               'weight_in_ton', 'chargeable_weight', 'ewb_number', 'vendor_name', 'mm_code', 'manifest_id', 'status',
               'next_location', 'Zone', 'dest_zone', 'Current_Location_Zone', 'Airport_Liability_tag', 'B2B_TAT']
DIMS = ['lr', 'age', 'stage', 'status', 'mode', 'client', 'lane']  # group key order (C.lr .. C.lane)
N_IDX = 7                       # C.n
PART_MAX = 40 * 1024 * 1024     # each part stays under Supabase's 50 MB file limit
KEEP_UPLOADS = 2                # latest upload + the one before it; older ones are deleted

# Folders the script is allowed to delete: only upload folders like u1796109761128_ab12c.
UPLOAD_FOLDER_RE = re.compile(r'^u\d{10,}_[a-z0-9]+$')
UPLOAD_PART_RE = re.compile(r'^u\d{10,}_[a-z0-9]+/p\d{4,}\.bin$')

# JavaScript's String.prototype.trim() whitespace set
JS_WS = ' \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a' \
        '\u2028\u2029\u202f\u205f\u3000\ufeff'

DEFAULT_SUPA_URL = 'https://mcqoocpdqtcopugajpbp.supabase.co'
# The dashboard's public ("publishable") key, the same one in index.html. Not a secret.
DEFAULT_SUPA_KEY = 'sb_publishable_kAAidEakyHIPBFeeUZyHxA_k82dW5io'


class _Tee:
    """Copy everything printed to a log file as well (logs\\refresh_<date>.log next to the script)."""
    def __init__(self, stream, path):
        self.stream, self.f = stream, open(path, 'a', encoding='utf-8')

    def write(self, s):
        self.stream.write(s)
        self.f.write(s)
        self.f.flush()

    def flush(self):
        self.stream.flush()
        self.f.flush()


def start_log_file():
    for st in (sys.stdout, sys.stderr):  # a Windows console can't print every character; never crash on it
        try:
            st.reconfigure(errors='replace')
        except Exception:
            pass
    d = os.path.join(HERE, 'logs')
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, 'refresh_%s.log' % time.strftime('%Y%m%d_%H%M%S'))
    sys.stdout = _Tee(sys.stdout, path)
    sys.stderr = _Tee(sys.stderr, path)
    cutoff = time.time() - 30 * 86400
    for f in os.listdir(d):
        q = os.path.join(d, f)
        if f.endswith('.log') and os.path.getmtime(q) < cutoff:
            try:
                os.remove(q)
            except OSError:
                pass


def log(msg):
    print(time.strftime('%H:%M:%S') + '  ' + msg, flush=True)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def load_config():
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str
    if os.path.exists(CONFIG_PATH):
        cfg.read(CONFIG_PATH, encoding='utf-8')
    for s in ('zoho', 'supabase', 'run'):
        if not cfg.has_section(s):
            cfg.add_section(s)
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
        cfg.write(f)


def cget(cfg, sec, key, default=''):
    v = cfg.get(sec, key, fallback='') if cfg.has_section(sec) else ''
    v = (v or '').strip()
    return v if v else default


# ---------------------------------------------------------------------------
# Zoho Analytics API
# ---------------------------------------------------------------------------
class Zoho:
    def __init__(self, cfg):
        self.cfg = cfg
        self.accounts = cget(cfg, 'zoho', 'accounts_url', 'https://accounts.zoho.in').rstrip('/')
        self.api = cget(cfg, 'zoho', 'api_url', 'https://analyticsapi.zoho.in').rstrip('/')
        self.client_id = cget(cfg, 'zoho', 'client_id')
        self.client_secret = cget(cfg, 'zoho', 'client_secret')
        self.refresh_token = cget(cfg, 'zoho', 'refresh_token')
        self.org_id = cget(cfg, 'zoho', 'org_id')
        self.workspace_id = cget(cfg, 'zoho', 'workspace_id', '159245000001470070')
        self._token = None

    def need(self, *keys):
        miss = [k for k in keys if not getattr(self, k)]
        if miss:
            sys.exit('Missing in refresh_b2b.ini [zoho]: ' + ', '.join(miss) + '\nSee README.md, "One-time Zoho setup".')

    def setup(self, grant_code):
        """Swap the one-time code from the Zoho API console for a long-lived refresh token."""
        self.need('client_id', 'client_secret')
        r = requests.post(self.accounts + '/oauth/v2/token', data={
            'grant_type': 'authorization_code', 'client_id': self.client_id,
            'client_secret': self.client_secret, 'code': grant_code.strip()}, timeout=60)
        j = r.json()
        if 'refresh_token' not in j:
            sys.exit('Zoho did not return a refresh token: ' + json.dumps(j) +
                     '\nThe code is valid for a few minutes only and works once. Generate a new one and retry.'
                     '\nIf the error is invalid_client, check accounts_url (zoho.in vs zoho.com) and the client id/secret.')
        self.cfg.set('zoho', 'refresh_token', j['refresh_token'])
        if j.get('api_domain') and not cget(self.cfg, 'zoho', 'api_url'):
            log('Zoho reports api_domain ' + j['api_domain'])
        save_config(self.cfg)
        self.refresh_token = j['refresh_token']
        log('Saved the Zoho refresh token in refresh_b2b.ini.')

    def token(self):
        if self._token:
            return self._token
        self.need('client_id', 'client_secret', 'refresh_token')
        r = requests.post(self.accounts + '/oauth/v2/token', data={
            'grant_type': 'refresh_token', 'client_id': self.client_id,
            'client_secret': self.client_secret, 'refresh_token': self.refresh_token}, timeout=60)
        j = r.json()
        if 'access_token' not in j:
            sys.exit('Zoho sign-in failed: ' + json.dumps(j) + '\nRun the setup again (README.md) if the token was revoked.')
        self._token = j['access_token']
        return self._token

    def headers(self, with_org=True):
        h = {'Authorization': 'Zoho-oauthtoken ' + self.token()}
        if with_org:
            h['ZANALYTICS-ORGID'] = self.org()
        return h

    def org(self):
        if not self.org_id:
            orgs = self.get('/restapi/v2/orgs', with_org=False).get('data', {}).get('orgs', [])
            if not orgs:
                sys.exit('This Zoho account has no Analytics organisation.')
            self.org_id = str(orgs[0].get('orgId'))
            log('Using Zoho org %s (%s). Put org_id in refresh_b2b.ini to pick another.' % (self.org_id, orgs[0].get('orgName')))
        return self.org_id

    def get(self, path, params=None, with_org=True, stream=False):
        for attempt in range(1, 5):
            try:
                r = requests.get(self.api + path, params=params, headers=self.headers(with_org), timeout=300, stream=stream)
            except requests.RequestException as e:
                if attempt == 4:
                    raise
                log('Zoho network error (%s), retrying…' % e)
                time.sleep(5 * attempt)
                continue
            if r.status_code >= 500 and attempt < 4:
                time.sleep(5 * attempt)
                continue
            if stream:
                if r.status_code != 200:
                    sys.exit('Zoho download failed (%s): %s' % (r.status_code, r.text[:500]))
                return r
            try:
                j = r.json()
            except ValueError:
                sys.exit('Zoho returned something unexpected (%s): %s' % (r.status_code, r.text[:500]))
            if r.status_code != 200 or j.get('status') == 'failure':
                sys.exit('Zoho API error (%s) on %s: %s' % (r.status_code, path, json.dumps(j)[:1000]))
            return j

    def list_views(self):
        self.need('workspace_id')
        j = self.get('/restapi/v2/workspaces/%s/views' % self.workspace_id)
        views = j.get('data', {}).get('views', [])
        print('%-22s %-14s %s' % ('viewId', 'viewType', 'viewName'))
        for v in views:
            print('%-22s %-14s %s' % (v.get('viewId'), v.get('viewType'), v.get('viewName')))
        print('\n%d views. Put the viewId of the table or query table behind the pivot in refresh_b2b.ini (view_id).' % len(views))

    def view_info(self, view_id):
        j = self.get('/restapi/v2/views/%s' % view_id, params={'CONFIG': json.dumps({'withInvolvedMetaInfo': True})})
        print(json.dumps(j.get('data', j), indent=2, ensure_ascii=False))

    def export_csv(self, out_path):
        """Bulk (asynchronous) export to CSV. Works for big tables and query tables."""
        self.need('workspace_id')
        sql = cget(self.cfg, 'zoho', 'sql_query')
        view_id = cget(self.cfg, 'zoho', 'view_id')
        conf = {'responseFormat': 'csv'}
        if sql:
            conf['sqlQuery'] = sql
            path = '/restapi/v2/bulk/workspaces/%s/data' % self.workspace_id
            log('Zoho: starting export from SQL query…')
        elif view_id:
            crit = cget(self.cfg, 'zoho', 'criteria')
            if crit:
                conf['criteria'] = crit
            path = '/restapi/v2/bulk/workspaces/%s/views/%s/data' % (self.workspace_id, view_id)
            log('Zoho: starting export of view %s…' % view_id)
        else:
            sys.exit('Set view_id (or sql_query) in refresh_b2b.ini [zoho]. Run  python refresh_b2b.py --zoho-list  to find it.')
        job = self.get(path, params={'CONFIG': json.dumps(conf)})['data']['jobId']
        started = time.time()
        timeout_min = float(cget(self.cfg, 'zoho', 'export_timeout_minutes', '30'))
        while True:
            d = self.get('/restapi/v2/bulk/workspaces/%s/exportjobs/%s' % (self.workspace_id, job))['data']
            code = str(d.get('jobCode'))
            if code == '1004':
                break
            if code in ('1003', '1005'):
                sys.exit('Zoho export job failed: ' + json.dumps(d))
            if time.time() - started > timeout_min * 60:
                sys.exit('Zoho export did not finish in %g minutes (job %s, %s).' % (timeout_min, job, d.get('jobStatus')))
            log('Zoho: %s (%ds)' % (d.get('jobStatus'), time.time() - started))
            time.sleep(10)
        log('Zoho: export ready, downloading…')
        r = self.get('/restapi/v2/bulk/workspaces/%s/exportjobs/%s/data' % (self.workspace_id, job), stream=True)
        tmp = out_path + '.part'
        n = 0
        with open(tmp, 'wb') as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
                n += len(chunk)
        os.replace(tmp, out_path)
        log('Zoho: saved %s (%.1f MB)' % (out_path, n / 1048576))
        return out_path


# ---------------------------------------------------------------------------
# Build the dashboard data (a port of Builder() in index.html)
# ---------------------------------------------------------------------------
_NUM_RE = re.compile(r'-?(?:\d+\.?\d*|\.\d+)')
_NUM_CLEAN = re.compile(r'[^0-9.\-]')


def num(v):
    """index.html num(): strip everything but digits . - then parseFloat."""
    if v is None or v == '':
        return 0.0
    m = _NUM_RE.match(_NUM_CLEAN.sub('', str(v)))
    if not m:
        return 0.0
    x = float(m.group(0))
    return x if math.isfinite(x) else 0.0


_TS_DMY = re.compile(r'^(\d{1,2})[-/](\d{1,2})[-/](\d{4})(?:[ T](\d{1,2}):(\d{2}))?')
_TS_FORMATS = ['%d %b, %Y %H:%M:%S', '%d %b, %Y %H:%M', '%d %b, %Y', '%d %b %Y %H:%M:%S',
               '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d',
               '%b %d, %Y %H:%M:%S', '%b %d, %Y']


def _local_ms(d):
    try:
        return int(round(d.timestamp() * 1000))
    except (OverflowError, OSError, ValueError):
        return 0


def parse_ts(v):
    """index.html parseTs(): dd-mm-yyyy [hh:mm] first, else the browser's Date.parse (local time)."""
    if v is None or v == '':
        return 0
    s = str(v)
    m = _TS_DMY.match(s)
    if m:
        try:
            d = dt.datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)),
                            int(m.group(4) or 0), int(m.group(5) or 0))
            return _local_ms(d)
        except ValueError:
            return 0
    s2 = s.strip()
    for f in _TS_FORMATS:
        try:
            return _local_ms(dt.datetime.strptime(s2, f))
        except ValueError:
            pass
    return 0


def js_trim(s):
    return s.strip(JS_WS)


def locale_key(s):
    """Approximates JavaScript localeCompare (ICU root collation): case-insensitive first, lower before upper."""
    base = ''.join(ch for ch in unicodedata.normalize('NFD', s) if not unicodedata.combining(ch))
    return (base.casefold(), s.casefold(), s.swapcase())


def age_key(s):
    i = AGE_ORDER.index(s) if s in AGE_ORDER else 99
    return (i,) + locale_key(s)


def build(csv_path, file_name=None):
    file_name = file_name or os.path.basename(csv_path)
    # errors='replace' matches the browser's TextDecoder, which also swaps bad bytes for U+FFFD
    with open(csv_path, 'r', encoding='utf-8', errors='replace', newline='') as fh:
        rd = csv.reader(fh)
        header = None
        for header in rd:
            if header:
                break
        if not header:
            raise SystemExit('The file is empty.')
        h = [re.sub('^\ufeff', '', str(x or '')).strip(JS_WS) for x in header]
        low = [x.lower() for x in h]

        def find(n):
            n = n.lower()
            return low.index(n) if n in low else -1

        pos = {k: find(v) for k, v in REQ.items()}
        miss = [REQ[k] for k in REQ if pos[k] < 0]
        if miss:
            raise SystemExit('Missing column(s): %s\nFound: %s' % (', '.join(miss), ', '.join(h[:40])))
        keep = [(n, find(n)) for n in KEEP if find(n) >= 0]
        maps = {k: {} for k in DIMS}
        groups = {}
        cols = {n: [] for n, _ in keep}
        rg = []
        lrv = {}
        N = 0
        asof = 0
        lu = find('lor_last_updated')
        vp = find('value')
        # DC -> zone votes (same as index.html): gives each lane a type (intra / inter zone) for the focus gauges
        zv = {}
        zp = [(a, b) for a, b in ((pos['dest'], find('dest_zone')),
                                  (find('Current_Location'), find('Current_Location_Zone'))) if a >= 0 and b >= 0]

        def code(k, v):
            m = maps[k]
            c = m.get(v)
            if c is None:
                c = len(m)
                m[v] = c
            return c

        for r in rd:
            if not r or (len(r) == 1 and r[0] == ''):
                continue  # blank line (index.html skips these too)
            ln = len(r)

            def g(k):
                i = pos[k]
                v = r[i] if i < ln else None
                return '(blank)' if v is None or v == '' else js_trim(v)

            lr = g('lr')
            if lr == '(blank)' and all(x == '' for x in r):
                continue
            lane = g('origin') + ' → ' + g('dest')
            c = (code('lr', lr), code('age', g('age')), code('stage', g('stage')), code('status', g('status')),
                 code('mode', g('mode')), code('client', g('client')), code('lane', lane))
            gr = groups.get(c)
            if gr is None:
                gr = [*c, 0, len(groups), 0.0]  # [..dims, n, group index, value]
                groups[c] = gr
            gr[N_IDX] += 1
            rg.append(gr[8])
            if vp >= 0:
                x = num(r[vp] if vp < ln else None)
                gr[9] += x
                if x > lrv.get(lr, 0):
                    lrv[lr] = x
            for n, i in keep:
                cols[n].append(r[i] if i < ln else '')
            if lu >= 0:
                t = parse_ts(r[lu] if lu < ln else None)
                if t > asof:
                    asof = t
            for a, b in zp:
                dc = js_trim(r[a]) if a < ln else ''
                z = js_trim(r[b]) if b < ln else ''
                if dc and z:
                    m = zv.setdefault(dc, {})
                    m[z] = m.get(z, 0) + 1
            N += 1
            if N % 50000 == 0:
                log('Reading %s · %s rows' % (file_name, format(N, ',')))

    # re-code ageing in business order, other dims alphabetically
    dic = {}
    glist = list(groups.values())
    for ci, k in enumerate(DIMS):
        vals = list(maps[k].keys())
        vals.sort(key=age_key if k == 'age' else locale_key)
        dic[k] = vals
        re_map = {maps[k][v]: i for i, v in enumerate(vals)}
        for gr in glist:
            gr[ci] = re_map[gr[ci]]
    lr_val = [lrv.get(k, 0) or 0 for k in dic['lr']] if vp >= 0 else None
    dc_zone = {}
    for dc in sorted(zv):
        best, bn = '', 0
        for z, n in sorted(zv[dc].items()):
            if n > bn:
                best, bn = z, n
        dc_zone[dc] = best
    return {'dic': dic, 'groups': glist, 'rg': rg, 'cols': cols, 'keep': [n for n, _ in keep], 'N': N,
            'asof': asof, 'file': file_name, 'hasValue': vp >= 0, 'lrVal': lr_val, 'dcZone': dc_zone}


# ---------------------------------------------------------------------------
# Serialise into the dashboard's upload parts (port of shareDataset() / pushParts())
# ---------------------------------------------------------------------------
def _jsnum(x):
    """Write numbers the way JSON.stringify does (19440.0 -> 19440)."""
    if isinstance(x, float):
        if not math.isfinite(x):
            return None
        if x.is_integer() and abs(x) < 1e16:
            return int(x)
    return x


def _clean(o):
    if isinstance(o, float):
        return _jsnum(o)
    if isinstance(o, list):
        return [_clean(v) for v in o]
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    return o


def to_json_bytes(obj):
    return json.dumps(_clean(obj), ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def gz(obj):
    return gzip.compress(to_json_bytes(obj), compresslevel=6)


def js_round2(x):
    return math.floor(x * 100 + 0.5) / 100


def dict_enc(arr, s, e):
    m, vals, codes = {}, [], []
    for i in range(s, e):
        v = arr[i]
        c = m.get(v)
        if c is None:
            c = len(vals)
            m[v] = c
            vals.append(v)
        codes.append(c)
    return {'vals': vals, 'codes': codes}


def push_parts(out, meta, build_fn, s, e):
    blob = gz(build_fn(s, e))
    if len(blob) > PART_MAX and e - s > 1000:
        m = (s + e) >> 1
        push_parts(out, meta, build_fn, s, m)
        push_parts(out, meta, build_fn, m, e)
        return
    p = dict(meta)
    p['s'] = s
    p['e'] = e
    p['blob'] = blob
    out.append(p)


def make_parts(D):
    parts = [{'kind': 'meta', 's': 0, 'e': 1, 'blob': gz({
        'v': 2, 'dic': D['dic'], 'keep': D['keep'], 'N': D['N'], 'asof': D['asof'], 'file': D['file'],
        'hasValue': bool(D['hasValue']), 'lrVal': D['lrVal'] or None, 'dcZone': D.get('dcZone') or None})}]
    G = D['groups']
    push_parts(parts, {'kind': 'groups'},
               lambda s, e: [g[:N_IDX + 1] + [js_round2(g[9] or 0)] for g in G[s:e]], 0, len(G))
    rg = D['rg']
    push_parts(parts, {'kind': 'rg'}, lambda s, e: rg[s:e], 0, D['N'])
    for n in D['keep']:
        col = D['cols'][n]
        push_parts(parts, {'kind': 'col', 'col': n}, lambda s, e, col=col: dict_enc(col, s, e), 0, D['N'])
    return parts


# ---------------------------------------------------------------------------
# Supabase (REST, with the dashboard's public key, same as the browser)
# ---------------------------------------------------------------------------
class Supa:
    def __init__(self, cfg):
        self.url = cget(cfg, 'supabase', 'url', DEFAULT_SUPA_URL).rstrip('/')
        self.key = cget(cfg, 'supabase', 'key', DEFAULT_SUPA_KEY)
        self.bucket = cget(cfg, 'supabase', 'bucket', 'b2b-pendency')
        self.table = cget(cfg, 'supabase', 'table', 'b2b_pendency_uploads')
        self.act_table = cget(cfg, 'supabase', 'activity_table', 'b2b_pendency_activity')
        self.s = requests.Session()
        self.s.headers.update({'apikey': self.key, 'Authorization': 'Bearer ' + self.key})

    def _req(self, method, path, ok=(200, 201, 204), **kw):
        last = None
        for attempt in range(1, 5):
            try:
                r = self.s.request(method, self.url + path, timeout=300, **kw)
                if r.status_code in ok:
                    return r
                last = '%s %s -> %s %s' % (method, path, r.status_code, r.text[:500])
                if r.status_code < 500 and r.status_code != 429:
                    break
            except requests.RequestException as e:
                last = str(e)
            time.sleep(attempt)
        raise RuntimeError('Supabase: ' + str(last))

    # storage
    def upload(self, path, blob):
        self._req('POST', '/storage/v1/object/%s/%s' % (self.bucket, path), data=blob, headers={
            'Content-Type': 'application/octet-stream', 'x-upsert': 'true', 'cache-control': 'max-age=31536000'})

    def remove(self, paths):
        for p in paths:  # hard safety net: only ever delete upload parts
            if not UPLOAD_PART_RE.match(p) or p.lower().startswith('remarks'):
                raise RuntimeError('Refusing to delete %r: not an upload part.' % p)
        for i in range(0, len(paths), 100):
            self._req('DELETE', '/storage/v1/object/' + self.bucket, json={'prefixes': paths[i:i + 100]})

    def list(self, prefix=''):
        out, off = [], 0
        while True:
            r = self._req('POST', '/storage/v1/object/list/' + self.bucket,
                          json={'prefix': prefix, 'limit': 1000, 'offset': off, 'sortBy': {'column': 'name', 'order': 'asc'}})
            items = r.json()
            out += items
            if len(items) < 1000:
                return out
            off += 1000

    # table
    def uploads(self, offset=0, limit=1):
        r = self._req('GET', '/rest/v1/%s' % self.table, params={
            'select': 'id,created_at,folder,file_name,row_count,parts', 'order': 'created_at.desc',
            'offset': str(offset), 'limit': str(limit)})
        return r.json()

    def insert_upload(self, row):
        self._req('POST', '/rest/v1/%s' % self.table, json=row, headers={'Prefer': 'return=minimal'})

    def delete_upload(self, id_):
        self._req('DELETE', '/rest/v1/%s' % self.table, params={'id': 'eq.%s' % id_})

    def log_activity(self, email, name, detail):
        try:
            self._req('POST', '/rest/v1/%s' % self.act_table, headers={'Prefer': 'return=minimal'},
                      json={'email': email, 'user_name': name, 'action': 'upload', 'detail': detail})
        except Exception as e:  # the activity log is nice to have, never fatal
            log('Activity log not written: %s' % e)


def publish(supa, D, parts, keep_uploads):
    folder = 'u%d_%s' % (int(time.time() * 1000), ''.join(random.choice(string.ascii_lowercase + string.digits) for _ in range(5)))
    for i, p in enumerate(parts):
        p['path'] = '%s/p%04d.bin' % (folder, i)
    total = sum(len(p['blob']) for p in parts)
    uploaded, lock, sent = [], threading.Lock(), [0]
    log('Uploading %d parts (%.1f MB) to %s/%s…' % (len(parts), total / 1048576, supa.bucket, folder))

    def up(p):
        supa.upload(p['path'], p['blob'])
        with lock:
            uploaded.append(p['path'])
            sent[0] += len(p['blob'])
            log('  %3d%%  %s' % (round(sent[0] / total * 100), p['path']))

    try:
        with ThreadPoolExecutor(4) as ex:
            list(ex.map(up, parts))
        manifest = [{k: v for k, v in p.items() if k != 'blob'} for p in parts]
        asof_iso = None
        if D['asof']:
            asof_iso = dt.datetime.fromtimestamp(D['asof'] / 1000, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.') + \
                '%03dZ' % (D['asof'] % 1000)
        supa.insert_upload({'folder': folder, 'file_name': D['file'], 'row_count': D['N'], 'asof': asof_iso,
                            'bytes': total, 'parts': manifest})
    except Exception:
        if uploaded:
            log('Upload failed, removing the %d parts already sent…' % len(uploaded))
            try:
                supa.remove(uploaded)
            except Exception as e:
                log('  could not clean up: %s' % e)
        raise
    log('Published: %s rows, %.1f MB, folder %s' % (format(D['N'], ','), total / 1048576, folder))
    return folder, total


def cleanup_old(supa, keep_uploads):
    """Same as cleanupOld() in index.html: drop uploads older than the latest `keep_uploads`."""
    old = supa.uploads(offset=keep_uploads, limit=51)
    for o in old:
        paths = [p['path'] for p in (o.get('parts') or []) if p.get('path')]
        log('Deleting old upload %s (%s, %d parts)' % (o.get('folder'), o.get('created_at'), len(paths)))
        if paths:
            supa.remove(paths)
        supa.delete_upload(o['id'])
    return len(old)


def clean_orphans(supa, dry_run):
    """Delete upload folders that no upload record points to (left by failed or manual uploads).
    Only folders named like u1796109761128_ab12c are considered; remarks/ and anything else is skipped."""
    rows = supa.uploads(offset=0, limit=1000)
    used = {r.get('folder') for r in rows}
    for r in rows:
        for p in r.get('parts') or []:
            used.add(str(p.get('path', '')).split('/')[0])
    n = 0
    for it in supa.list(''):
        name = it.get('name', '')
        if it.get('id') is not None:
            continue  # a file at the bucket root, not a folder
        if not UPLOAD_FOLDER_RE.match(name):
            log('  keeping %s/ (not an upload folder)' % name)
            continue
        if name in used:
            continue
        files = ['%s/%s' % (name, f['name']) for f in supa.list(name + '/') if f.get('id') is not None]
        log('  orphan upload folder %s/ (%d files)%s' % (name, len(files), ' [dry run, not deleted]' if dry_run else ''))
        if not dry_run and files:
            supa.remove(files)
        n += 1
    log('Orphan folders found: %d' % n)


# ---------------------------------------------------------------------------
def summary(D, parts):
    log('Rows (packets): %s' % format(D['N'], ','))
    log('LRs: %s · lanes: %s · clients: %s · groups: %s' % (
        format(len(D['dic']['lr']), ','), format(len(D['dic']['lane']), ','), format(len(D['dic']['client']), ','),
        format(len(D['groups']), ',')))
    log('Ageing buckets: ' + ', '.join('%s=%s' % (a, format(sum(g[N_IDX] for g in D['groups'] if g[1] == i), ','))
                                       for i, a in enumerate(D['dic']['age'])))
    log('DCs with a zone (for lane types in the focus gauges): %d' % len(D.get('dcZone') or {}))
    if D['hasValue']:
        log('Total value: %s' % format(round(sum(g[9] for g in D['groups'])), ','))
    if D['asof']:
        log('Latest lor_last_updated: %s' % dt.datetime.fromtimestamp(D['asof'] / 1000).strftime('%d %b %Y %H:%M'))
    log('Columns kept for drill-down: %d of %d' % (len(D['keep']), len(KEEP)))
    missing = [k for k in KEEP if k not in D['keep']]
    if missing:
        log('  (not in this file: %s)' % ', '.join(missing))
    log('Parts: %d, %.1f MB compressed' % (len(parts), sum(len(p['blob']) for p in parts) / 1048576))


def prune_downloads(folder, keep_days):
    cutoff = time.time() - keep_days * 86400
    for f in os.listdir(folder):
        p = os.path.join(folder, f)
        if f.lower().endswith('.csv') and os.path.isfile(p) and os.path.getmtime(p) < cutoff:
            try:
                os.remove(p)
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser(description='Refresh the B2B Pendency dashboard from Zoho Analytics.')
    ap.add_argument('--csv', help='use this CSV instead of exporting from Zoho')
    ap.add_argument('--dry-run', action='store_true', help='export and build, but publish nothing')
    ap.add_argument('--download-only', action='store_true', help='only export the CSV from Zoho')
    ap.add_argument('--keep', type=int, help='uploads to keep in Supabase (default 2, like the dashboard)')
    ap.add_argument('--clean-orphans', action='store_true',
                    help='also delete leftover upload folders no upload record uses (never remarks/)')
    ap.add_argument('--zoho-setup', metavar='CODE', help='one-time: swap a Zoho Self Client code for a refresh token')
    ap.add_argument('--zoho-list', action='store_true', help='list the views in the Zoho workspace')
    ap.add_argument('--zoho-view-info', metavar='VIEW_ID', help='show a Zoho view and the tables it is built on')
    ap.add_argument('--scheduled', action='store_true', help=argparse.SUPPRESS)  # used by run_refresh.bat
    a = ap.parse_args()

    cfg = load_config()
    if a.zoho_setup:
        Zoho(cfg).setup(a.zoho_setup)
        return
    if a.zoho_list:
        Zoho(cfg).list_views()
        return
    if a.zoho_view_info:
        Zoho(cfg).view_info(a.zoho_view_info)
        return

    start_log_file()
    log('B2B pendency refresh started%s' % (' (dry run)' if a.dry_run else ''))
    started = time.time()
    if a.csv:
        csv_path = a.csv
        if not os.path.exists(csv_path):
            sys.exit('File not found: ' + csv_path)
    else:
        dl = cget(cfg, 'run', 'download_dir', os.path.join(HERE, 'downloads'))
        os.makedirs(dl, exist_ok=True)
        csv_path = os.path.join(dl, 'b2b_pendency_%s.csv' % time.strftime('%Y%m%d_%H%M'))
        Zoho(cfg).export_csv(csv_path)
        prune_downloads(dl, int(cget(cfg, 'run', 'keep_downloads_days', '7')))
        if a.download_only:
            return

    log('Building dashboard data from %s…' % csv_path)
    D = build(csv_path)
    if not D['N']:
        sys.exit('The file has a header but no data rows. Nothing published.')
    min_rows = int(cget(cfg, 'run', 'min_rows', '1000'))
    parts = make_parts(D)
    summary(D, parts)
    if D['N'] < min_rows:
        sys.exit('Only %d rows (min_rows is %d). Not publishing, in case the export is incomplete.' % (D['N'], min_rows))

    supa = Supa(cfg)
    if a.dry_run:
        log('Dry run: nothing published.')
        try:
            latest = supa.uploads(0, 1)
            if latest:
                log('Dashboard currently shows: %s (%s rows), uploaded %s' % (
                    latest[0].get('file_name'), latest[0].get('row_count'), latest[0].get('created_at')))
            else:
                log('Dashboard currently has no upload.')
            if a.clean_orphans:
                clean_orphans(supa, dry_run=True)
        except Exception as e:
            log('Could not read Supabase: %s' % e)
        return

    keep = a.keep or int(cget(cfg, 'run', 'keep_uploads', str(KEEP_UPLOADS)))
    folder, total = publish(supa, D, parts, keep)
    n = cleanup_old(supa, max(1, keep))
    log('Old uploads removed: %d' % n)
    if a.clean_orphans:
        clean_orphans(supa, dry_run=False)
    supa.log_activity(cget(cfg, 'run', 'activity_email', 'auto-refresh-script'),
                      cget(cfg, 'run', 'activity_name', 'Auto refresh (script)'),
                      {'file': D['file'], 'rows': D['N'], 'mb': round(total / 1048576, 1), 'source': 'refresh_b2b.py'})
    log('Done in %ds. Everyone sees the new data the next time they open the dashboard.' % (time.time() - started))


if __name__ == '__main__':
    main()
