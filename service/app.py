"""外语指路牌改版业务办理服务。

标准库实现，覆盖：市民纠错与巡查记录、名称主管术语核准、译审牌面批准、
承制商制作批次、安装现场实物动作、枢纽值班人导向链启用、费用与处置结算。

状态分四类各自保存：审批（术语/牌面批准）、制作（批次单块）、实物在位、对外启用。
"""
import argparse
import json
import sqlite3
import threading
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TZ = timezone(timedelta(hours=8))

SCHEMA = """
CREATE TABLE IF NOT EXISTS principals(id TEXT PRIMARY KEY, role TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS positions(id TEXT PRIMARY KEY, junction TEXT, exit TEXT);
CREATE TABLE IF NOT EXISTS terms(id TEXT PRIMARY KEY, destination TEXT NOT NULL, language TEXT NOT NULL,
    context TEXT NOT NULL, text TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL,
    created_by TEXT, created_at TEXT, supersedes TEXT);
CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY, kind TEXT NOT NULL, reporter TEXT NOT NULL,
    position TEXT, term TEXT, text TEXT, detail TEXT, status TEXT NOT NULL, created_at TEXT);
CREATE TABLE IF NOT EXISTS faces(id TEXT PRIMARY KEY, position TEXT NOT NULL, language TEXT NOT NULL,
    text TEXT NOT NULL, graphic_digest TEXT NOT NULL, arrow TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT);
CREATE TABLE IF NOT EXISTS face_terms(face_id TEXT NOT NULL, term_id TEXT NOT NULL,
    PRIMARY KEY(face_id, term_id));
CREATE TABLE IF NOT EXISTS approvals(id TEXT PRIMARY KEY, face_id TEXT NOT NULL, reviewer TEXT NOT NULL,
    face_text TEXT NOT NULL, graphic_digest TEXT NOT NULL, terms_json TEXT NOT NULL,
    status TEXT NOT NULL, created_at TEXT, invalid_reason TEXT);
CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, manufacturer TEXT NOT NULL, created_at TEXT);
CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, face_id TEXT NOT NULL,
    approval_id TEXT NOT NULL, physical_id TEXT NOT NULL, status TEXT NOT NULL,
    print_command_id TEXT, production_ref TEXT, fee_fen INTEGER NOT NULL DEFAULT 0,
    fee_state TEXT NOT NULL DEFAULT 'none', created_at TEXT);
CREATE TABLE IF NOT EXISTS physicals(id TEXT PRIMARY KEY, kind TEXT NOT NULL, position TEXT NOT NULL,
    face_id TEXT, digest TEXT, text TEXT, state TEXT NOT NULL, installed_by TEXT, confirmed_by TEXT,
    installed_at TEXT, removed_at TEXT);
CREATE TABLE IF NOT EXISTS work_orders(id TEXT PRIMARY KEY, physical_id TEXT NOT NULL, face_id TEXT NOT NULL,
    approval_id TEXT NOT NULL, installer TEXT NOT NULL, expires_at TEXT NOT NULL,
    status TEXT NOT NULL, created_at TEXT);
CREATE TABLE IF NOT EXISTS field_actions(id TEXT PRIMARY KEY, kind TEXT NOT NULL, physical_id TEXT NOT NULL,
    position TEXT NOT NULL, actor TEXT NOT NULL, confirmer TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE, at TEXT NOT NULL,
    fee_fen INTEGER NOT NULL DEFAULT 0, detail TEXT);
CREATE TABLE IF NOT EXISTS routes(id TEXT PRIMARY KEY, destination TEXT NOT NULL, edges_json TEXT NOT NULL,
    positions_json TEXT NOT NULL, status TEXT NOT NULL, enabled_by TEXT, enabled_at TEXT);
CREATE TABLE IF NOT EXISTS disposals(id TEXT PRIMARY KEY, kind TEXT NOT NULL, ref_type TEXT NOT NULL,
    ref_id TEXT NOT NULL, reason TEXT NOT NULL, responsibility TEXT NOT NULL,
    fee_fen INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, created_at TEXT,
    confirmed_by TEXT, confirmed_at TEXT);
CREATE TABLE IF NOT EXISTS fees(id TEXT PRIMARY KEY, item_type TEXT NOT NULL, item_id TEXT NOT NULL,
    amount_fen INTEGER NOT NULL, settlement TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, actor TEXT,
    action TEXT, detail TEXT);
"""

# 制作单块状态：ordered→accepted→print_sent/print_unknown→printing→delivered→received
# 未开印(ordered/accepted)可撤回或退件；已开印只能报废、改制或接收，不能消失。
PRE_PRINT = ('ordered', 'accepted')
PRODUCED = ('print_sent', 'print_unknown', 'printing', 'delivered', 'received')


def now_iso():
    return datetime.now(TZ).isoformat(timespec='seconds')


def new_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Store:
    def __init__(self, path, partner=None):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.partner = partner

    def one(self, q, a=()):
        return self.db.execute(q, a).fetchone()

    def all(self, q, a=()):
        return self.db.execute(q, a).fetchall()

    def run(self, q, a=()):
        self.db.execute(q, a)
        self.db.commit()

    def event(self, actor, action, detail):
        self.run('INSERT INTO events(at,actor,action,detail) VALUES(?,?,?,?)',
                 (now_iso(), actor, action, detail))


def require_role(st, actor, *roles):
    if not actor:
        raise ApiError(400, '缺少 actor 字段')
    p = st.one('SELECT role FROM principals WHERE id=?', (actor,))
    if not p:
        raise ApiError(403, f'未登记的身份: {actor}')
    if p['role'] not in roles:
        raise ApiError(403, f"身份 {actor}（{p['role']}）无权办理，需要 {'/'.join(roles)}")
    return p['role']


