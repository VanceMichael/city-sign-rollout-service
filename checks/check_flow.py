"""指路牌改版业务服务的可复现检查。

启动协作方协议回放与业务服务（均用临时状态文件），按合成资料走完整改版流程：
纠错→术语改版→译审→制作（含印厂超时查明）→现场安装→导向链启用→紧急拆牌→费用分账。
用法：python3 checks/check_flow.py
"""
import json
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
D1 = '1' * 64
D2 = '2' * 64
D3 = '3' * 64
D4 = '4' * 64

_step = 0


def check(name, cond, info=''):
    global _step
    _step += 1
    if not cond:
        raise AssertionError(f'检查失败: {name} {info}')
    print(f'  ok {_step:02d} {name}')


def start(cmd):
    proc = subprocess.Popen([sys.executable, *cmd], stdout=subprocess.PIPE, text=True)
    line = json.loads(proc.stdout.readline())
    return proc, f"http://127.0.0.1:{line['port']}"


def call(base, method, path, body=None):
    raw = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=raw, method=method,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def main():
    catalog = json.loads((ROOT / 'data/catalog.json').read_text())
    with tempfile.TemporaryDirectory() as temp:
        partner, pbase = start([str(ROOT / 'partner/server.py'), '--port', '0',
                                '--state', str(Path(temp) / 'partner.sqlite3')])
        svc, base = start([str(ROOT / 'service/app.py'), '--port', '0',
                           '--db', str(Path(temp) / 'service.sqlite3'), '--partner', pbase])
        try:
            run(base, catalog)
            svc.terminate()
            svc.wait(timeout=5)
            svc.stdout.close()
            print('-- 重启业务服务（同一状态文件），验证记录保留并可继续办理 --')
            svc, base = start([str(ROOT / 'service/app.py'), '--port', '0',
                               '--db', str(Path(temp) / 'service.sqlite3'), '--partner', pbase])
            after_restart(base)
        finally:
            for proc in (svc, partner):
                proc.terminate()
                proc.wait(timeout=5)
                proc.stdout.close()
    print(f'全部 {_step} 项检查通过')


