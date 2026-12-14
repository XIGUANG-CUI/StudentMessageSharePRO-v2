# -*- coding: utf-8 -*-
"""档案派遣：人才机构字典、区划匹配、批次生成与状态流转。

设计要点：
1. 一县一机构（talent_agency.county_code 唯一）；
2. 匹配按 县 → 市（先 [:4]+99，再 [:4]+00）→ 省（239900 / [:2]+0000）逐级回退；
3. 派遣记录存机构与打印信息快照，历史单据不随字典/配置变化；
4. 按县分批，批次号自动生成：{届}-{县名}-{两位序号}。
"""
import logging
import re
from datetime import datetime

import config
from models.db import get_db, to_local_time

logger = logging.getLogger(__name__)

STATUS_PENDING = '待派遣'
STATUS_SENT = '已派遣'
STATUS_RETURNED = '已退回'
STATUS_INVALID = '已失效'
STATUS_STUDY = '升学'

MATCH_COUNTY = '县级直寄'
MATCH_CITY = '市级代收'
MATCH_PROVINCE = '省级代收'
MATCH_MANUAL = '人工指定'
MATCH_NONE = '未匹配'

LEVEL_LABELS = {1: '省', 2: '市', 3: '县区'}
EXCEL_LEVEL_MAP = {'省': '省', '市、地区': '市', '市': '市', '县（区）': '县区', '县区': '县区'}


# ---------------------------------------------------------------- 基础工具
def norm_code(value):
    """区划代码归一化为 6 位：去非数字、12 位取前 6、4/2 位补齐。"""
    if value is None:
        return ''
    s = re.sub(r'\D', '', str(value))
    if not s:
        return ''
    if len(s) > 6:
        s = s[:6]
    if len(s) == 4:
        s += '00'
    elif len(s) == 2:
        s += '0000'
    return s.zfill(6)


def graduate_year_of(grade):
    """届 = 年级（4 位年份）+ 3；无法解析时退回系统学年。"""
    m = re.search(r'(\d{4})', str(grade or ''))
    if m:
        return str(int(m.group(1)) + 3)
    return str(getattr(config, 'CURRENT_SCHOOL_YEAR', datetime.now().year))


def _group_key(student):
    """学生归县键：县码优先；市辖区/县这类虚级改用市。返回 (code, name)。"""
    county_code = norm_code(student.get('district_county_code'))
    county_name = (student.get('district_county_name') or '').strip()
    city_code = norm_code(student.get('district_city_code'))
    city_name = (student.get('district_city_name') or '').strip()

    if county_code and county_name not in ('市辖区', '县', '省直辖县级行政区划'):
        return county_code, county_name or city_name
    if city_code:
        return city_code, city_name or county_name
    return '', county_name or ''


def _origin_place(student):
    """生源地：县名，缺县取市，缺市取省。"""
    for key in ('district_county_name', 'district_city_name', 'district_province_name'):
        val = (student.get(key) or '').strip()
        if val and val not in ('市辖区', '县'):
            return val
    return (student.get('district_province_name') or '').strip()


def _candidates(student):
    """按优先级生成 (代码, 层级) 候选：县 → 市 → 省。"""
    county_code = norm_code(student.get('district_county_code'))
    city_code = norm_code(student.get('district_city_code'))
    province_code = norm_code(student.get('district_province_code'))

    cands = []
    if county_code:
        cands.append((county_code, '县'))
    base = (county_code or city_code)[:4]
    if base:
        cands.append((base + '99', '市'))
        cands.append((base + '00', '市'))
    if city_code and all(city_code != c for c, _ in cands):
        cands.append((city_code, '市'))
    prov = (province_code or county_code or city_code)[:2]
    if prov:
        cands.append((prov + '9900', '省'))
        cands.append((prov + '0000', '省'))

    seen = set()
    result = []
    for code, level in cands:
        if code and code not in seen:
            seen.add(code)
            result.append((code, level))
    return result


def _match_agency(row, agency_map):
    """在已加载的机构字典里做三级回退，返回匹配信息字典。"""
    if not row.get('district_county_code') and not row.get('district_city_code'):
        return {'level': '', 'status': MATCH_NONE, 'reason': '区划缺失',
                'agency': None}
    if not norm_code(row.get('district_county_code')):
        fallback_reason = '县码缺失'
    else:
        fallback_reason = ''
    for code, level in _candidates(row):
        agency = agency_map.get(code)
        if not agency:
            continue
        if level == '县':
            status, reason = MATCH_COUNTY, ''
        elif level == '市':
            status, reason = MATCH_CITY, fallback_reason or '县无机构'
        else:
            status, reason = MATCH_PROVINCE, '市县均无机构'
        return {'level': level, 'status': status, 'reason': reason, 'agency': agency}
    return {'level': '', 'status': MATCH_NONE, 'reason': fallback_reason or '三级均无机构',
            'agency': None}


def _load_agency_map(conn):
    rows = conn.execute(
        'SELECT * FROM talent_agency WHERE status = 1 AND matchable = 1'
    ).fetchall()
    return {r['county_code']: dict(r) for r in rows}