def must(st, table, rid, label):
    row = st.one(f'SELECT * FROM {table} WHERE id=?', (rid,))
    if not row:
        raise ApiError(404, f'{label}不存在: {rid}')
    return row


# ---------------------------------------------------------------- 术语

def apply_term_withdrawal(st, term_id, at):
    """术语撤回的影响：仅波及引用该词的批准；未制作牌面重新确认，
    已制作实物形成处置事项并标明责任；已启用导向链重新判定。"""
    impact = {'invalidated_approvals': [], 'needs_reconfirm_faces': [],
              'withdrawn_items': [], 'produced_disposals': [], 'broken_routes': []}
    for a in st.all("SELECT * FROM approvals WHERE status='active'"):
        if term_id not in json.loads(a['terms_json']):
            continue  # 未用该词的牌面不一并作废
        st.run("UPDATE approvals SET status='invalidated', invalid_reason=? WHERE id=?",
               (f'依据术语 {term_id} 已撤回', a['id']))
        impact['invalidated_approvals'].append(a['id'])
        st.run("UPDATE faces SET status='needs_reconfirm' WHERE id=?", (a['face_id'],))
        impact['needs_reconfirm_faces'].append(a['face_id'])
        st.run("UPDATE work_orders SET status='closed' WHERE approval_id=? AND status='open'", (a['id'],))
        for item in st.all('SELECT * FROM items WHERE approval_id=?', (a['id'],)):
            if item['status'] in PRE_PRINT:
                st.run("UPDATE items SET status='withdrawn' WHERE id=?", (item['id'],))
                impact['withdrawn_items'].append(item['id'])
            elif item['status'] in PRODUCED and item['fee_state'] != 'disposal_pending':
                batch = st.one('SELECT manufacturer FROM batches WHERE id=?', (item['batch_id'],))
                did = new_id('disp')
                st.run('INSERT INTO disposals VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       (did, 'invalid_produced', 'item', item['id'],
                        f'术语 {term_id} 撤回时该牌已开印或已交付，批准失效但实物已产生',
                        batch['manufacturer'], item['fee_fen'], 'open', at, None, None))
                if item['status'] == 'received':
                    st.run("UPDATE fees SET state='void' WHERE item_type='production' AND item_id=?",
                           (item['id'],))
                st.run("UPDATE items SET fee_state='disposal_pending' WHERE id=?", (item['id'],))
                impact['produced_disposals'].append(did)
    impact['broken_routes'] = refresh_routes(st)
    return impact


def post_term(st, body, _):
    require_role(st, body.get('actor'), 'term-authority')
    for f in ('destination', 'language', 'context', 'text'):
        if not body.get(f):
            raise ApiError(400, f'缺少字段 {f}')
    at = body.get('at') or now_iso()
    prev = st.one("SELECT * FROM terms WHERE destination=? AND language=? AND context=? AND status='active'",
                  (body['destination'], body['language'], body['context']))
    tid = body.get('id') or new_id('term')
    if st.one('SELECT id FROM terms WHERE id=?', (tid,)):
        raise ApiError(409, f'术语ID已存在: {tid}')
    revision = (prev['revision'] + 1) if prev else 1
    if prev:
        st.run("UPDATE terms SET status='withdrawn' WHERE id=?", (prev['id'],))
    st.run('INSERT INTO terms VALUES(?,?,?,?,?,?,?,?,?,?)',
           (tid, body['destination'], body['language'], body['context'], body['text'],
            revision, 'active', body['actor'], at, prev['id'] if prev else None))
    impact = apply_term_withdrawal(st, prev['id'], at) if prev else None
    st.event(body['actor'], 'term.revise', f'{tid} 取代 {prev["id"] if prev else "无"}')
    return 201, {'id': tid, 'revision': revision, 'status': 'active',
                 'supersedes': prev['id'] if prev else None, 'impact': impact}


def post_term_withdraw(st, body, _):
    require_role(st, body.get('actor'), 'term-authority')
    term = must(st, 'terms', body.get('term_id', ''), '术语')
    if term['status'] != 'active':
        raise ApiError(409, '仅现行术语可撤回')
    at = body.get('at') or now_iso()
    st.run("UPDATE terms SET status='withdrawn' WHERE id=?", (term['id'],))
    impact = apply_term_withdrawal(st, term['id'], at)
    st.event(body['actor'], 'term.withdraw', term['id'])
    return 200, {'id': term['id'], 'status': 'withdrawn', 'impact': impact}


def list_terms(st, q):
    sql, args = 'SELECT * FROM terms WHERE 1=1', []
    for f in ('destination', 'language', 'context', 'status'):
        if q.get(f):
            sql += f' AND {f}=?'
            args.append(q[f])
    return 200, {'terms': [dict(r) for r in st.all(sql, args)]}


# ---------------------------------------------------------------- 纠错与巡查

def post_report(st, body, _):
    require_role(st, body.get('actor'), 'reporter')
    if body.get('kind') not in ('citizen_correction', 'patrol'):
        raise ApiError(400, 'kind 须为 citizen_correction 或 patrol')
    if not body.get('text'):
        raise ApiError(400, '缺少字段 text')
    rid = body.get('id') or new_id('rep')
    st.run('INSERT INTO reports VALUES(?,?,?,?,?,?,?,?,?)',
           (rid, body['kind'], body['actor'], body.get('position'), body.get('term'),
            body['text'], body.get('detail'), 'open', body.get('at') or now_iso()))
    st.event(body['actor'], 'report.file', rid)
    # 报错只形成记录，不直接改动官方名称
    return 201, {'id': rid, 'status': 'open'}