def run(base, catalog):
    s, _ = call(base, 'GET', '/health')
    check('业务服务存活', s == 200)

    principals = dict(catalog['principals'])
    principals.update({'duty-A': 'duty-officer', 'patrol-A': 'reporter'})
    for pid, role in principals.items():
        s, _ = call(base, 'POST', '/api/principals', {'id': pid, 'role': role})
    check('演练身份登记', s == 201)

    for pos in ('place-A', 'place-B', 'place-C'):
        rec = next(r for r in catalog['records'] if r['id'] == pos)
        s, _ = call(base, 'POST', '/api/positions',
                    {'actor': 'duty-A', 'id': pos, 'junction': rec['junction'], 'exit': rec['exit']})
    check('路口位置登记', s == 201)

    s, t1 = call(base, 'POST', '/api/terms',
                 {'actor': 'naming-A', 'id': 'term-A1', 'destination': 'terminal-east',
                  'language': 'en', 'context': 'wayfinding', 'text': 'East Terminal'})
    check('名称主管核准初版术语', s == 201 and t1['revision'] == 1)

    s, r1 = call(base, 'POST', '/api/reports',
                 {'actor': 'citizen-A', 'kind': 'citizen_correction', 'position': 'place-A',
                  'text': '英文译名建议改为 Eastern Terminal'})
    s, r2 = call(base, 'POST', '/api/reports',
                 {'actor': 'patrol-A', 'kind': 'patrol', 'position': 'place-B',
                  'text': '巡查发现 J2 出口牌仍是旧译名'})
    s, terms = call(base, 'GET', '/api/terms?destination=terminal-east&status=active')
    check('纠错与巡查只形成记录，不改官方名称',
          r1['status'] == 'open' and terms['terms'][0]['text'] == 'East Terminal')

    s, _ = call(base, 'POST', '/api/faces',
                {'actor': 'translator-A', 'id': 'face-A-r1', 'position': 'place-A',
                 'language': 'en', 'text': 'East Terminal', 'graphic_digest': D1,
                 'arrow': 'straight', 'term_ids': ['term-A1']})
    s, _ = call(base, 'POST', '/api/faces/face-A-r1/approve',
                {'actor': 'translator-A', 'text': 'East Terminal', 'graphic_digest': D2,
                 'term_ids': ['term-A1']})
    check('译审摘要与牌面不符被拒绝', s == 409)
    s, apv_old = call(base, 'POST', '/api/faces/face-A-r1/approve',
                      {'actor': 'translator-A', 'id': 'apv-old', 'text': 'East Terminal',
                       'graphic_digest': D1, 'term_ids': ['term-A1']})
    check('译审批准绑定牌面文字+摘要+术语依据', s == 201)

    s, b1 = call(base, 'POST', '/api/batches',
                 {'actor': 'printer-A', 'id': 'batch-1',
                  'items': [{'id': 'item-old', 'face_id': 'face-A-r1', 'approval_id': 'apv-old',
                             'physical_id': 'board-A-old', 'fee_fen': 4000}]})
    check('批次可包含单块并指定实物ID', s == 201)
    call(base, 'POST', '/api/items/item-old/accept', {'actor': 'printer-A'})
    s, pr = call(base, 'POST', '/api/items/item-old/print',
                 {'actor': 'printer-A', 'via': 'partner', 'command_id': 'print-old'})
    check('印厂受理超时(504)记为结果不明而非未开印',
          s == 200 and pr['partner_status'] == 504 and pr['status'] == 'print_unknown')
    s, _ = call(base, 'POST', '/api/items/item-old/withdraw', {'actor': 'printer-A'})
    check('结果不明的单块不能当作未开印撤回', s == 409)
    s, rec = call(base, 'POST', '/api/items/item-old/reconcile', {'actor': 'printer-A'})
    check('按原流水第一次查明仍是 pending', s == 200 and rec['status'] == 'print_unknown')
    s, rec = call(base, 'POST', '/api/items/item-old/reconcile', {'actor': 'printer-A'})
    check('按原流水查明已开印(PRESS-1)',
          s == 200 and rec['status'] == 'printing' and rec['observation']['production_ref'] == 'PRESS-1')

    s, t2 = call(base, 'POST', '/api/terms',
                 {'actor': 'naming-A', 'id': 'term-A2', 'destination': 'terminal-east',
                  'language': 'en', 'context': 'wayfinding', 'text': 'Eastern Terminal'})
    impact = t2['impact']
    check('术语改版：旧批准失效、牌面待重确认、已开印实物形成处置',
          s == 201 and 'apv-old' in impact['invalidated_approvals']
          and 'face-A-r1' in impact['needs_reconfirm_faces']
          and len(impact['produced_disposals']) == 1)
    disp1 = impact['produced_disposals'][0]

    s, _ = call(base, 'POST', '/api/items/item-old/withdraw', {'actor': 'printer-A'})
    check('已开印的牌不能撤回', s == 409)
    s, cancel = call(base, 'POST', '/api/items/item-old/cancel-print',
                     {'actor': 'printer-A', 'command_id': 'cancel-old'})
    check('印厂确认已开印拒绝取消，只能报废/改制/接收', s == 409)
    s, _ = call(base, 'POST', '/api/items/item-old/deliver', {'actor': 'printer-A'})
    check('已开印实物交付后登记实物身份', s == 200)
    s, _ = call(base, 'POST', '/api/items/item-old/receive', {'actor': 'duty-A'})
    check('批准失效的制作不能进入正常接收结算', s == 409)

    for fid, digest, arrow in (('face-A-r2', D2, 'right'), ('face-B-r2', D3, 'left'),
                               ('face-B-mirror', D4, 'right')):
        call(base, 'POST', '/api/faces',
             {'actor': 'translator-A', 'id': fid, 'position': 'place-B' if 'B' in fid else 'place-A',
              'language': 'en', 'text': 'Eastern Terminal', 'graphic_digest': digest,
              'arrow': arrow, 'term_ids': ['term-A2']})
        call(base, 'POST', f'/api/faces/{fid}/approve',
             {'actor': 'translator-A', 'id': 'apv-' + fid, 'text': 'Eastern Terminal',
              'graphic_digest': digest, 'term_ids': ['term-A2']})
    s, _ = call(base, 'POST', '/api/batches',
                {'actor': 'printer-A', 'items': [
                    {'face_id': 'face-B-mirror', 'approval_id': 'apv-face-B-r2'}]})
    check('一处批准不能搬到箭头方向不同的另一块牌', s == 409)

    s, b2 = call(base, 'POST', '/api/batches',
                 {'actor': 'printer-A', 'id': 'batch-2',
                  'items': [{'id': 'item-A', 'face_id': 'face-A-r2', 'approval_id': 'apv-face-A-r2',
                             'physical_id': 'board-A-new', 'fee_fen': 5000},
                            {'id': 'item-B', 'face_id': 'face-B-r2', 'approval_id': 'apv-face-B-r2',
                             'physical_id': 'board-B-new', 'fee_fen': 5000}]})
    check('新译名批次创建', s == 201)
    call(base, 'POST', '/api/items/item-B/accept', {'actor': 'printer-A'})
    s, pr = call(base, 'POST', '/api/items/item-B/print',
                 {'actor': 'printer-A', 'via': 'partner', 'command_id': 'print-new'})
    check('印厂受理(202)', s == 200 and pr['status'] == 'print_sent')
    s, pr2 = call(base, 'POST', '/api/items/item-B/print',
                  {'actor': 'printer-A', 'via': 'partner'})
    check('重复开印沿用同一流水不多印', s == 200 and pr2['print_command_id'] == 'print-new')
    s, rec = call(base, 'POST', '/api/items/item-B/reconcile', {'actor': 'printer-A'})
    check('查明已交付(PRESS-2)', s == 200 and rec['status'] == 'delivered')
    s, rcv = call(base, 'POST', '/api/items/item-B/receive', {'actor': 'duty-A'})
    check('核实接收并确认实收费用', s == 200 and rcv['fee_fen'] == 5000)

    call(base, 'POST', '/api/items/item-A/accept', {'actor': 'printer-A'})
    call(base, 'POST', '/api/items/item-A/print',
         {'actor': 'printer-A', 'production_ref': 'PRESS-9'})
    s, dup = call(base, 'POST', '/api/items/item-A/print',
                  {'actor': 'printer-A', 'production_ref': 'PRESS-9'})
    check('同一生产流水重复回报不重复计', s == 200 and dup.get('duplicate'))
    call(base, 'POST', '/api/items/item-A/deliver', {'actor': 'printer-A'})
    call(base, 'POST', '/api/items/item-A/receive', {'actor': 'duty-A'})

    s, b3 = call(base, 'POST', '/api/batches',
                 {'actor': 'printer-A', 'id': 'batch-3',
                  'items': [{'id': 'item-m1', 'face_id': 'face-B-mirror',
                             'approval_id': 'apv-face-B-mirror', 'physical_id': 'board-B-m1'},
                            {'id': 'item-m2', 'face_id': 'face-B-mirror',
                             'approval_id': 'apv-face-B-mirror', 'physical_id': 'board-B-m2'}]})
    call(base, 'POST', '/api/items/item-m1/accept', {'actor': 'printer-A'})
    s, w = call(base, 'POST', '/api/items/item-m1/withdraw', {'actor': 'printer-A'})
    check('未开印的单块可撤回', s == 200 and w['status'] == 'withdrawn')
    s, rj = call(base, 'POST', '/api/items/item-m2/reject', {'actor': 'printer-A'})
    check('未开印的单块可退件', s == 200 and rj['status'] == 'rejected')

    for rid, positions in (('route-main', ['place-A', 'place-B']), ('route-other', ['place-C'])):
        call(base, 'POST', '/api/routes',
             {'actor': 'duty-A', 'id': rid, 'destination': 'terminal-east', 'positions': positions})
    s, rt = call(base, 'GET', '/api/routes/route-main')
    check('新牌未装好时导向链不连续', s == 200 and not rt['continuous'])

    call(base, 'POST', '/api/physicals',
         {'actor': 'site-A', 'id': 'temporary-B', 'kind': 'temp', 'position': 'place-B',
          'text': 'Eastern Terminal'})
    s, _ = call(base, 'POST', '/api/field-actions',
                {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'install_temp',
                 'physical_id': 'temporary-B', 'idempotency_key': 'K-TB'})
    check('临时指引经现场确认后在位', s == 201)
    s, rt = call(base, 'GET', '/api/routes/route-main')
    check('仅有临时指引衔接的路口可连通，缺的位置仍断路',
          rt['positions'][1]['guidance'] == 'temp' and not rt['continuous'])

    for wid, phys, apv, exp in (('wo-A', 'board-A-new', 'apv-face-A-r2', '2027-01-01T00:00:00+08:00'),
                                ('wo-B', 'board-B-new', 'apv-face-B-r2', '2027-01-01T00:00:00+08:00'),
                                ('wo-old', 'board-A-old', 'apv-old', '2026-01-01T00:00:00+08:00')):
        call(base, 'POST', '/api/work-orders',
             {'actor': 'duty-A', 'id': wid, 'physical_id': phys, 'approval_id': apv,
              'installer': 'installer-A', 'expires_at': exp})
    s, ia = call(base, 'POST', '/api/field-actions',
                 {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'install_new',
                  'physical_id': 'board-A-new', 'work_order_id': 'wo-A',
                  'idempotency_key': 'K-A1', 'fee_fen': 800, 'photo_digest': D2})
    check('新牌按有效工单安装在位', s == 201 and ia['state'] == 'in_place')
    s, dup = call(base, 'POST', '/api/field-actions',
                  {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'install_new',
                   'physical_id': 'board-A-new', 'work_order_id': 'wo-A',
                   'idempotency_key': 'K-A1', 'fee_fen': 800})
    check('同一实物重复回报不重复计费', s == 200 and dup.get('duplicate'))
    call(base, 'POST', '/api/field-actions',
         {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'install_new',
          'physical_id': 'board-B-new', 'work_order_id': 'wo-B',
          'idempotency_key': 'K-B1', 'fee_fen': 800})
    call(base, 'POST', '/api/field-actions',
         {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'remove',
          'physical_id': 'temporary-B', 'idempotency_key': 'K-RMT'})
    s, old = call(base, 'POST', '/api/field-actions',
                  {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'install_new',
                   'physical_id': 'board-A-old', 'work_order_id': 'wo-old',
                   'idempotency_key': 'K-old', 'fee_fen': 300})
    check('过期工单装上的牌登记为待处置而非启用',
          s == 201 and old['state'] == 'installed_pending_disposal' and old['disposal'])
    disp2 = old['disposal']

    s, en = call(base, 'POST', '/api/routes/route-main/enable', {'actor': 'duty-A'})
    check('关键路口连续后值班人启用导向链', s == 200 and en['status'] == 'enabled')
    s, _ = call(base, 'POST', '/api/routes/route-other/enable', {'actor': 'duty-A'})
    check('不连续的替代路径不能启用', s == 409)
    call(base, 'POST', '/api/physicals',
         {'actor': 'site-A', 'id': 'temporary-C', 'kind': 'temp', 'position': 'place-C',
          'text': 'Eastern Terminal'})
    call(base, 'POST', '/api/field-actions',
         {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'install_temp',
          'physical_id': 'temporary-C', 'idempotency_key': 'K-TC'})
    s, en2 = call(base, 'POST', '/api/routes/route-other/enable', {'actor': 'duty-A'})
    check('替代路径衔接后独立启用', s == 200 and en2['status'] == 'enabled')

    s, em = call(base, 'POST', '/api/field-actions',
                 {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'remove',
                  'physical_id': 'board-A-new', 'idempotency_key': 'K-EM1',
                  'detail': 'emergency'})
    check('紧急拆牌后主导向链重新判定为断路',
          s == 201 and 'route-main' in em['broken_routes'])
    s, ro = call(base, 'GET', '/api/routes/route-other')
    check('独立的替代路径继续可用', ro['route']['status'] == 'enabled')

    call(base, 'POST', '/api/physicals',
         {'actor': 'site-A', 'id': 'temporary-A', 'kind': 'temp', 'position': 'place-A',
          'text': 'Eastern Terminal'})
    call(base, 'POST', '/api/field-actions',
         {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'install_temp',
          'physical_id': 'temporary-A', 'idempotency_key': 'K-TA'})
    s, en3 = call(base, 'POST', '/api/routes/route-main/enable', {'actor': 'duty-A'})
    check('临时指引衔接后值班人重新启用', s == 200 and en3['status'] == 'enabled')

    call(base, 'POST', '/api/field-actions',
         {'actor': 'installer-A', 'confirmer': 'site-A', 'kind': 'remove',
          'physical_id': 'board-A-old', 'idempotency_key': 'K-RO'})
    call(base, 'POST', '/api/reports',
         {'actor': 'citizen-A', 'kind': 'citizen_correction', 'position': 'place-A',
          'text': '返工期间又收到更正：J1 出口译名再核对'})
    s, phys = call(base, 'GET', '/api/physicals/board-A-old')
    check('返工期间的新更正不会把已拆旧牌恢复在位', phys['physical']['state'] == 'removed')

    for disp in (disp1, disp2):
        s, _ = call(base, 'POST', f'/api/disposals/{disp}/confirm', {'actor': 'finance-A'})
    s, en_settle = call(base, 'GET', '/api/fees/settlement?settlement=enablement')
    s, dis_settle = call(base, 'GET', '/api/fees/settlement?settlement=disposal')
    check('启用结算只含核实接收的制作与安装',
          en_settle['total_fen'] == 5000 + 5000 + 800 + 800)
    check('失效但已制作的费用经独立处置确认',
          dis_settle['total_fen'] == 4000 + 300)

    s, hub = call(base, 'GET', '/api/hubs/status')
    status_by_route = {r['id']: r['status'] for r in hub['routes']}
    check('枢纽视图：旅客当前可用指引',
          status_by_route == {'route-main': 'enabled', 'route-other': 'enabled'})
    check('枢纽视图：未闭合改版原因可查',
          len(hub['unclosed']['open_reports']) == 3
          and 'face-A-r1' in hub['unclosed']['faces_needs_reconfirm'])

    s, f1 = call(base, 'GET', '/api/faces/face-A-r1')
    check('单牌下一步：待译审重新确认', f1['next_step']['role'] == 'translation-review')
    s, f2 = call(base, 'GET', '/api/faces/face-B-r2')
    check('单牌下一步：已装牌待值班人评估', f2['next_step']['role'] == 'duty-officer')


def after_restart(base):
    s, hub = call(base, 'GET', '/api/hubs/status')
    check('重启后导向链启用状态保留',
          all(r['status'] == 'enabled' for r in hub['routes']))
    s, rep = call(base, 'POST', '/api/reports',
                  {'actor': 'citizen-A', 'kind': 'citizen_correction', 'position': 'place-C',
                   'text': '新的纠错：J3 出口建议增加箭头'})
    check('可继续加入新的纠错记录', s == 201 and rep['status'] == 'open')


if __name__ == '__main__':
    main()