# ---------------------------------------------------------------- 机构字典
def list_agencies(keyword='', level='', status=''):
    """机构字典列表（含停用）。"""
    conn = get_db()
    where = ['1 = 1']
    params = []
    if keyword:
        where.append('(agency_name LIKE ? OR county_name LIKE ? OR county_code LIKE ? OR agency_no LIKE ?)')
        like = f'%{keyword}%'
        params.extend([like, like, like, like])
    if level:
        where.append('level = ?')
        params.append(level)
    if status != '':
        where.append('status = ?')
        params.append(int(status))
    rows = conn.execute(
        f"SELECT * FROM talent_agency WHERE {' AND '.join(where)} "
        'ORDER BY level DESC, county_code'
    , params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def toggle_agency(agency_id):
    conn = get_db()
    row = conn.execute('SELECT status FROM talent_agency WHERE id = ?', (agency_id,)).fetchone()
    if not row:
        conn.close()
        return None
    new_status = 0 if row['status'] else 1
    conn.execute('UPDATE talent_agency SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                 (new_status, agency_id))
    conn.commit()
    conn.close()
    return new_status


def create_agency(data):
    """单条新增机构（手工补录）。返回新增记录，校验失败抛 ValueError。"""
    code = norm_code(data.get('county_code'))
    name = (data.get('agency_name') or '').strip()
    if len(code) != 6:
        raise ValueError('请填写 6 位行政区划代码')
    if not name:
        raise ValueError('请填写机构全称')
    agency_no = (data.get('agency_no') or '').strip() or code

    county_name, level, matchable = _resolve_agency_location(
        code, data.get('level'), _district_index())

    conn = get_db()
    try:
        if conn.execute('SELECT 1 FROM talent_agency WHERE county_code = ?', (code,)).fetchone():
            raise ValueError(f'区划代码 {code} 已有机构，请停用原机构后再新增')
        if conn.execute('SELECT 1 FROM talent_agency WHERE agency_no = ?', (agency_no,)).fetchone():
            raise ValueError(f'机构编号 {agency_no} 已存在')
        cursor = conn.execute(
            'INSERT INTO talent_agency (agency_no, county_code, county_name, level, '
            'agency_name, address, phone, remark, matchable) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (agency_no, code, county_name, level, name,
             (data.get('address') or '').strip(), (data.get('phone') or '').strip(),
             (data.get('remark') or '').strip(), matchable)
        )
        conn.commit()
        row = conn.execute('SELECT * FROM talent_agency WHERE id = ?', (cursor.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def update_agency(agency_id, data):
    """编辑机构（支持改机构编号、区划代码）。返回更新后记录；不存在返回 None，校验失败抛 ValueError。"""
    code = norm_code(data.get('county_code'))
    name = (data.get('agency_name') or '').strip()
    if len(code) != 6:
        raise ValueError('请填写 6 位行政区划代码')
    if not name:
        raise ValueError('请填写机构全称')
    agency_no = (data.get('agency_no') or '').strip() or code

    conn = get_db()
    try:
        row = conn.execute('SELECT * FROM talent_agency WHERE id = ?', (agency_id,)).fetchone()
        if not row:
            return None

        county_name, level, matchable = _resolve_agency_location(
            code, data.get('level'), _district_index())

        if code != row['county_code'] and conn.execute(
                'SELECT 1 FROM talent_agency WHERE county_code = ? AND id <> ?',
                (code, agency_id)).fetchone():
            raise ValueError(f'区划代码 {code} 已被其他机构占用')
        if agency_no != row['agency_no'] and conn.execute(
                'SELECT 1 FROM talent_agency WHERE agency_no = ? AND id <> ?',
                (agency_no, agency_id)).fetchone():
            raise ValueError(f'机构编号 {agency_no} 已存在')

        conn.execute(
            'UPDATE talent_agency SET agency_no = ?, county_code = ?, county_name = ?, '
            'level = ?, agency_name = ?, address = ?, phone = ?, matchable = ?, '
            'updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (agency_no, code, county_name, level, name,
             (data.get('address') or '').strip(), (data.get('phone') or '').strip(),
             matchable, agency_id)
        )
        conn.commit()
        return dict(conn.execute('SELECT * FROM talent_agency WHERE id = ?', (agency_id,)).fetchone())
    finally:
        conn.close()


def _district_index():
    """读取区划字典（6 位前缀 -> (name, level)）；失败返回空字典，导入不中断。"""
    try:
        from models.district import ensure_attached, DistrictDbMissing, import_dictionary
        conn = get_db()
        try:
            ensure_attached(conn)
        except DistrictDbMissing:
            import_dictionary()
            ensure_attached(conn)
        rows = conn.execute(
            'SELECT district_code, district_name, admin_level FROM dm.dm_district_code '
            'WHERE admin_level <= 3'
        ).fetchall()
        return {r['district_code'][:6]: (r['district_name'], r['admin_level']) for r in rows}
    except Exception as exc:  # noqa: BLE001
        logger.warning('区划字典不可用，机构导入跳过层级校验: %s', exc)
        return {}


def _history_map(conn):
    rows = conn.execute(
        'SELECT old_code, new_code FROM dm_history_mapping WHERE is_deleted = 0'
    ).fetchall()
    return {norm_code(r['old_code']): norm_code(r['new_code']) for r in rows if r['old_code']}


def _infer_level(code, raw_level=''):
    """区划字典查无此码时按编码规则推断层级：9900→省，99/00 结尾→市，其余→县区。

    机构表对「市」「省」使用自定义码（如 230199、239900），字典中并无这些记录，
    但它们正是匹配回退时要用的码，必须参与匹配。
    """
    if code.endswith('9900'):
        return '省'
    if code.endswith('99') or code.endswith('00'):
        return '市'
    return EXCEL_LEVEL_MAP.get(raw_level, '县区')


def _resolve_agency_location(code, raw_level, district, prefer_raw=True):
    """推导 (县名, 层级, 是否参与自动匹配)。

    字典查不到且非省/市编码时视为特殊区域，matchable=0，只允许人工指定。
    prefer_raw=False 用于导入：字典命中时层级以字典为准，忽略 Excel 填写的层级。
    """
    raw_level = (raw_level or '').strip()
    info = district.get(code)
    if info:
        county_name, admin_level = info
        level = (raw_level if prefer_raw else '') or LEVEL_LABELS.get(admin_level, '县区')
        if level not in ('省', '市', '县区'):
            level = '县区'
        return county_name, level, 1

    level = raw_level or _infer_level(code, '')
    if level == '市':
        return district.get(code[:4] + '00', ('', 0))[0], '市', 1
    if level == '省':
        return district.get(code[:2] + '0000', ('', 0))[0], '省', 1
    return '', '县区', 0


def import_agencies(file_obj):
    """导入人才机构 Excel（表头含「行政区划代码」）。

    返回统计：新增/更新/冲突/特殊区域/别名转换/未识别行。
    """
    from openpyxl import load_workbook

    wb = load_workbook(file_obj, data_only=True, read_only=True)
    ws = wb.active
    raw_rows = list(ws.iter_rows(values_only=True))
    wb.close()

    header_idx = None
    headers = []
    for i, row in enumerate(raw_rows[:10]):
        vals = [str(c).strip() if c is not None else '' for c in row]
        if '行政区划代码' in vals:
            header_idx = i
            headers = vals
            break
    if header_idx is None:
        raise ValueError('未找到「行政区划代码」表头，请使用标准模板')

    def col(name):
        try:
            return headers.index(name)
        except ValueError:
            return None

    c_code = col('行政区划代码')
    c_no = col('机构编号')
    c_name = col('机构全称')
    c_level = col('机构层级')
    c_addr = col('通讯地址')
    c_phone = col('联系电话')
    if c_code is None or c_name is None:
        raise ValueError('模板至少需要「行政区划代码」「机构全称」两列')

    district = _district_index()
    conn = get_db()
    history = _history_map(conn)

    stats = {'inserted': 0, 'updated': 0, 'conflict': 0, 'special': 0,
             'aliased': 0, 'skipped': 0, 'conflicts': [], 'specials': []}

    def cell(row, idx):
        if idx is None or idx >= len(row):
            return ''
        val = row[idx]
        return str(val).strip() if val is not None else ''

    for row in raw_rows[header_idx + 1:]:
        raw_code = cell(row, c_code)
        name = cell(row, c_name)
        if not raw_code and not name:
            continue
        code = norm_code(raw_code)
        if not code or not name:
            stats['skipped'] += 1
            continue

        if code in history and history[code] and history[code] != code:
            code = history[code]
            stats['aliased'] += 1

        county_name, level, matchable = _resolve_agency_location(
            code, cell(row, c_level), district, prefer_raw=False)
        if not matchable:
            # 编码不属于任何行政区划 → 特殊区域，不参与自动匹配，仅支持人工指定
            stats['special'] += 1
            stats['specials'].append(f'{raw_code} {name}')

        agency_no = cell(row, c_no) or code
        address = cell(row, c_addr)
        phone = cell(row, c_phone)

        existing = conn.execute(
            'SELECT id, agency_no FROM talent_agency WHERE county_code = ?', (code,)
        ).fetchone()
        if existing and existing['agency_no'] != agency_no:
            stats['conflict'] += 1
            stats['conflicts'].append(f'{code} 已被机构「{existing["agency_no"]}」占用，跳过「{name}」')
            continue

        if existing:
            conn.execute(
                'UPDATE talent_agency SET agency_no = ?, county_name = ?, level = ?, '
                'agency_name = ?, address = ?, phone = ?, matchable = ?, status = 1, '
                'updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                (agency_no, county_name, level, name, address, phone, matchable, existing['id'])
            )
            stats['updated'] += 1
        else:
            conn.execute(
                'INSERT INTO talent_agency (agency_no, county_code, county_name, level, '
                'agency_name, address, phone, matchable) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (agency_no, code, county_name, level, name, address, phone, matchable)
            )
            stats['inserted'] += 1

    conn.commit()
    conn.close()
    return stats


def agency_template_rows():
    """机构导入模板表头与示例行。"""
    return (
        ['行政区划代码', '机构编号', '机构全称', '机构层级', '通讯地址', '联系电话'],
        [['230102', '23010201', '哈尔滨市道里区人才服务中心', '县（区）',
          '哈尔滨市道里区XX街1号', '0451-00000000']]
    )


# ---------------------------------------------------------------- 转递单配置
def get_all_settings():
    conn = get_db()
    rows = conn.execute('SELECT * FROM archive_settings ORDER BY school').fetchall()
    conn.close()
    settings = {r['school']: dict(r) for r in rows}
    for item in settings.values():
        item['updated_at'] = to_local_time(item.get('updated_at'))
    return settings


def save_settings(school, data, operator=''):
    conn = get_db()
    conn.execute(
        'INSERT INTO archive_settings (school, school_name, handler, handler_phone, '
        'receipt_address, receipt_postal, updated_by, updated_at) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP) '
        'ON CONFLICT(school) DO UPDATE SET school_name = excluded.school_name, '
        'handler = excluded.handler, handler_phone = excluded.handler_phone, '
        'receipt_address = excluded.receipt_address, receipt_postal = excluded.receipt_postal, '
        'updated_by = excluded.updated_by, updated_at = CURRENT_TIMESTAMP',
        (int(school), data.get('school_name', ''), data.get('handler', ''),
         data.get('handler_phone', ''), data.get('receipt_address', ''),
         data.get('receipt_postal', ''), operator)
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- 毕业生归县
def load_graduates(grade=None, school=None):
    """加载毕业生并附带归县键、机构匹配结果、当前派遣状态。"""
    conn = get_db()
    sql = '''
        SELECT s.id, s.student_no, s.id_card, s.name, s.school, s.grade, s.admin_class,
               s.student_phone, s.parent_phone, s.major_direction, s.address,
               s.district_province_code, s.district_province_name,
               s.district_city_code, s.district_city_name,
               s.district_county_code, s.district_county_name,
               d.id AS dispatch_id, d.dispatch_status, d.batch_no, d.dispatch_date,
               d.agency_id, d.agency_no, d.agency_name, d.agency_address, d.agency_phone,
               d.match_level AS dispatch_match_level, d.match_status AS dispatch_match_status,
               d.match_reason AS dispatch_match_reason
        FROM students s
        LEFT JOIN archive_dispatch d ON d.student_id = s.id AND d.is_deleted = 0
        WHERE s.is_deleted = 0 AND s.registration_status = '毕业'
    '''
    params = []
    if grade:
        sql += ' AND s.grade = ?'
        params.append(grade)
    if school:
        sql += ' AND s.school = ?'
        params.append(int(school))
    sql += ' ORDER BY s.grade DESC, s.admin_class, s.name'
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    agency_map = _load_agency_map(conn)
    hold_map = _load_hold_map(conn)
    conn.close()

    for row in rows:
        code, name = _group_key(row)
        row['group_code'] = code
        row['group_name'] = name or '未匹配区划'
        row['origin_place'] = _origin_place(row)
        match = _match_agency(row, agency_map)
        row['match_level'] = match['level']
        row['match_status'] = match['status']
        row['match_reason'] = match['reason']
        row['matched_agency'] = match['agency']
        # 已有派遣记录时以记录快照为准（「改机构」后列表/统计须与转递单一致）；
        # 无记录时才用自动匹配结果作为「生成批次前」的预览
        if row.get('dispatch_id') and (row.get('agency_id') or (row.get('agency_name') or '').strip()):
            row['match_level'] = row.get('dispatch_match_level') or row['match_level']
            row['match_status'] = row.get('dispatch_match_status') or row['match_status']
            row['match_reason'] = row.get('dispatch_match_reason') or ''
            row['matched_agency'] = {
                'id': row.get('agency_id'),
                'agency_no': row.get('agency_no') or '',
                'agency_name': row.get('agency_name') or '',
                'address': row.get('agency_address') or '',
                'phone': row.get('agency_phone') or '',
            }
        row['dispatch_status'] = row.get('dispatch_status') or ''
        row['hold'] = hold_map.get(row['id'])
    return rows


def _load_hold_map(conn):
    """当前生效的人工「无法派遣」标记：{student_id: 标记信息}。"""
    sql = ('SELECT student_id, reason, note, operator, created_at '
           'FROM archive_hold WHERE released = 0')
    return {r['student_id']: dict(r) for r in conn.execute(sql).fetchall()}


def mark_hold(student_ids, reason, note='', operator=''):
    """人工标记「无法派遣」。

    仅「未生成派遣批次」的学生可标记：生成批次意味着档案完整性已人工核对通过，
    因此已有派遣记录（含已派遣/升学/待派遣/已退回/已失效）一律跳过。
    返回 (成功数, 跳过数)。
    """
    ids = []
    for value in student_ids or []:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if not ids:
        return 0, 0
    conn = get_db()
    placeholders = ','.join('?' for _ in ids)
    blocked = {r['student_id'] for r in conn.execute(
        f'SELECT student_id FROM archive_dispatch '
        f'WHERE is_deleted = 0 AND COALESCE(batch_no, "") != "" '
        f'AND student_id IN ({placeholders})', ids).fetchall()}
    targets = [i for i in ids if i not in blocked]
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    for student_id in targets:
        conn.execute(
            'INSERT INTO archive_hold (student_id, reason, note, operator, released, created_at, updated_at) '
            'VALUES (?, ?, ?, ?, 0, ?, ?) '
            'ON CONFLICT(student_id) DO UPDATE SET reason = excluded.reason, note = excluded.note, '
            'operator = excluded.operator, released = 0, updated_at = excluded.updated_at',
            (student_id, reason, note, operator, now, now))
    conn.commit()
    conn.close()
    return len(targets), len(ids) - len(targets)


def release_hold(student_ids):
    """恢复「无法派遣」学生到待派遣，返回恢复条数。"""
    ids = []
    for value in student_ids or []:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if not ids:
        return 0
    conn = get_db()
    placeholders = ','.join('?' for _ in ids)
    cur = conn.execute(
        f'UPDATE archive_hold SET released = 1, updated_at = ? '
        f'WHERE released = 0 AND student_id IN ({placeholders})',
        [datetime.now().strftime('%Y-%m-%d %H:%M:%S')] + ids)
    conn.commit()
    conn.close()
    return cur.rowcount


def summarize_counties(rows):
    """按县汇总：待派遣/已派遣/升学/未匹配/可派遣。"""
    groups = {}
    for row in rows:
        key = row['group_code']
        item = groups.setdefault(key, {
            'county_code': key,
            'county_name': row['group_name'],
            'total': 0, 'pending': 0, 'dispatchable': 0, 'sent': 0,
            'study': 0, 'unmatched': 0, 'invalid': 0, 'returned': 0, 'held': 0,
            'match_status': row['match_status'],
            'agency_name': (row['matched_agency'] or {}).get('agency_name', ''),
        })
        item['total'] += 1
        status = row['dispatch_status']
        # 人工标记「无法派遣」的学生单独计数，不进入待办（不阻塞区县完成）
        held = bool(row.get('hold')) and status not in (STATUS_STUDY, STATUS_SENT, STATUS_INVALID)
        if held:
            item['held'] += 1
        elif status == STATUS_STUDY:
            item['study'] += 1
        elif status == STATUS_SENT:
            item['sent'] += 1
        elif status == STATUS_INVALID:
            item['invalid'] += 1
        elif status == STATUS_RETURNED:
            # 退档待重派：仍属可办范围，但单独计数，避免与「从未派过」混淆
            item['returned'] += 1
            if row['matched_agency']:
                item['dispatchable'] += 1
            else:
                item['unmatched'] += 1
        else:
            item['pending'] += 1
            if row['matched_agency']:
                item['dispatchable'] += 1
            else:
                item['unmatched'] += 1

    result = list(groups.values())
    for item in result:
        # 待办 = 待派遣（含未匹配） + 退档待重派；为 0 即该县已完成派遣任务
        item['remaining'] = item['pending'] + item['returned']
        # 应派遣 = 总人数 - 升学 - 已失效 - 人工标记无法派遣，用于进度条分母
        item['dispatch_required'] = max(
            item['total'] - item['study'] - item['invalid'] - item['held'], 0)
        item['done'] = item['remaining'] == 0
    result.sort(key=lambda x: (x['county_code'] == '', x['county_name']))
    return result


def list_graduate_grades(school=None):
    """毕业届别选项：年级（如 2023级）、届（年级+3）、毕业生人数，按年级倒序。"""
    sql = ("SELECT grade, COUNT(*) AS total FROM students "
           "WHERE is_deleted = 0 AND registration_status = '毕业' "
           "AND grade IS NOT NULL AND grade != ''")
    params = []
    if school:
        sql += ' AND school = ?'
        params.append(int(school))
    sql += ' GROUP BY grade ORDER BY grade DESC'
    conn = get_db()
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    for row in rows:
        row['graduate_year'] = graduate_year_of(row['grade'])
    return rows


def coverage(grade=None):
    """机构字典覆盖率：毕业生涉及县数 / 已配机构县数 / 缺口清单。"""
    groups = summarize_counties(load_graduates(grade))
    gaps = [g for g in groups if g['county_code'] and not g['agency_name']]
    covered = [g for g in groups if g['county_code'] and g['agency_name']]
    return {
        'group_total': len([g for g in groups if g['county_code']]),
        'covered': len(covered),
        'gaps': gaps,
    }


# ---------------------------------------------------------------- 跨县检索
def search_dispatches(keyword='', grade=None, school=None, limit=500):
    """跨县检索派遣状态：姓名 / 姓名拼音 / 身份证号 / 学号。

    同时返回尚未生成派遣记录的毕业生（状态由调用方显示为「未生成」），
    让「按县派遣」的全局查询可以直接定位到该生所在县。
    """
    keyword = (keyword or '').strip()
    conn = get_db()
    sql = '''
        SELECT s.id AS student_id, s.student_no, s.id_card, s.name, s.name_pinyin,
               s.school, s.grade, s.admin_class, s.address, s.major_direction,
               s.student_phone, s.parent_phone,
               s.district_province_code, s.district_province_name,
               s.district_city_code, s.district_city_name,
               s.district_county_code, s.district_county_name,
               d.id AS dispatch_id, d.batch_no, d.dispatch_status, d.dispatch_date,
               d.agency_no, d.agency_name, d.agency_address, d.agency_phone,
               d.county_code AS dispatch_county_code, d.county_name AS dispatch_county_name,
               d.graduate_year, d.operator, d.returned_at, d.match_status, d.match_reason,
               EXISTS (SELECT 1 FROM archive_hold h WHERE h.student_id = s.id
                       AND h.released = 0) AS hold_flag
        FROM students s
        LEFT JOIN archive_dispatch d ON d.student_id = s.id AND d.is_deleted = 0
        WHERE s.is_deleted = 0
          AND (s.registration_status = '毕业' OR d.id IS NOT NULL)
    '''
    params = []
    if grade:
        sql += ' AND s.grade = ?'
        params.append(grade)
    if school:
        sql += ' AND s.school = ?'
        params.append(int(school))
    if keyword:
        sql += (' AND (s.name LIKE ? OR s.name_pinyin LIKE ? OR s.id_card LIKE ? '
                'OR s.student_no LIKE ?)')
        like = f'%{keyword}%'
        params.extend([like, like, like, like])
    sql += ' ORDER BY s.grade DESC, s.admin_class, s.name LIMIT ?'
    params.append(int(limit))
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()

    result = []
    for row in rows:
        code, name = _group_key(row)
        status = row.get('dispatch_status') or ''
        held = bool(row.get('hold_flag'))
        result.append({
            'student_id': row['student_id'],
            'student_no': row.get('student_no') or '',
            'name': row.get('name') or '',
            'name_pinyin': row.get('name_pinyin') or '',
            'id_card': row.get('id_card') or '',
            'school': row.get('school'),
            'grade': row.get('grade') or '',
            'admin_class': row.get('admin_class') or '',
            'major_direction': row.get('major_direction') or '',
            'address': row.get('address') or '',
            'student_phone': row.get('student_phone') or '',
            'parent_phone': row.get('parent_phone') or '',
            # 县级归属一律取生源县：全局检索的「定位」要按生源县找到左侧区县卡片；
            # 改机构跨县后派遣记录里的县是接收机构所在县，单独以 dispatch_county_* 返回
            'county_code': code,
            'county_name': name or '未匹配区划',
            'dispatch_county_code': row.get('dispatch_county_code') or '',
            'dispatch_county_name': row.get('dispatch_county_name') or '',
            'origin_place': _origin_place(row),
            'graduate_year': row.get('graduate_year') or graduate_year_of(row.get('grade')),
            'dispatch_id': row.get('dispatch_id'),
            'dispatch_status': status,
            'status_label': '无法派遣' if held else (status or '未生成'),
            'hold': held,
            'dispatch_date': row.get('dispatch_date') or '',
            'batch_no': row.get('batch_no') or '',
            'agency_no': row.get('agency_no') or '',
            'agency_name': row.get('agency_name') or '',
            'agency_address': row.get('agency_address') or '',
            'agency_phone': row.get('agency_phone') or '',
            'operator': row.get('operator') or '',
            'returned_at': row.get('returned_at') or '',
            'match_status': row.get('match_status') or '',
            'match_reason': row.get('match_reason') or '',
        })

    if keyword:
        lower = keyword.lower()

        def _rank(item):
            for value in (item['student_no'], item['id_card'], item['name'],
                          item['name_pinyin']):
                if value and value.lower() == lower:
                    return 0
            return 1

        result.sort(key=_rank)
    return result


# ---------------------------------------------------------------- 批次生成
def _next_batch_no(conn, graduate_year, county_name):
    prefix = f'{graduate_year}-{county_name}-'
    rows = conn.execute(
        'SELECT batch_no FROM archive_dispatch WHERE batch_no LIKE ?', (prefix + '%',)
    ).fetchall()
    max_seq = 0
    for r in rows:
        m = re.search(r'-(\d+)$', r['batch_no'] or '')
        if m:
            max_seq = max(max_seq, int(m.group(1)))
    return f'{prefix}{max_seq + 1:02d}'


def _target_region(conn, row):
    """批次归县：默认生源县；人工指定到其他县的机构时，档案随接收机构归县。"""
    code, name = row['group_code'], row['group_name']
    agency = row.get('matched_agency') or {}
    if row.get('match_status') != MATCH_MANUAL or not agency.get('id'):
        return code, name
    agency_row = conn.execute(
        'SELECT county_code, county_name FROM talent_agency WHERE id = ?',
        (agency['id'],)).fetchone()
    if not agency_row or not agency_row['county_code']:
        return code, name
    return agency_row['county_code'], agency_row['county_name'] or name


def create_batch(group_code, student_ids, operator, overrides=None):
    """按县生成一批派遣记录（默认待派遣），返回批次号与统计。

    批次号按「接收机构所在县」命名：正常学生归生源县；人工指定到其他县机构的，
    档案随机构归县并迁入该县批次，避免批次名与实际寄往机构不一致。
    """
    overrides = overrides or {}
    targets = set(int(x) for x in student_ids)
    rows = [r for r in load_graduates() if r['group_code'] == group_code and r['id'] in targets]
    if not rows:
        raise ValueError('所选学生不属于该县或已不是毕业生')
    # 一个批次只能属于一个校别：批次级操作（整批标记已派遣/导出）会作用于全批，
    # 混校别会导致另一所学校被连带处理，破坏「两校分别处理」的口径
    if len({r.get('school') for r in rows}) > 1:
        raise ValueError('所选学生包含多个校别，请先按校别筛选后分别生成批次')

    settings = get_all_settings()
    graduate_year = graduate_year_of(rows[0].get('grade'))

    conn = get_db()
    try:
        conn.execute('BEGIN IMMEDIATE')
        groups = {}
        for row in rows:
            code, name = _target_region(conn, row)
            groups.setdefault(code, {'name': name, 'rows': []})['rows'].append(row)

        inserted = 0
        moved = 0
        batch_nos = []
        skipped = []
        first_county = None
        for code, group in groups.items():
            batch_no = _next_batch_no(conn, graduate_year, group['name'])
            count = 0
            for row in group['rows']:
                if row.get('hold'):
                    skipped.append(f"{row['name']}：已标记无法派遣，跳过")
                    continue
                existing = conn.execute(
                    'SELECT id, dispatch_status, batch_no, county_code FROM archive_dispatch '
                    'WHERE student_id = ? AND is_deleted = 0', (row['id'],)
                ).fetchone()
                if existing:
                    if existing['dispatch_status'] in (STATUS_SENT, STATUS_STUDY, STATUS_INVALID):
                        skipped.append(f"{row['name']}：{existing['dispatch_status']}，跳过")
                        continue
                    if (existing['county_code'] == code
                            and (existing['batch_no'] or '').strip()):
                        skipped.append(
                            f"{row['name']}：已在批次 {existing['batch_no']} 中，跳过")
                        continue
                    # 无批次号（如取消升学）或改机构跨县 → 迁入本批次
                    conn.execute(
                        'UPDATE archive_dispatch SET batch_no = ?, county_code = ?, county_name = ?, '
                        'updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                        (batch_no, code, group['name'], existing['id'])
                    )
                    moved += 1
                    count += 1
                    continue
                if not row['matched_agency']:
                    skipped.append(f"{row['name']}：未匹配到机构，跳过")
                    continue

                agency = row['matched_agency']
                cfg = settings.get(row.get('school') or 1, {})
                school_name = overrides.get('school_name') or cfg.get('school_name', '')
                handler = overrides.get('handler') or cfg.get('handler', '')
                handler_phone = overrides.get('handler_phone') or cfg.get('handler_phone', '')
                receipt_address = cfg.get('receipt_address', '')
                receipt_postal = cfg.get('receipt_postal', '')

                conn.execute(
                    '''INSERT INTO archive_dispatch (
                        batch_no, dispatch_no, student_id, student_no, id_card, student_name,
                        graduate_year, school, grade, admin_class, county_code, county_name,
                        origin_place, student_phone, parent_phone,
                        match_level, match_status, match_reason,
                        agency_id, agency_no, agency_name, agency_address, agency_phone,
                        school_name, handler, handler_phone, receipt_address, receipt_postal,
                        dispatch_status, operator
                    ) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (batch_no, row['id'], row.get('student_no') or '', row.get('id_card') or '',
                     row.get('name') or '', graduate_year, row.get('school'), row.get('grade') or '',
                     row.get('admin_class') or '', code, group['name'],
                     row['origin_place'], row.get('student_phone') or '', row.get('parent_phone') or '',
                     row['match_level'], row['match_status'], row['match_reason'],
                     agency.get('id'), agency.get('agency_no') or '', agency.get('agency_name') or '',
                     agency.get('address') or '', agency.get('phone') or '',
                     school_name, handler, handler_phone, receipt_address, receipt_postal,
                     STATUS_PENDING, operator)
                )
                count += 1
            if not count:
                continue
            batch_nos.append(batch_no)
            if first_county is None:
                first_county = group['name']
            inserted += count
            # 生成批次即预填转递日期（打印转递单时即需显示日期）；
            # 后续标记「已派遣」时会被实际派遣日期覆盖
            conn.execute(
                "UPDATE archive_dispatch SET dispatch_date = ? "
                "WHERE batch_no = ? AND is_deleted = 0 "
                "AND (dispatch_date IS NULL OR dispatch_date = '')",
                (datetime.now().strftime('%Y-%m-%d'), batch_no)
            )
        if not inserted:
            conn.rollback()
            detail = '；'.join(skipped[:3]) or '所选学生均已处理'
            raise ValueError(f'没有可生成批次的学生：{detail}')
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {'batch_no': batch_nos[0], 'batch_nos': batch_nos, 'inserted': inserted,
            'moved': moved, 'skipped': skipped, 'county_name': first_county,
            'graduate_year': graduate_year}


def list_batches(school=None, grade=None):
    """批次汇总：退档、重派、升学、失效分别计数，并附带最近一次转递单导出标记。"""
    conn = get_db()
    sql = """SELECT d.batch_no, d.county_code, d.county_name,
                  COUNT(*) AS total,
                  SUM(CASE WHEN d.dispatch_status = '已派遣' THEN 1 ELSE 0 END) AS sent,
                  SUM(CASE WHEN d.dispatch_status = '已退回' THEN 1 ELSE 0 END) AS returned,
                  SUM(CASE WHEN d.dispatch_status = '已派遣'
                            AND COALESCE(d.returned_at, '') != '' THEN 1 ELSE 0 END) AS redispatch,
                  SUM(CASE WHEN d.dispatch_status = '升学' THEN 1 ELSE 0 END) AS study,
                  SUM(CASE WHEN d.dispatch_status = '已失效' THEN 1 ELSE 0 END) AS invalid,
                  SUM(CASE WHEN d.dispatch_status = '待派遣'
                            AND EXISTS (SELECT 1 FROM archive_hold h
                                        WHERE h.student_id = d.student_id AND h.released = 0)
                           THEN 1 ELSE 0 END) AS held,
                  -- created_at / exported_at 落库为 UTC（CURRENT_TIMESTAMP），展示时转本地时区
                  datetime(MIN(d.created_at), 'localtime') AS created_at,
                  MIN(d.handler) AS handler,
                  datetime(MAX(e.created_at), 'localtime') AS exported_at,
                  MAX(e.created_by) AS exported_by
           FROM archive_dispatch d
           LEFT JOIN export_history e ON e.id = (
               SELECT h.id FROM export_history h
               WHERE h.scheme_name = d.batch_no
                 AND h.template_name LIKE '档案转递单%'
               ORDER BY h.created_at DESC, h.id DESC LIMIT 1
           )
           WHERE d.is_deleted = 0 AND d.batch_no != ''"""
    params = []
    if school:
        sql += ' AND d.school = ?'
        params.append(int(school))
    if grade:
        sql += ' AND d.grade = ?'
        params.append(grade)
    sql += ' GROUP BY d.batch_no ORDER BY created_at ASC, d.batch_no ASC'
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    for row in rows:
        # 应派遣 = 总人数 - 升学 - 已失效 - 人工标记「无法派遣」；
        # 否则这些记录一直占着分母，批次永远「未完成」
        row['active_total'] = ((row['total'] or 0) - (row['study'] or 0)
                               - (row['invalid'] or 0) - (row['held'] or 0))
        row['exported_at'] = row.get('exported_at') or ''
        row['exported_by'] = row.get('exported_by') or ''
    return rows


def get_batch_rows(batch_no):
    conn = get_db()
    rows = conn.execute(
        'SELECT * FROM archive_dispatch WHERE batch_no = ? AND is_deleted = 0 ORDER BY id',
        (batch_no,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 状态流转
def update_dispatch(dispatch_id, action, payload=None, operator=''):
    """状态流转：sent / returned / reopen。"""
    payload = payload or {}
    conn = get_db()
    row = conn.execute('SELECT * FROM archive_dispatch WHERE id = ? AND is_deleted = 0',
                       (dispatch_id,)).fetchone()
    if not row:
        conn.close()
        raise ValueError('派遣记录不存在')

    status = row['dispatch_status']
    if action == 'sent':
        if status not in (STATUS_PENDING, STATUS_RETURNED):
            conn.close()
            raise ValueError(f'当前状态「{status}」不能标记为已派遣')
        date = (payload.get('dispatch_date') or datetime.now().strftime('%Y-%m-%d')).strip()
        conn.execute(
            'UPDATE archive_dispatch SET dispatch_status = ?, dispatch_date = ?, '
            'operator = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (STATUS_SENT, date, operator, dispatch_id)
        )
    elif action == 'returned':
        if status != STATUS_SENT:
            conn.close()
            raise ValueError('只有已派遣记录可以标记退回')
        # 记录退档时间：非空即「曾退档」，重派后仍保留，用于筛出重派单
        conn.execute(
            "UPDATE archive_dispatch SET dispatch_status = ?, dispatch_date = '', "
            'returned_at = ?, operator = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (STATUS_RETURNED, datetime.now().strftime('%Y-%m-%d'), operator, dispatch_id)
        )
    elif action == 'reopen':
        if status != STATUS_RETURNED:
            conn.close()
            raise ValueError('只有已退回记录可以恢复待派遣')
        conn.execute(
            'UPDATE archive_dispatch SET dispatch_status = ?, operator = ?, '
            'updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (STATUS_PENDING, operator, dispatch_id)
        )
    else:
        conn.close()
        raise ValueError('未知操作')
    conn.commit()
    conn.close()


def update_batch_status(batch_no, action, operator=''):
    """整批状态流转：整批标记已派遣（仅待派遣；已退回须先恢复待派遣再派）。

    返回 {count, skipped_returned, skipped_held}，让前端提示「退档/无法派遣记录未被一并改状态」。
    """
    if action != 'sent':
        raise ValueError('未知操作')
    conn = get_db()
    try:
        skipped = conn.execute(
            'SELECT COUNT(1) FROM archive_dispatch WHERE batch_no = ? AND is_deleted = 0 '
            'AND dispatch_status = ?', (batch_no, STATUS_RETURNED)
        ).fetchone()[0]
        held_filter = ('NOT EXISTS (SELECT 1 FROM archive_hold h '
                       'WHERE h.student_id = archive_dispatch.student_id AND h.released = 0)')
        skipped_held = conn.execute(
            f'SELECT COUNT(1) FROM archive_dispatch WHERE batch_no = ? AND is_deleted = 0 '
            f'AND dispatch_status = ? AND NOT ({held_filter})',
            (batch_no, STATUS_PENDING)
        ).fetchone()[0]
        cur = conn.execute(
            'UPDATE archive_dispatch SET dispatch_status = ?, dispatch_date = ?, '
            'operator = ?, updated_at = CURRENT_TIMESTAMP '
            f'WHERE batch_no = ? AND is_deleted = 0 AND dispatch_status = ? AND {held_filter}',
            (STATUS_SENT, datetime.now().strftime('%Y-%m-%d'), operator, batch_no,
             STATUS_PENDING)
        )
        conn.commit()
        count = cur.rowcount
    finally:
        conn.close()
    if not count:
        raise ValueError('该批次没有可标记为已派遣的待派遣记录')
    return {'count': count, 'skipped_returned': skipped, 'skipped_held': skipped_held}


def update_dispatch_agency(dispatch_id, agency_id=None, manual=None):
    """人工指定接收机构（manual 为直接填写机构信息）。"""
    conn = get_db()
    row = conn.execute('SELECT * FROM archive_dispatch WHERE id = ? AND is_deleted = 0',
                       (dispatch_id,)).fetchone()
    if not row:
        conn.close()
        raise ValueError('派遣记录不存在')
    if row['dispatch_status'] not in (STATUS_PENDING, STATUS_RETURNED):
        conn.close()
        raise ValueError('只有待派遣/已退回记录可以改机构')

    if agency_id:
        agency = conn.execute('SELECT * FROM talent_agency WHERE id = ?', (agency_id,)).fetchone()
        if not agency:
            conn.close()
            raise ValueError('机构不存在')
        conn.execute(
            'UPDATE archive_dispatch SET agency_id = ?, agency_no = ?, agency_name = ?, '
            'agency_address = ?, agency_phone = ?, match_level = ?, match_status = ?, '
            'match_reason = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (agency['id'], agency['agency_no'], agency['agency_name'], agency['address'],
             agency['phone'], '人工', MATCH_MANUAL, '', dispatch_id)
        )
    else:
        manual = manual or {}
        conn.execute(
            'UPDATE archive_dispatch SET agency_id = NULL, agency_no = ?, agency_name = ?, '
            'agency_address = ?, agency_phone = ?, match_level = ?, match_status = ?, '
            'match_reason = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (manual.get('agency_no', ''), manual.get('agency_name', ''),
             manual.get('address', ''), manual.get('phone', ''),
             '人工', MATCH_MANUAL, '', dispatch_id)
        )
    conn.commit()
    conn.close()


def list_students_for_agency(keyword=''):
    conn = get_db()
    like = f'%{keyword}%'
    rows = conn.execute(
        'SELECT id, agency_no, county_code, county_name, level, agency_name, address, phone, matchable '
        'FROM talent_agency WHERE status = 1 AND (agency_name LIKE ? OR county_name LIKE ? OR county_code LIKE ?) '
        'ORDER BY county_code LIMIT 50', (like, like, like)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 升学
def mark_further_study(student_ids, operator=''):
    """标记升学：无记录则新建；待派遣/已退回则转升学并清空机构与派遣日期。"""
    ids = [int(x) for x in student_ids]
    if not ids:
        return {'marked': 0, 'skipped': []}
    rows = {r['id']: r for r in load_graduates() if r['id'] in set(ids)}
    settings = get_all_settings()
    conn = get_db()
    marked, skipped = 0, []
    try:
        conn.execute('BEGIN IMMEDIATE')
        for sid in ids:
            row = rows.get(sid)
            if not row:
                skipped.append(f'ID={sid}：不是毕业生，跳过')
                continue
            current = conn.execute(
                'SELECT id, dispatch_status FROM archive_dispatch WHERE student_id = ? AND is_deleted = 0',
                (sid,)
            ).fetchone()
            if current:
                if current['dispatch_status'] == STATUS_STUDY:
                    skipped.append(f"{row['name']}：已是升学，跳过")
                    continue
                if current['dispatch_status'] == STATUS_SENT:
                    skipped.append(f"{row['name']}：已派遣，不能直接转升学")
                    continue
                conn.execute(
                    "UPDATE archive_dispatch SET dispatch_status = ?, agency_id = NULL, "
                    "agency_no = '', agency_name = '', agency_address = '', agency_phone = '', "
                    "dispatch_date = '', match_level = '', match_status = '无需派遣', "
                    "match_reason = '升学', operator = ?, updated_at = CURRENT_TIMESTAMP "
                    'WHERE id = ?',
                    (STATUS_STUDY, operator, current['id'])
                )
                marked += 1
                continue

            cfg = settings.get(row.get('school') or 1, {})
            conn.execute(
                '''INSERT INTO archive_dispatch (
                    batch_no, dispatch_no, student_id, student_no, id_card, student_name,
                    graduate_year, school, grade, admin_class, county_code, county_name,
                    origin_place, student_phone, parent_phone,
                    match_level, match_status, match_reason,
                    school_name, handler, handler_phone, receipt_address, receipt_postal,
                    dispatch_status, operator
                ) VALUES ('', '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '无需派遣', '升学',
                          ?, ?, ?, ?, ?, ?, ?)''',
                (sid, row.get('student_no') or '', row.get('id_card') or '', row.get('name') or '',
                 graduate_year_of(row.get('grade')), row.get('school'), row.get('grade') or '',
                 row.get('admin_class') or '', row['group_code'], row['group_name'],
                 row['origin_place'], row.get('student_phone') or '', row.get('parent_phone') or '',
                 cfg.get('school_name', ''), cfg.get('handler', ''), cfg.get('handler_phone', ''),
                 cfg.get('receipt_address', ''), cfg.get('receipt_postal', ''),
                 STATUS_STUDY, operator)
            )
            marked += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {'marked': marked, 'skipped': skipped}


def cancel_further_study(student_ids):
    ids = [int(x) for x in student_ids]
    if not ids:
        return 0
    conn = get_db()
    placeholders = ','.join('?' for _ in ids)
    cur = conn.execute(
        f"UPDATE archive_dispatch SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP "
        f"WHERE dispatch_status = ? AND is_deleted = 0 AND student_id IN ({placeholders})",
        [STATUS_STUDY] + ids
    )
    conn.commit()
    count = cur.rowcount
    conn.close()
    return count


def list_further_study(grade=None, county='', school=None):
    conn = get_db()
    sql = '''SELECT d.*, s.major_direction FROM archive_dispatch d
             LEFT JOIN students s ON s.id = d.student_id
             WHERE d.is_deleted = 0 AND d.dispatch_status = ?'''
    params = [STATUS_STUDY]
    if grade:
        sql += ' AND d.grade = ?'
        params.append(grade)
    if county:
        sql += ' AND d.county_code = ?'
        params.append(county)
    if school:
        sql += ' AND d.school = ?'
        params.append(int(school))
    sql += ' ORDER BY d.grade DESC, d.county_code, d.student_name'
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    for r in rows:
        r['updated_at'] = to_local_time(r.get('updated_at'))
    return rows


def mark_dispatches_invalid(student_ids, operator=''):
    """毕业撤销联动：把相关有效派遣记录标为已失效（留痕不删）。"""
    ids = [int(x) for x in student_ids]
    if not ids:
        return 0
    conn = get_db()
    placeholders = ','.join('?' for _ in ids)
    cur = conn.execute(
        f"UPDATE archive_dispatch SET dispatch_status = ?, operator = ?, "
        f"updated_at = CURRENT_TIMESTAMP WHERE is_deleted = 0 AND dispatch_status != ? "
        f"AND student_id IN ({placeholders})",
        [STATUS_INVALID, operator, STATUS_INVALID] + ids
    )
    conn.commit()
    count = cur.rowcount
    conn.close()
    return count


# ---------------------------------------------------------------- 导出
# 不出转递单的状态：已退回（档案已退回，待改机构重派）、已失效（毕业已撤销）、
# 升学（档案转录取院校，无需派遣）
EXPORT_EXCLUDED_STATUSES = (STATUS_RETURNED, STATUS_INVALID, STATUS_STUDY)


def build_export_rows(batch_no, redispatch_only=False):
    """组装 docx 模板填充所需的行数据（含年月日拆分）。

    redispatch_only=True：只取「曾退档且已重新派遣」的记录，用于打印重派单；
    默认：取待派遣 + 已派遣，排除退档/失效/升学，以及人工标记「无法派遣」的学生。
    """
    rows = get_batch_rows(batch_no)
    conn = get_db()
    held_ids = {r['student_id'] for r in conn.execute(
        'SELECT student_id FROM archive_hold WHERE released = 0').fetchall()}
    # 转递单上的接收机构信息取字典最新值（机构更名/改地址后重印即生效）；
    # 机构记录不存在时回退为批次快照
    agency_ids = tuple({r['agency_id'] for r in rows if r.get('agency_id')})
    agencies = {}
    if agency_ids:
        qmarks = ','.join('?' * len(agency_ids))
        agencies = {
            r['id']: dict(r) for r in conn.execute(
                'SELECT id, agency_no, agency_name, address, phone FROM talent_agency '
                f'WHERE id IN ({qmarks})', agency_ids).fetchall()
        }
    conn.close()
    result = []
    for row in rows:
        if row.get('student_id') in held_ids:
            continue
        status = row.get('dispatch_status')
        if redispatch_only:
            if status != STATUS_SENT or not (row.get('returned_at') or '').strip():
                continue
        elif status in EXPORT_EXCLUDED_STATUSES:
            continue
        agency = agencies.get(row.get('agency_id'))
        if agency:
            row['agency_no'] = agency['agency_no'] or row.get('agency_no') or ''
            row['agency_name'] = agency['agency_name'] or row.get('agency_name') or ''
            row['agency_address'] = agency['address'] or row.get('agency_address') or ''
            row['agency_phone'] = agency['phone'] or row.get('agency_phone') or ''
        date = (row.get('dispatch_date') or '').strip()
        # 历史批次兼容：旧数据生成时未写 dispatch_date（created_at 为 UTC，
        # 直接取会差一天）；未派遣/已退回的按导出当天（本地）填充
        if not date and row.get('dispatch_status') in (STATUS_PENDING, STATUS_RETURNED):
            date = datetime.now().strftime('%Y-%m-%d')
        year = month = day = ''
        m = re.match(r'(\d{4})-(\d{1,2})-(\d{1,2})', date)
        if m:
            year, month, day = str(int(m.group(1))), str(int(m.group(2))), str(int(m.group(3)))
        item = dict(row)
        item.update({
            'dispatch_year': year,
            'dispatch_month': month,
            'dispatch_day': day,
        })
        result.append(item)
    return result


def get_dispatch_detail_rows(start_date=None, end_date=None, school=None, grade=None, batch_nos=None):
    """派遣明细（Excel 导出用）：按派遣日期范围跨区县汇总。

    只取有实际派遣日期的记录（升学、已退回等日期为空的记录不参与报销口径）；
    school / grade 为空表示不限制；batch_nos 为空表示不限制批次。
    """
    sql = ("SELECT d.*, s.address, s.major_direction, s.name_pinyin "
           "FROM archive_dispatch d "
           "LEFT JOIN students s ON s.id = d.student_id "
           "WHERE d.is_deleted = 0 "
           "AND LENGTH(COALESCE(d.dispatch_date, '')) > 0")
    params = []
    if start_date:
        sql += ' AND d.dispatch_date >= ?'
        params.append(start_date)
    if end_date:
        sql += ' AND d.dispatch_date <= ?'
        params.append(end_date)
    if school:
        sql += ' AND d.school = ?'
        params.append(int(school))
    if grade:
        sql += ' AND d.grade = ?'
        params.append(grade)
    if batch_nos:
        placeholders = ','.join('?' for _ in batch_nos)
        sql += f' AND d.batch_no IN ({placeholders})'
        params.extend(batch_nos)
    sql += ' ORDER BY d.dispatch_date, d.county_code, d.student_no'
    conn = get_db()
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]