def list_reports(st, q):
    sql, args = 'SELECT * FROM reports WHERE 1=1', []
    if q.get('status'):
        sql += ' AND status=?'
        args.append(q['status'])
    return 200, {'reports': [dict(r) for r in st.all(sql, args)]}


# ---------------------------------------------------------------- 牌面与译审

def post_face(st, body, _):
    require_role(st, body.get('actor'), 'translation-review')
    for f in ('position', 'language', 'text', 'graphic_digest', 'arrow', 'term_ids'):
        if not body.get(f):
            raise ApiError(400, f'缺少字段 {f}')
    must(st, 'positions', body['position'], '路口位置')
    for tid in body['term_ids']:
        term = must(st, 'terms', tid, '术语')
        if term['status'] != 'active':
            raise ApiError(409, f'术语不是现行版本: {tid}')
    fid = body.get('id') or new_id('face')
    if st.one('SELECT id FROM faces WHERE id=?', (fid,)):
        raise ApiError(409, f'牌面ID已存在: {fid}')
    st.run('INSERT INTO faces VALUES(?,?,?,?,?,?,?,?)',
           (fid, body['position'], body['language'], body['text'], body['graphic_digest'],
            body['arrow'], 'draft', body.get('at') or now_iso()))
    for tid in body['term_ids']:
        st.run('INSERT INTO face_terms VALUES(?,?)', (fid, tid))
    return 201, {'id': fid, 'status': 'draft'}


def post_approval(st, body, m):
    require_role(st, body.get('actor'), 'translation-review')
    face = must(st, 'faces', m[0], '牌面')
    # 批准必须指向具体牌面文字、图形文件摘要和术语依据
    if body.get('text') != face['text'] or body.get('graphic_digest') != face['graphic_digest']:
        raise ApiError(409, '批准的文字或图形摘要与登记牌面不符')
    face_terms = {r['term_id'] for r in st.all('SELECT term_id FROM face_terms WHERE face_id=?', (face['id'],))}
    new_terms = set(body.get('term_ids') or [])
    if new_terms != face_terms:
        if face['status'] != 'needs_reconfirm':
            raise ApiError(409, '术语依据与牌面登记不一致')
        for tid in new_terms:  # 术语改版后按现行术语重新确认牌面
            term = must(st, 'terms', tid, '术语')
            if term['status'] != 'active':
                raise ApiError(409, f'术语不是现行版本: {tid}')
        st.run('DELETE FROM face_terms WHERE face_id=?', (face['id'],))
        for tid in new_terms:
            st.run('INSERT INTO face_terms VALUES(?,?)', (face['id'], tid))
        face_terms = new_terms
    for tid in face_terms:
        term = st.one('SELECT status FROM terms WHERE id=?', (tid,))
        if term['status'] != 'active':
            raise ApiError(409, f'依据术语已撤回，需按现行术语重新登记牌面: {tid}')
    aid = body.get('id') or new_id('apv')
    st.run('INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?)',
           (aid, face['id'], body['actor'], face['text'], face['graphic_digest'],
            json.dumps(sorted(face_terms)), 'active', body.get('at') or now_iso(), None))
    st.run("UPDATE faces SET status='approved' WHERE id=?", (face['id'],))
    st.event(body['actor'], 'face.approve', f'{face["id"]} → {aid}')
    return 201, {'id': aid, 'face_id': face['id'], 'status': 'active'}


def face_detail(st, m):
    face = must(st, 'faces', m[0], '牌面')
    approvals = [dict(r) for r in st.all('SELECT * FROM approvals WHERE face_id=?', (face['id'],))]
    items = [dict(r) for r in st.all('SELECT * FROM items WHERE face_id=?', (face['id'],))]
    physicals = [dict(r) for r in st.all('SELECT * FROM physicals WHERE face_id=?', (face['id'],))]
    terms = [r['term_id'] for r in st.all('SELECT term_id FROM face_terms WHERE face_id=?', (face['id'],))]
    return 200, {'face': dict(face), 'term_ids': terms, 'approvals': approvals,
                 'items': items, 'physicals': physicals, 'next_step': next_step(st, face)}


def next_step(st, face):
    if face['status'] == 'draft':
        return {'todo': '译审人员批准牌面（文字、图形摘要、术语依据）', 'role': 'translation-review'}
    if face['status'] == 'needs_reconfirm':
        return {'todo': '术语已改版，译审人员依据现行术语重新确认牌面', 'role': 'translation-review'}
    item = st.one('SELECT * FROM items WHERE face_id=? ORDER BY created_at DESC', (face['id'],))
    if not item or item['status'] in ('withdrawn', 'rejected', 'scrapped'):
        return {'todo': '承制商纳入批次接单制作', 'role': 'printer'}
    step = {'ordered': ('承制商确认接单', 'printer'), 'accepted': ('承制商开印', 'printer'),
            'print_sent': ('按原流水查询印厂观测', 'printer'),
            'print_unknown': ('受理结果不明，按原生产流水查明，不得重发新单', 'printer'),
            'printing': ('承制商交付', 'printer'),
            'delivered': ('枢纽核实接收并确认实收费用', 'duty-officer'),
            'received': ('值班人派安装工单', 'duty-officer')}
    if item['status'] in step:
        todo, role = step[item['status']]
        return {'todo': todo, 'role': role, 'item': item['id']}
    phys = st.one("SELECT * FROM physicals WHERE face_id=? AND kind='new' ORDER BY installed_at DESC",
                  (face['id'],))
    if phys:
        if phys['state'] == 'stored':
            return {'todo': '现场安装（施工人+现场确认人）', 'role': 'installer', 'physical': phys['id']}
        if phys['state'] == 'installed_pending_disposal':
            return {'todo': '过期安装待处置，财务确认处置费用', 'role': 'finance', 'physical': phys['id']}
        if phys['state'] == 'in_place':
            return {'todo': '值班人评估导向链连续性并决定是否对外启用', 'role': 'duty-officer',
                    'physical': phys['id']}
    return {'todo': '等待制作', 'role': 'printer'}


# ---------------------------------------------------------------- 制作批次

def post_batch(st, body, _):
    require_role(st, body.get('actor'), 'printer')
    items = body.get('items') or []
    if not items:
        raise ApiError(400, '批次至少包含一块牌')
    bid = body.get('id') or new_id('batch')
    if st.one('SELECT id FROM batches WHERE id=?', (bid,)):
        raise ApiError(409, f'批次ID已存在: {bid}')
    prepared = []
    for spec in items:  # 先整体校验，避免半个批次入库
        face = must(st, 'faces', spec.get('face_id', ''), '牌面')
        apv = must(st, 'approvals', spec.get('approval_id', ''), '批准')
        if apv['face_id'] != face['id']:
            raise ApiError(409, f'批准 {apv["id"]} 属于牌面 {apv["face_id"]}，不能搬到牌面 {face["id"]}')
        if apv['status'] != 'active':
            raise ApiError(409, f'批准已失效: {apv["id"]}')
        pid = spec.get('physical_id') or new_id('board')
        if st.one('SELECT id FROM physicals WHERE id=?', (pid,)) or \
           st.one('SELECT id FROM items WHERE physical_id=?', (pid,)):
            raise ApiError(409, f'实物ID已被占用: {pid}')
        prepared.append((spec, face, pid))
    st.run('INSERT INTO batches VALUES(?,?,?)', (bid, body['actor'], body.get('at') or now_iso()))
    out = []
    for spec, face, pid in prepared:
        iid = spec.get('id') or new_id('item')
        st.run('INSERT INTO items VALUES(?,?,?,?,?,?,?,?,?,?,?)',
               (iid, bid, face['id'], spec['approval_id'], pid, 'ordered', None, None,
                int(spec.get('fee_fen') or 0), 'none', body.get('at') or now_iso()))
        out.append({'id': iid, 'physical_id': pid, 'status': 'ordered'})
    st.event(body['actor'], 'batch.create', bid)
    return 201, {'id': bid, 'items': out}


def get_item(st, iid):
    return must(st, 'items', iid, '制作单块')


def item_op(st, body, m, op):
    item = get_item(st, m[0])
    actor = body.get('actor')
    if op == 'receive':
        require_role(st, actor, 'duty-officer', 'finance')
    else:
        require_role(st, actor, 'printer')
    if op == 'accept':
        if item['status'] != 'ordered':
            raise ApiError(409, f'当前状态 {item["status"]} 不能接单')
        st.run("UPDATE items SET status='accepted' WHERE id=?", (item['id'],))
    elif op in ('reject', 'withdraw'):
        if item['status'] not in PRE_PRINT:
            raise ApiError(409, '已开印的牌不能撤回或退件，只能报废、改制或接收')
        st.run("UPDATE items SET status=? WHERE id=?",
               ('rejected' if op == 'reject' else 'withdrawn', item['id']))
    elif op in ('scrap', 'rework'):
        if item['status'] not in PRODUCED:
            raise ApiError(409, '尚未开印，请使用撤回或退件')
        st.run("UPDATE items SET status=? WHERE id=?", ('scrapped' if op == 'scrap' else 'rework', item['id']))
        if item['status'] == 'received':
            st.run("UPDATE fees SET state='void' WHERE item_type='production' AND item_id=?", (item['id'],))
        did = new_id('disp')
        st.run('INSERT INTO disposals VALUES(?,?,?,?,?,?,?,?,?,?,?)',
               (did, op, 'item', item['id'], body.get('reason') or ('报废' if op == 'scrap' else '改制'),
                actor, int(body.get('fee_fen') or item['fee_fen']), 'open', now_iso(), None, None))
        st.run("UPDATE items SET fee_state='disposal_pending' WHERE id=?", (item['id'],))
        return 200, {'id': item['id'], 'status': op, 'disposal': did}
    elif op == 'print':
        return item_print(st, item, body)
    elif op == 'reconcile':
        return item_reconcile(st, item)
    elif op == 'cancel-print':
        return item_cancel_print(st, item, body)
    elif op == 'deliver':
        if item['status'] != 'printing':
            raise ApiError(409, f'当前状态 {item["status"]} 不能交付')
        st.run("UPDATE items SET status='delivered' WHERE id=?", (item['id'],))
        ensure_physical(st, item)
    elif op == 'receive':
        if item['status'] != 'delivered':
            raise ApiError(409, f'当前状态 {item["status"]} 不能接收')
        apv = st.one('SELECT status FROM approvals WHERE id=?', (item['approval_id'],))
        if apv['status'] != 'active':
            raise ApiError(409, '依据批准已失效，该牌费用须走处置确认，不能进入正常启用结算')
        amount = int(body.get('actual_fee_fen') or item['fee_fen'])
        st.run("UPDATE items SET status='received', fee_state='received' WHERE id=?", (item['id'],))
        st.run('INSERT INTO fees VALUES(?,?,?,?,?,?,?)',
               (new_id('fee'), 'production', item['id'], amount, 'enablement', 'confirmed', now_iso()))
        return 200, {'id': item['id'], 'status': 'received', 'fee_fen': amount}
    st.event(actor, f'item.{op}', item['id'])
    return 200, {'id': item['id'], 'status': st.one('SELECT status FROM items WHERE id=?', (item['id'],))['status']}


def ensure_physical(st, item):
    if st.one('SELECT id FROM physicals WHERE id=?', (item['physical_id'],)):
        return
    face = st.one('SELECT * FROM faces WHERE id=?', (item['face_id'],))
    st.run('INSERT INTO physicals VALUES(?,?,?,?,?,?,?,?,?,?,?)',
           (item['physical_id'], 'new', face['position'], face['id'], face['graphic_digest'],
            face['text'], 'stored', None, None, None, None))


def partner_call(st, path, value=None):
    if not st.partner:
        raise ApiError(400, '未配置印厂协作方地址（--partner）')
    raw = json.dumps(value).encode() if value is not None else None
    req = urllib.request.Request(st.partner + path, data=raw,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, None
    except OSError:
        return None, None  # 超时或连接失败：结果不明，不是"尚未开印"


def item_print(st, item, body):
    if item['status'] not in ('accepted', 'print_sent', 'print_unknown', 'printing'):
        raise ApiError(409, f'当前状态 {item["status"]} 不能开印')
    apv = st.one('SELECT status FROM approvals WHERE id=?', (item['approval_id'],))
    if apv['status'] != 'active':
        raise ApiError(409, '依据批准已失效，禁止开印')
    if body.get('via') == 'partner':
        face = st.one('SELECT * FROM faces WHERE id=?', (item['face_id'],))
        cid = item['print_command_id'] or body.get('command_id') or new_id('pc')
        st.run('UPDATE items SET print_command_id=? WHERE id=?', (cid, item['id']))
        status, resp = partner_call(st, '/commands', {
            'command_id': cid, 'operation': 'print',
            'request': {'board': item['physical_id'], 'digest': face['graphic_digest']}})
        if status == 202:
            st.run("UPDATE items SET status='print_sent' WHERE id=?", (item['id'],))
        elif status in (504, None):
            # 受理结果不明：按原流水查明，不得当成尚未开印而重发新单
            st.run("UPDATE items SET status='print_unknown' WHERE id=?", (item['id'],))
        else:
            raise ApiError(502, f'印厂拒绝受理: HTTP {status} {resp}')
        return 200, {'id': item['id'], 'print_command_id': cid, 'partner_status': status,
                     'status': st.one('SELECT status FROM items WHERE id=?', (item['id'],))['status']}
    ref = body.get('production_ref')
    if not ref:
        raise ApiError(400, '缺少字段 production_ref')
    if item['status'] == 'printing' and item['production_ref'] == ref:
        return 200, {'id': item['id'], 'status': 'printing', 'production_ref': ref, 'duplicate': True}
    st.run("UPDATE items SET status='printing', production_ref=? WHERE id=?", (ref, item['id']))
    st.event(body.get('actor'), 'item.print', f'{item["id"]} → {ref}')
    return 200, {'id': item['id'], 'status': 'printing', 'production_ref': ref}


def item_reconcile(st, item):
    if not item['print_command_id']:
        raise ApiError(409, '该单块没有印厂流水，无需查明')
    status, obs = partner_call(st, '/commands/' + item['print_command_id'])
    if status == 404:
        raise ApiError(409, '印厂流水尚未受理，保持原状等待观测')
    if status != 200:
        raise ApiError(502, f'查询印厂流水失败: HTTP {status}')
    state = obs.get('state')
    if state == 'printing':
        st.run("UPDATE items SET status='printing', production_ref=? WHERE id=?",
               (obs.get('production_ref'), item['id']))
    elif state == 'delivered':
        st.run("UPDATE items SET status='delivered', production_ref=? WHERE id=?",
               (obs.get('production_ref'), item['id']))
        ensure_physical(st, item)
    elif state == 'rejected':
        st.run("UPDATE items SET status='rejected' WHERE id=?", (item['id'],))
    # pending：维持 print_unknown/print_sent，继续按原流水查明
    return 200, {'id': item['id'], 'observation': obs,
                 'status': st.one('SELECT status FROM items WHERE id=?', (item['id'],))['status']}


def item_cancel_print(st, item, body):
    if not item['production_ref']:
        raise ApiError(409, '该单块尚无生产流水号，无法取消印厂生产')
    cid = body.get('command_id') or ('cancel-' + item['id'])
    status, _ = partner_call(st, '/commands', {
        'command_id': cid, 'operation': 'cancel',
        'request': {'production_ref': item['production_ref']}})
    if status not in (202,):
        raise ApiError(502, f'取消请求未被印厂受理: HTTP {status}')
    qstatus, obs = partner_call(st, '/commands/' + cid)
    if qstatus == 200 and obs.get('state') == 'rejected':
        raise ApiError(409, f"印厂拒绝取消：{obs.get('reason')}；已开印的牌只能报废、改制或接收")
    return 200, {'id': item['id'], 'observation': obs}


# ---------------------------------------------------------------- 实物与现场

def post_physical(st, body, _):
    require_role(st, body.get('actor'), 'site-review', 'duty-officer')
    for f in ('id', 'kind', 'position'):
        if not body.get(f):
            raise ApiError(400, f'缺少字段 {f}')
    if body['kind'] not in ('old', 'new', 'temp'):
        raise ApiError(400, 'kind 须为 old/new/temp')
    must(st, 'positions', body['position'], '路口位置')
    if st.one('SELECT id FROM physicals WHERE id=?', (body['id'],)):
        raise ApiError(409, f'实物ID已存在: {body["id"]}')
    state = body.get('state') or ('in_place' if body['kind'] == 'old' else 'stored')
    st.run('INSERT INTO physicals VALUES(?,?,?,?,?,?,?,?,?,?,?)',
           (body['id'], body['kind'], body['position'], body.get('face_id'), body.get('digest'),
            body.get('text'), state, None, None, None, None))
    return 201, {'id': body['id'], 'state': state}


def get_physical(st, m):
    return 200, {'physical': dict(must(st, 'physicals', m[0], '实物牌'))}


def post_work_order(st, body, _):
    require_role(st, body.get('actor'), 'duty-officer')
    for f in ('physical_id', 'installer', 'expires_at'):
        if not body.get(f):
            raise ApiError(400, f'缺少字段 {f}')
    phys = must(st, 'physicals', body['physical_id'], '实物牌')
    wid = body.get('id') or new_id('wo')
    st.run('INSERT INTO work_orders VALUES(?,?,?,?,?,?,?,?)',
           (wid, phys['id'], body.get('face_id') or phys['face_id'],
            body.get('approval_id') or '', body['installer'], body['expires_at'],
            'open', body.get('at') or now_iso()))
    return 201, {'id': wid, 'status': 'open'}


def post_field_action(st, body, _):
    actor = body.get('actor')
    require_role(st, actor, 'installer')
    confirmer = body.get('confirmer')
    if not confirmer or confirmer == actor:
        raise ApiError(400, '每次实物动作需要不同于施工人的现场确认人')
    require_role(st, confirmer, 'site-review', 'duty-officer')
    kind = body.get('kind')
    if kind not in ('remove', 'install_temp', 'install_new'):
        raise ApiError(400, 'kind 须为 remove/install_temp/install_new')
    key = body.get('idempotency_key')
    if not key:
        raise ApiError(400, '缺少字段 idempotency_key')
    dup = st.one('SELECT * FROM field_actions WHERE idempotency_key=?', (key,))
    if dup:  # 同一实物的重复回报只认第一次，不重复计费
        return 200, {'id': dup['id'], 'duplicate': True, 'kind': dup['kind']}
    phys = must(st, 'physicals', body.get('physical_id', ''), '实物牌')
    if body.get('photo_digest') and phys['digest'] and body['photo_digest'] != phys['digest']:
        raise ApiError(409, '照片文件摘要与实物登记摘要不符')
    at = body.get('at') or now_iso()
    fee = int(body.get('fee_fen') or 0)
    aid = new_id('act')
    disposal = None
    if kind == 'install_new':
        if phys['kind'] != 'new':
            raise ApiError(409, 'install_new 仅适用于新制实物牌')
        if phys['state'] != 'stored':
            raise ApiError(409, f'实物当前状态 {phys["state"]} 不能登记新装')
        wo = must(st, 'work_orders', body.get('work_order_id', ''), '安装工单')
        if wo['physical_id'] != phys['id']:
            raise ApiError(409, '工单与实物牌不符')
        apv = st.one('SELECT status FROM approvals WHERE id=?', (wo['approval_id'],))
        expired = datetime.fromisoformat(wo['expires_at']) < datetime.fromisoformat(at)
        if wo['status'] == 'open' and not expired and apv and apv['status'] == 'active':
            st.run("UPDATE physicals SET state='in_place', installed_by=?, confirmed_by=?, installed_at=? "
                   'WHERE id=?', (actor, confirmer, at, phys['id']))
            st.run("UPDATE work_orders SET status='used' WHERE id=?", (wo['id'],))
            if fee:
                st.run('INSERT INTO fees VALUES(?,?,?,?,?,?,?)',
                       (new_id('fee'), 'installation', aid, fee, 'enablement', 'confirmed', at))
        else:
            # 过期工单/失效批准：装上的事实仍登记，形成待处置，不计入启用
            reason = '工单已过期' if expired else '工单不可用或批准已失效'
            st.run("UPDATE physicals SET state='installed_pending_disposal', installed_by=?, "
                   'confirmed_by=?, installed_at=? WHERE id=?', (actor, confirmer, at, phys['id']))
            disposal = new_id('disp')
            st.run('INSERT INTO disposals VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                   (disposal, 'expired_install', 'physical', phys['id'],
                    f'安装时{reason}，实物已装上但未启用', actor, fee, 'open', at, None, None))
    elif kind == 'install_temp':
        if phys['kind'] != 'temp':
            raise ApiError(409, '临时指引须登记为 temp 类实物')
        st.run("UPDATE physicals SET state='in_place', installed_by=?, confirmed_by=?, installed_at=? "
               'WHERE id=?', (actor, confirmer, at, phys['id']))
    else:  # remove：已拆实物保持已拆，任何后续更正都不会把它恢复成在位
        st.run("UPDATE physicals SET state='removed', removed_at=? WHERE id=?", (at, phys['id']))
    st.run('INSERT INTO field_actions VALUES(?,?,?,?,?,?,?,?,?,?)',
           (aid, kind, phys['id'], phys['position'], actor, confirmer, key, at, fee,
            body.get('detail')))
    broken = refresh_routes(st)
    st.event(actor, f'field.{kind}', phys['id'])
    return 201, {'id': aid, 'kind': kind, 'physical': phys['id'],
                 'state': st.one('SELECT state FROM physicals WHERE id=?', (phys['id'],))['state'],
                 'disposal': disposal, 'broken_routes': broken}


# ---------------------------------------------------------------- 导向链

def post_route(st, body, _):
    require_role(st, body.get('actor'), 'duty-officer')
    for f in ('id', 'destination', 'positions'):
        if not body.get(f):
            raise ApiError(400, f'缺少字段 {f}')
    for pid in body['positions']:
        must(st, 'positions', pid, '路口位置')
    if st.one('SELECT id FROM routes WHERE id=?', (body['id'],)):
        raise ApiError(409, f'导向链ID已存在: {body["id"]}')
    st.run('INSERT INTO routes VALUES(?,?,?,?,?,?,?)',
           (body['id'], body['destination'], json.dumps(body.get('edges') or []),
            json.dumps(body['positions']), 'not_ready', None, None))
    refresh_routes(st)
    return 201, {'id': body['id']}


def position_guidance(st, position_id, destination):
    """一个路口当前对旅客有效的指引：同一版目的地称呼的新牌优先，
    其次是经确认的临时指引；旧牌与制作完成品都不算现场可用。"""
    news, temps, olds = [], [], []
    for p in st.all("SELECT * FROM physicals WHERE position=? AND state='in_place'", (position_id,)):
        if p['kind'] == 'new' and p['face_id']:
            apv = st.one("SELECT id FROM approvals WHERE face_id=? AND status='active'", (p['face_id'],))
            term_ok = st.one('SELECT t.id FROM face_terms ft JOIN terms t ON t.id=ft.term_id '
                             "WHERE ft.face_id=? AND t.destination=? AND t.status='active'",
                             (p['face_id'], destination))
            if apv and term_ok:
                news.append(p['id'])
                continue
        if p['kind'] == 'temp' and p['confirmed_by']:
            temps.append(p['id'])
        elif p['kind'] == 'old':
            olds.append(p['id'])
    level = 'new' if news else ('temp' if temps else ('old' if olds else 'none'))
    return level, {'new': news, 'temp': temps, 'old': olds}


def evaluate_route(st, route):
    details, ok = [], True
    for pid in json.loads(route['positions_json']):
        level, boards = position_guidance(st, pid, route['destination'])
        pos = st.one('SELECT junction, exit FROM positions WHERE id=?', (pid,))
        details.append({'position': pid, 'junction': pos['junction'], 'exit': pos['exit'],
                        'guidance': level, 'boards': boards})
        if level not in ('new', 'temp'):
            ok = False
    return ok, details


def refresh_routes(st):
    broken = []
    for r in st.all('SELECT * FROM routes'):
        ok, _ = evaluate_route(st, r)
        if r['status'] == 'enabled' and not ok:
            st.run("UPDATE routes SET status='broken' WHERE id=?", (r['id'],))
            broken.append(r['id'])
        elif r['status'] in ('not_ready', 'ready', 'broken'):
            st.run('UPDATE routes SET status=? WHERE id=?', ('ready' if ok else 'not_ready', r['id']))
    return broken


def get_route(st, m):
    route = must(st, 'routes', m[0], '导向链')
    ok, details = evaluate_route(st, route)
    return 200, {'route': dict(route), 'continuous': ok, 'positions': details}


def post_route_enable(st, body, m):
    require_role(st, body.get('actor'), 'duty-officer')
    route = must(st, 'routes', m[0], '导向链')
    ok, details = evaluate_route(st, route)
    if not ok:
        bad = [d['position'] for d in details if d['guidance'] not in ('new', 'temp')]
        raise ApiError(409, f'导向链不连续，以下路口无现场有效指引: {bad}；制作完成不能替代现场可用')
    st.run("UPDATE routes SET status='enabled', enabled_by=?, enabled_at=? WHERE id=?",
           (body['actor'], body.get('at') or now_iso(), route['id']))
    st.event(body['actor'], 'route.enable', route['id'])
    return 200, {'id': route['id'], 'status': 'enabled', 'positions': details}


# ---------------------------------------------------------------- 处置与费用

def list_disposals(st, q):
    sql, args = 'SELECT * FROM disposals WHERE 1=1', []
    if q.get('status'):
        sql += ' AND status=?'
        args.append(q['status'])
    return 200, {'disposals': [dict(r) for r in st.all(sql, args)]}


def post_disposal_confirm(st, body, m):
    require_role(st, body.get('actor'), 'finance')
    disp = must(st, 'disposals', m[0], '处置事项')
    if disp['status'] != 'open':
        raise ApiError(409, '处置事项已闭合')
    at = body.get('at') or now_iso()
    st.run("UPDATE disposals SET status='confirmed', confirmed_by=?, confirmed_at=? WHERE id=?",
           (body['actor'], at, disp['id']))
    if disp['fee_fen']:
        st.run('INSERT INTO fees VALUES(?,?,?,?,?,?,?)',
               (new_id('fee'), 'disposal', disp['id'], disp['fee_fen'], 'disposal', 'confirmed', at))
    st.event(body['actor'], 'disposal.confirm', disp['id'])
    return 200, {'id': disp['id'], 'status': 'confirmed'}


def fee_settlement(st, q):
    settlement = q.get('settlement', 'enablement')
    rows = st.all("SELECT * FROM fees WHERE settlement=? AND state='confirmed'", (settlement,))
    return 200, {'settlement': settlement,
                 'total_fen': sum(r['amount_fen'] for r in rows),
                 'fees': [dict(r) for r in rows]}


# ---------------------------------------------------------------- 枢纽视图

def hub_status(st, _m):
    routes = []
    for r in st.all('SELECT * FROM routes'):
        ok, details = evaluate_route(st, r)
        routes.append({'id': r['id'], 'destination': r['destination'], 'status': r['status'],
                       'continuous': ok, 'enabled_by': r['enabled_by'], 'positions': details})
    unclosed = {
        'open_reports': [r['id'] for r in st.all("SELECT id FROM reports WHERE status='open'")],
        'faces_needs_reconfirm': [r['id'] for r in st.all(
            "SELECT id FROM faces WHERE status='needs_reconfirm'")],
        'open_disposals': [r['id'] for r in st.all("SELECT id FROM disposals WHERE status='open'")],
        'print_unknown_items': [r['id'] for r in st.all(
            "SELECT id FROM items WHERE status IN ('print_unknown','print_sent')")],
        'broken_routes': [r['id'] for r in st.all("SELECT id FROM routes WHERE status='broken'")],
    }
    return 200, {'routes': routes, 'unclosed': unclosed}


# ---------------------------------------------------------------- 登记与路由

def post_principal(st, body, _):
    if not body.get('id') or not body.get('role'):
        raise ApiError(400, '缺少字段 id/role')
    st.run('INSERT OR REPLACE INTO principals VALUES(?,?)', (body['id'], body['role']))
    return 201, {'id': body['id'], 'role': body['role']}


def post_position(st, body, _):
    require_role(st, body.get('actor'), 'duty-officer')
    if not body.get('id'):
        raise ApiError(400, '缺少字段 id')
    st.run('INSERT OR REPLACE INTO positions VALUES(?,?,?)',
           (body['id'], body.get('junction'), body.get('exit')))
    return 201, {'id': body['id']}


def get_item_view(st, m):
    item = get_item(st, m[0])
    return 200, {'item': dict(item)}


ROUTES = [
    ('POST', r'/api/principals', post_principal),
    ('POST', r'/api/positions', post_position),
    ('POST', r'/api/reports', post_report),
    ('GET', r'/api/reports', list_reports),
    ('POST', r'/api/terms', post_term),
    ('POST', r'/api/terms/withdraw', post_term_withdraw),
    ('GET', r'/api/terms', list_terms),
    ('POST', r'/api/faces', post_face),
    ('POST', r'/api/faces/([^/]+)/approve', post_approval),
    ('GET', r'/api/faces/([^/]+)', face_detail),
    ('POST', r'/api/batches', post_batch),
    ('POST', r'/api/items/([^/]+)/(accept|reject|withdraw|scrap|rework|print|reconcile|cancel-print|deliver|receive)', None),
    ('GET', r'/api/items/([^/]+)', get_item_view),
    ('POST', r'/api/physicals', post_physical),
    ('GET', r'/api/physicals/([^/]+)', get_physical),
    ('POST', r'/api/work-orders', post_work_order),
    ('POST', r'/api/field-actions', post_field_action),
    ('POST', r'/api/routes', post_route),
    ('GET', r'/api/routes/([^/]+)', get_route),
    ('POST', r'/api/routes/([^/]+)/enable', post_route_enable),
    ('GET', r'/api/disposals', list_disposals),
    ('POST', r'/api/disposals/([^/]+)/confirm', post_disposal_confirm),
    ('GET', r'/api/fees/settlement', fee_settlement),
    ('GET', r'/api/hubs/status', hub_status),
]


def dispatch(st, method, path, query, body):
    import re
    for mth, pattern, fn in ROUTES:
        if mth != method:
            continue
        m = re.fullmatch(pattern, path)
        if not m:
            continue
        if path.startswith('/api/items/') and method == 'POST':
            return item_op(st, body or {}, m.groups(), m.group(2))
        if fn is None:
            continue
        if method == 'GET':
            return fn(st, query) if m.groups() == () else fn(st, m.groups())
        return fn(st, body or {}, m.groups())
    raise ApiError(404, '接口不存在')


def make_handler(st):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, value):
            raw = json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

        def handle_request(self, method):
            from urllib.parse import urlparse, parse_qsl
            url = urlparse(self.path)
            query = dict(parse_qsl(url.query))
            body = None
            if method == 'POST':
                length = int(self.headers.get('Content-Length', '0'))
                if length:
                    try:
                        body = json.loads(self.rfile.read(length))
                    except ValueError:
                        return self.reply(400, {'error': '请求体不是合法JSON'})
            try:
                with st.lock:
                    status, value = dispatch(st, method, url.path, query, body)
                self.reply(status, value)
            except ApiError as e:
                self.reply(e.status, {'error': e.message})
            except Exception as e:  # noqa: BLE001
                self.reply(500, {'error': f'服务内部错误: {e}'})

        def do_GET(self):
            if self.path == '/health':
                return self.reply(200, {'status': 'ok', 'mode': '指路牌改版业务办理'})
            self.handle_request('GET')

        def do_POST(self):
            self.handle_request('POST')

    return Handler


def serve(host, port, db_path, partner):
    st = Store(db_path, partner)
    server = ThreadingHTTPServer((host, port), make_handler(st))
    print(json.dumps({'host': host, 'port': server.server_address[1], 'partner': partner},
                     ensure_ascii=False), flush=True)
    server.serve_forever()


if __name__ == '__main__':
    p = argparse.ArgumentParser(description='外语指路牌改版业务办理服务')
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=8770)
    p.add_argument('--db', default='signrev.sqlite3')
    p.add_argument('--partner', default=None, help='印厂协作方协议回放地址，如 http://127.0.0.1:8765')
    a = p.parse_args()
    serve(a.host, a.port, a.db, a.partner)
