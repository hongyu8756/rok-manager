"""
=============================================================================
File Name   : app.py
Project     : Rise of Kingdoms (ROK) Kingdom Account Management System
Version     : 2.5 (Removed Pass 4 Time/Slots, Added Rally Leads Management)
Author      : ROK Kingdom Management Team
Updated     : 2026-12-22
Description : Flask core server application providing REST APIs for player 
              searches, farm batch bindings/unbindings, lossless CSV upload, 
              soft delete/restore, audit logging, Pass 4 registration (no hours),
              and Rally Leads (车头) management.
=============================================================================
"""

import os
import io
import csv
import sqlite3
from functools import wraps
from datetime import datetime, timezone, timedelta
import psycopg2
from psycopg2.pool import SimpleConnectionPool
from psycopg2.extras import RealDictCursor, execute_values
from flask import Flask, render_template, request, jsonify

app = Flask(__name__)

# ---------------------------------------------------------------------------
# 1. 管理员密码与数据库连接池
# ---------------------------------------------------------------------------
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '888888')

db_url = os.environ.get('DATABASE_URL')
pg_pool = None

if db_url:
    if db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql://", 1)
    pg_pool = SimpleConnectionPool(1, 10, db_url)

def get_db():
    if pg_pool:
        conn = pg_pool.getconn()
        return conn, True
    else:
        conn = sqlite3.connect('rok_data.db')
        conn.row_factory = sqlite3.Row
        return conn, False

def release_db(conn, is_pg):
    if is_pg and pg_pool:
        pg_pool.putconn(conn)
    elif not is_pg:
        conn.close()

def ensure_tables(cursor, is_pg):
    """确保 SQLite/PostgreSQL 环境下存在所需表结构"""
    if not is_pg:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS pass4_stats (
                gov_id INTEGER PRIMARY KEY,
                marches INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'self',
                hours REAL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS rally_leads (
                gov_id INTEGER PRIMARY KEY,
                troop_types TEXT NOT NULL DEFAULT '',
                notes TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                target_id INTEGER NULL,
                detail TEXT NOT NULL,
                actor TEXT DEFAULT 'admin',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
    else:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS rally_leads (
                gov_id BIGINT PRIMARY KEY,
                troop_types TEXT NOT NULL DEFAULT '',
                notes TEXT DEFAULT '',
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        ''')

def log_action(cursor, is_pg, action, target_id, detail, actor='admin'):
    """写入操作历史日志"""
    try:
        if is_pg:
            cursor.execute(
                'INSERT INTO audit_logs (action, target_id, detail, actor, created_at) VALUES (%s, %s, %s, %s, NOW())',
                (action, target_id, detail, actor)
            )
        else:
            cursor.execute(
                'INSERT INTO audit_logs (action, target_id, detail, actor, created_at) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)',
                (action, target_id, detail, actor)
            )
    except Exception:
        pass

def require_admin(f):
    """管理员接口密码校验装饰器"""
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('X-Admin-Password', '')
        if not token or token != ADMIN_PASSWORD:
            return jsonify({'status': 'unauthorized', 'msg': '管理员密码错误或未登录 / Unauthorized'}), 401
        return f(*args, **kwargs)
    return decorated

def format_dt(val):
    if not val:
        return '-'
    tz_8 = timezone(timedelta(hours=8))
    dt = datetime.fromisoformat(val.replace('Z', '+00:00')) if isinstance(val, str) else val
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz_8).strftime('%Y-%m-%d %H:%M')

def get_latest_update_info(cursor):
    """查询 governors 表最新更新时间戳并判断是否为今日 (UTC+8)"""
    last_updated_str = "未知 / Unknown"
    is_today = False
    try:
        cursor.execute('SELECT MAX(updated_at) AS latest FROM governors WHERE COALESCE(is_deleted, FALSE) = FALSE')
        latest_row = cursor.fetchone()
        if latest_row and latest_row['latest']:
            latest_val = latest_row['latest']
            tz_8 = timezone(timedelta(hours=8))
            dt = datetime.fromisoformat(latest_val.replace('Z', '+00:00')) if isinstance(latest_val, str) else latest_val
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt_local = dt.astimezone(tz_8)
            now_local = datetime.now(tz_8)
            is_today = (dt_local.date() == now_local.date())
            last_updated_str = dt_local.strftime('%Y-%m-%d %H:%M')
    except Exception:
        pass
    return last_updated_str, is_today

# ---------------------------------------------------------------------------
# 前台公开路由与 API
# ---------------------------------------------------------------------------
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/status')
def api_status():
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        last_updated_str, is_today = get_latest_update_info(cursor)
        cursor.close()
        return jsonify({'last_updated': last_updated_str, 'is_today': is_today})
    finally:
        release_db(conn, is_pg)

@app.route('/api/search/<int:gov_id>')
def search_gov(gov_id):
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_tables(cursor, is_pg)
        p = '%s' if is_pg else '?'

        # 1. 检查是否为农场号（仅在未删除状态下生效）
        cursor.execute(f'''
            SELECT b.main_id FROM bindings b
            JOIN governors g ON b.farm_id = g."Governor ID"
            WHERE b.farm_id = {p} AND COALESCE(g.is_deleted, FALSE) = FALSE
        ''', (gov_id,))
        farm_check = cursor.fetchone()
        if farm_check:
            return jsonify({
                'status': 'redirect',
                'main_id': dict(farm_check)['main_id'],
                'msg': 'Farm account detected, redirected to main. / 该账号为农场号，已自动跳转至主账号。'
            })

        # 2. 查询主账号（过滤回收站玩家）
        cursor.execute(f'''
            SELECT "Governor ID" AS id, "Governor Name" AS name, "Power" AS power, "Total KP" AS kp, "CH" AS ch
            FROM governors
            WHERE "Governor ID" = {p} AND COALESCE(is_deleted, FALSE) = FALSE
        ''', (gov_id,))
        gov_row = cursor.fetchone()
        if not gov_row:
            return jsonify({'status': 'error', 'msg': 'ID not found in database. / 未查找到该账号 ID，请检查。'})

        gov = dict(gov_row)

        # 3. 查询关四登记
        pass4_info = None
        try:
            cursor.execute(
                f'SELECT marches, status, updated_at FROM pass4_stats WHERE gov_id = {p}',
                (gov_id,)
            )
            p4_row = cursor.fetchone()
            if p4_row:
                p4_dict = dict(p4_row)
                p4_dict['updated_at'] = format_dt(p4_dict.get('updated_at'))
                pass4_info = p4_dict
        except Exception:
            pass

        # 4. 查询名下农场号（过滤回收站玩家）
        cursor.execute(f'''
            SELECT g."Governor ID" AS id, g."Governor Name" AS name, g."Power" AS power, g."Total KP" AS kp, g."CH" AS ch
            FROM bindings b
            JOIN governors g ON b.farm_id = g."Governor ID"
            WHERE b.main_id = {p} AND COALESCE(g.is_deleted, FALSE) = FALSE
            ORDER BY g."Power" DESC
        ''', (gov_id,))
        farms_rows = cursor.fetchall() or []

        farms_list = []
        kp_warnings = []
        farms_power_sum = 0
        for f in farms_rows:
            f_dict = dict(f)
            farms_power_sum += (f_dict.get('power') or 0)
            if f_dict['kp'] > gov['kp']:
                f_dict['kp_warning'] = True
                kp_warnings.append(f_dict['name'])
            else:
                f_dict['kp_warning'] = False
            farms_list.append(f_dict)

        total_power = (gov.get('power') or 0) + farms_power_sum
        cursor.close()
        return jsonify({
            'status': 'success',
            'gov': gov,
            'farms': farms_list,
            'farm_count': len(farms_list),
            'total_power': total_power,
            'kp_warnings': kp_warnings,
            'pass4': pass4_info
        })
    finally:
        release_db(conn, is_pg)

@app.route('/api/pass4/save', methods=['POST'])
def save_pass4():
    data = request.json or {}
    gov_id = data.get('gov_id')
    marches = data.get('marches')
    status = data.get('status')

    if not gov_id:
        return jsonify({'status': 'error', 'msg': '缺少玩家 ID / Missing Governor ID'})
    if status not in ('self', 'pilot', 'both', 'absent'):
        return jsonify({'status': 'error', 'msg': '请选择有效的参加状态 / Invalid status'})

    try:
        marches_int = int(marches)
        if marches_int < 1 or marches_int > 7:
            return jsonify({'status': 'error', 'msg': '野战部队数量必须在 1 到 7 之间 / Marches must be between 1 and 7'})
    except (ValueError, TypeError):
        return jsonify({'status': 'error', 'msg': '请输入有效的部队数量 (1-7) / Invalid marches count'})

    conn, is_pg = get_db()
    try:
        cursor = conn.cursor()
        ensure_tables(cursor, is_pg)
        if is_pg:
            cursor.execute('''
                INSERT INTO pass4_stats (gov_id, marches, status, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (gov_id) DO UPDATE
                SET marches = EXCLUDED.marches,
                    status = EXCLUDED.status,
                    updated_at = NOW()
            ''', (int(gov_id), marches_int, status))
        else:
            cursor.execute('''
                INSERT INTO pass4_stats (gov_id, marches, status, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(gov_id) DO UPDATE SET
                    marches = excluded.marches,
                    status = excluded.status,
                    updated_at = CURRENT_TIMESTAMP
            ''', (int(gov_id), marches_int, status))

        log_action(cursor, is_pg, '关四登记', int(gov_id), f'部队:{marches_int}队, 状态:{status}', actor='player')
        conn.commit()
        cursor.close()
        return jsonify({'status': 'success', 'msg': '✅ 关四信息已保存！ / Pass 4 info saved!'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'msg': '保存失败 / Save failed: ' + str(e)})
    finally:
        release_db(conn, is_pg)

@app.route('/api/bind', methods=['POST'])
def bind_farm():
    data = request.json or {}
    main_id = data.get('main_id')
    farm_ids = data.get('farm_ids', [])
    if not farm_ids and data.get('farm_id'):
        farm_ids = [data.get('farm_id')]
    if not farm_ids:
        return jsonify({'status': 'error', 'msg': '未提供任何待绑定的小号 ID！ / No farm IDs provided!'})

    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_tables(cursor, is_pg)
        p = '%s' if is_pg else '?'
        bound_success = []
        errors = []

        for farm_id in farm_ids:
            try:
                farm_id = int(farm_id)
            except ValueError:
                errors.append(f'ID {farm_id}: 格式不正确 / Invalid ID format')
                continue

            if int(main_id) == farm_id:
                errors.append(f'ID {farm_id}: 不能绑定自己 / Cannot bind self')
                continue

            cursor.execute(f'SELECT "Governor Name" FROM governors WHERE "Governor ID" = {p} AND COALESCE(is_deleted, FALSE) = FALSE', (farm_id,))
            if not cursor.fetchone():
                errors.append(f'ID {farm_id}: 账号不存在 / Account not found')
                continue

            cursor.execute(f'SELECT 1 FROM bindings WHERE farm_id = {p}', (farm_id,))
            if cursor.fetchone():
                errors.append(f'ID {farm_id}: 已被其他账号绑定 / Already bound')
                continue

            cursor.execute(f'SELECT 1 FROM bindings WHERE main_id = {p}', (farm_id,))
            if cursor.fetchone():
                errors.append(f'ID {farm_id}: 该账号已是主账号且绑定了农场 / Already a main account')
                continue

            cursor.execute(f'INSERT INTO bindings (main_id, farm_id, bind_date) VALUES ({p}, {p}, CURRENT_TIMESTAMP)', (main_id, farm_id))
            bound_success.append(farm_id)

        if bound_success:
            log_action(cursor, is_pg, '绑定农场', int(main_id), f'主号 {main_id} 绑定农场: {bound_success}', actor='player')
        conn.commit()
        cursor.close()

        if errors and not bound_success:
            return jsonify({'status': 'error', 'msg': '<br>'.join(errors)})
        elif errors and bound_success:
            return jsonify({'status': 'warning', 'msg': '部分绑定成功 / Partial success!<br>' + '<br>'.join(errors)})
        return jsonify({'status': 'success', 'msg': f'成功绑定 {len(bound_success)} 个农场账号！ / Successfully bound {len(bound_success)} farm(s)!'})
    except Exception as e:
        return jsonify({'status': 'error', 'msg': '绑定失败 / Failed: ' + str(e)})
    finally:
        release_db(conn, is_pg)

@app.route('/api/unbind', methods=['POST'])
def unbind_farm():
    data = request.json or {}
    farm_id = data.get('farm_id')
    actor = 'admin' if request.headers.get('X-Admin-Password') == ADMIN_PASSWORD else 'player'
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor()
        ensure_tables(cursor, is_pg)
        p = '%s' if is_pg else '?'
        cursor.execute(f'DELETE FROM bindings WHERE farm_id = {p}', (farm_id,))
        log_action(cursor, is_pg, '解绑农场', int(farm_id) if farm_id else None, f'解绑农场 ID: {farm_id}', actor=actor)
        conn.commit()
        cursor.close()
        return jsonify({'status': 'success', 'msg': '解绑成功！ / Unbound successfully!'})
    except Exception as e:
        return jsonify({'status': 'error', 'msg': '解绑失败 / Failed: ' + str(e)})
    finally:
        release_db(conn, is_pg)

# ---------------------------------------------------------------------------
# 管理员路由与受密码保护的 API
# ---------------------------------------------------------------------------
@app.route('/admin')
def admin():
    return render_template('admin.html')

@app.route('/api/admin/login', methods=['POST'])
def admin_login():
    data = request.json or {}
    pwd = str(data.get('password', ''))
    if pwd and pwd == ADMIN_PASSWORD:
        return jsonify({'status': 'success', 'msg': '登录成功'})
    return jsonify({'status': 'error', 'msg': '密码错误，请重试！'}), 401

@app.route('/api/admin/pass4')
@require_admin
def admin_pass4():
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_tables(cursor, is_pg)

        cursor.execute('''
            SELECT p.gov_id AS id,
                   COALESCE(g."Governor Name", '未知玩家') AS name,
                   COALESCE(g."CH", 0) AS ch,
                   COALESCE(g."Power", 0) AS power,
                   COALESCE(g."Total KP", 0) AS kp,
                   p.marches,
                   p.status,
                   p.updated_at
            FROM pass4_stats p
            LEFT JOIN governors g ON p.gov_id = g."Governor ID"
            WHERE COALESCE(g.is_deleted, FALSE) = FALSE
            ORDER BY g."Power" DESC NULLS LAST, p.updated_at DESC
        ''' if is_pg else '''
            SELECT p.gov_id AS id,
                   COALESCE(g."Governor Name", '未知玩家') AS name,
                   COALESCE(g."CH", 0) AS ch,
                   COALESCE(g."Power", 0) AS power,
                   COALESCE(g."Total KP", 0) AS kp,
                   p.marches,
                   p.status,
                   p.updated_at
            FROM pass4_stats p
            LEFT JOIN governors g ON p.gov_id = g."Governor ID"
            WHERE COALESCE(g.is_deleted, 0) = 0
            ORDER BY g."Power" DESC, p.updated_at DESC
        ''')
        rows = cursor.fetchall() or []

        records = []
        total_valid_marches = 0
        count_self = count_pilot = count_both = count_absent = 0

        for r in rows:
            d = dict(r)
            d['updated_at'] = format_dt(d.get('updated_at'))

            st = d.get('status')
            if st == 'self':
                count_self += 1
                total_valid_marches += int(d.get('marches') or 0)
            elif st == 'pilot':
                count_pilot += 1
                total_valid_marches += int(d.get('marches') or 0)
            elif st == 'both':
                count_both += 1
                total_valid_marches += int(d.get('marches') or 0)
            elif st == 'absent':
                count_absent += 1

            records.append(d)

        cursor.close()
        return jsonify({
            'records': records,
            'summary': {
                'total_registered': len(records),
                'total_valid_marches': total_valid_marches,
                'count_self': count_self,
                'count_pilot': count_pilot,
                'count_both': count_both,
                'count_absent': count_absent
            }
        })
    finally:
        release_db(conn, is_pg)

# ---------------------------------------------------------------------------
# 车头管理 API（多选兵种：archer, cavalry, leadership, infantry）
# ---------------------------------------------------------------------------
@app.route('/api/admin/rally_leads', methods=['GET'])
@require_admin
def get_rally_leads():
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_tables(cursor, is_pg)
        cursor.execute('''
            SELECT r.gov_id AS id,
                   COALESCE(g."Governor Name", '未知玩家') AS name,
                   COALESCE(g."CH", 0) AS ch,
                   COALESCE(g."Power", 0) AS power,
                   COALESCE(g."Total KP", 0) AS kp,
                   r.troop_types,
                   r.notes,
                   r.updated_at
            FROM rally_leads r
            LEFT JOIN governors g ON r.gov_id = g."Governor ID"
            ORDER BY g."Power" DESC NULLS LAST, r.updated_at DESC
        ''' if is_pg else '''
            SELECT r.gov_id AS id,
                   COALESCE(g."Governor Name", '未知玩家') AS name,
                   COALESCE(g."CH", 0) AS ch,
                   COALESCE(g."Power", 0) AS power,
                   COALESCE(g."Total KP", 0) AS kp,
                   r.troop_types,
                   r.notes,
                   r.updated_at
            FROM rally_leads r
            LEFT JOIN governors g ON r.gov_id = g."Governor ID"
            ORDER BY g."Power" DESC, r.updated_at DESC
        ''')
        rows = cursor.fetchall() or []
        leads = []
        for r in rows:
            d = dict(r)
            d['updated_at'] = format_dt(d.get('updated_at'))
            d['troop_types'] = d.get('troop_types') or ''
            d['notes'] = d.get('notes') or ''
            leads.append(d)
        cursor.close()
        return jsonify({'leads': leads})
    finally:
        release_db(conn, is_pg)

@app.route('/api/admin/rally_leads/save', methods=['POST'])
@require_admin
def save_rally_lead():
    data = request.json or {}
    gov_id_raw = str(data.get('gov_id', '')).strip()
    troop_types_raw = data.get('troop_types', [])
    notes = str(data.get('notes', '')).strip()

    if not gov_id_raw or not gov_id_raw.isdigit():
        return jsonify({'status': 'error', 'msg': '请输入有效的数字 Governor ID！'})

    valid_types = {'archer', 'cavalry', 'leadership', 'infantry'}
    if isinstance(troop_types_raw, str):
        selected = [t.strip() for t in troop_types_raw.split(',') if t.strip() in valid_types]
    else:
        selected = [str(t).strip() for t in (troop_types_raw or []) if str(t).strip() in valid_types]

    if not selected:
        return jsonify({'status': 'error', 'msg': '请至少选择一个兵种类型！'})

    gov_id = int(gov_id_raw)
    troop_str = ','.join(selected)

    conn, is_pg = get_db()
    try:
        cursor = conn.cursor()
        ensure_tables(cursor, is_pg)
        if is_pg:
            cursor.execute('''
                INSERT INTO rally_leads (gov_id, troop_types, notes, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (gov_id) DO UPDATE
                SET troop_types = EXCLUDED.troop_types,
                    notes = EXCLUDED.notes,
                    updated_at = NOW()
            ''', (gov_id, troop_str, notes))
        else:
            cursor.execute('''
                INSERT INTO rally_leads (gov_id, troop_types, notes, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(gov_id) DO UPDATE SET
                    troop_types = excluded.troop_types,
                    notes = excluded.notes,
                    updated_at = CURRENT_TIMESTAMP
            ''', (gov_id, troop_str, notes))

        log_action(cursor, is_pg, '设置车头', gov_id, f'兵种:{troop_str}, 备注:{notes or "无"}', actor='admin')
        conn.commit()
        cursor.close()
        return jsonify({'status': 'success', 'msg': f'✅ 已保存车头信息 (ID: {gov_id})'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'msg': f'保存失败：{str(e)}'})
    finally:
        release_db(conn, is_pg)

@app.route('/api/admin/rally_leads/delete', methods=['POST'])
@require_admin
def delete_rally_lead():
    data = request.json or {}
    gov_id_raw = str(data.get('gov_id', '')).strip()
    if not gov_id_raw or not gov_id_raw.isdigit():
        return jsonify({'status': 'error', 'msg': '无效的玩家 ID'})
    gov_id = int(gov_id_raw)
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor()
        ensure_tables(cursor, is_pg)
        p = '%s' if is_pg else '?'
        cursor.execute(f'DELETE FROM rally_leads WHERE gov_id = {p}', (gov_id,))
        log_action(cursor, is_pg, '移除车头', gov_id, f'从车头列表移除 ID: {gov_id}', actor='admin')
        conn.commit()
        cursor.close()
        return jsonify({'status': 'success', 'msg': f'✅ 已移除车头 (ID: {gov_id})'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'msg': f'操作失败：{str(e)}'})
    finally:
        release_db(conn, is_pg)

@app.route('/api/admin/governor/save', methods=['POST'])
@require_admin
def save_governor_manual():
    data = request.json or {}
    gov_id_raw = str(data.get('id', '')).strip()
    name = str(data.get('name', '')).strip()
    if not gov_id_raw or not gov_id_raw.isdigit():
        return jsonify({'status': 'error', 'msg': '请输入有效的数字 Governor ID！'})
    if not name:
        return jsonify({'status': 'error', 'msg': '玩家名称不能为空！'})

    gov_id = int(gov_id_raw)
    def clean_int(val):
        try:
            return int(float(str(val or '0').replace(',', '').strip()))
        except ValueError:
            return 0

    ch = clean_int(data.get('ch', 25))
    power = clean_int(data.get('power', 0))
    kp = clean_int(data.get('kp', 0))
    clickable = 'TRUE' if data.get('clickable', True) else 'FALSE'

    conn, is_pg = get_db()
    try:
        cursor = conn.cursor()
        ensure_tables(cursor, is_pg)
        if is_pg:
            cursor.execute('''
                INSERT INTO governors ("Governor ID", "Governor Name", "Power", "Total KP", "Clickable", "CH", updated_at, is_deleted, deleted_at)
                VALUES (%s, %s, %s, %s, %s, %s, NOW(), FALSE, NULL)
                ON CONFLICT ("Governor ID") DO UPDATE SET
                    "Governor Name" = EXCLUDED."Governor Name",
                    "Power" = EXCLUDED."Power",
                    "Total KP" = EXCLUDED."Total KP",
                    "Clickable" = EXCLUDED."Clickable",
                    "CH" = EXCLUDED."CH",
                    updated_at = NOW(),
                    is_deleted = FALSE,
                    deleted_at = NULL
            ''', (gov_id, name, power, kp, clickable, ch))
        else:
            cursor.execute('''
                INSERT INTO governors ("Governor ID", "Governor Name", "Power", "Total KP", "Clickable", "CH", updated_at, is_deleted, deleted_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, 0, NULL)
                ON CONFLICT("Governor ID") DO UPDATE SET
                    "Governor Name" = excluded."Governor Name",
                    "Power" = excluded."Power",
                    "Total KP" = excluded."Total KP",
                    "Clickable" = excluded."Clickable",
                    "CH" = excluded."CH",
                    updated_at = CURRENT_TIMESTAMP,
                    is_deleted = 0,
                    deleted_at = NULL
            ''', (gov_id, name, power, kp, clickable, ch))

        log_action(cursor, is_pg, '手动保存玩家', gov_id, f'名称:{name}, CH:{ch}, 战力:{power:,}, KP:{kp:,}', actor='admin')
        conn.commit()
        cursor.close()
        return jsonify({'status': 'success', 'msg': f'✅ 已保存玩家：{name} (ID: {gov_id})'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'msg': f'保存失败：{str(e)}'})
    finally:
        release_db(conn, is_pg)

@app.route('/api/admin/governor/delete', methods=['POST'])
@require_admin
def delete_governor():
    """软删除：移入回收站，可随时恢复"""
    data = request.json or {}
    gov_id_raw = str(data.get('id', '')).strip()
    if not gov_id_raw or not gov_id_raw.isdigit():
        return jsonify({'status': 'error', 'msg': '无效的玩家 ID'})

    gov_id = int(gov_id_raw)
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_tables(cursor, is_pg)
        p = '%s' if is_pg else '?'
        cursor.execute(f'SELECT "Governor Name" AS name FROM governors WHERE "Governor ID" = {p}', (gov_id,))
        row = cursor.fetchone()
        g_name = dict(row)['name'] if row else str(gov_id)

        if is_pg:
            cursor.execute('UPDATE governors SET is_deleted = TRUE, deleted_at = NOW() WHERE "Governor ID" = %s', (gov_id,))
        else:
            cursor.execute('UPDATE governors SET is_deleted = 1, deleted_at = CURRENT_TIMESTAMP WHERE "Governor ID" = ?', (gov_id,))

        log_action(cursor, is_pg, '移入回收站', gov_id, f'软删除玩家: {g_name} (ID: {gov_id})', actor='admin')
        conn.commit()
        cursor.close()
        return jsonify({'status': 'success', 'msg': f'🗑️ 已将 {g_name} 移入回收站（随时可在回收站恢复）'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'msg': f'操作失败：{str(e)}'})
    finally:
        release_db(conn, is_pg)

@app.route('/api/admin/governor/restore', methods=['POST'])
@require_admin
def restore_governor():
    """从回收站一键恢复玩家"""
    data = request.json or {}
    gov_id_raw = str(data.get('id', '')).strip()
    if not gov_id_raw or not gov_id_raw.isdigit():
        return jsonify({'status': 'error', 'msg': '无效的玩家 ID'})

    gov_id = int(gov_id_raw)
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_tables(cursor, is_pg)
        p = '%s' if is_pg else '?'
        cursor.execute(f'SELECT "Governor Name" AS name FROM governors WHERE "Governor ID" = {p}', (gov_id,))
        row = cursor.fetchone()
        g_name = dict(row)['name'] if row else str(gov_id)

        if is_pg:
            cursor.execute('UPDATE governors SET is_deleted = FALSE, deleted_at = NULL WHERE "Governor ID" = %s', (gov_id,))
        else:
            cursor.execute('UPDATE governors SET is_deleted = 0, deleted_at = NULL WHERE "Governor ID" = ?', (gov_id,))

        log_action(cursor, is_pg, '恢复玩家', gov_id, f'从回收站恢复玩家: {g_name} (ID: {gov_id})', actor='admin')
        conn.commit()
        cursor.close()
        return jsonify({'status': 'success', 'msg': f'♻️ 已成功恢复玩家：{g_name} (ID: {gov_id})'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'msg': f'恢复失败：{str(e)}'})
    finally:
        release_db(conn, is_pg)

@app.route('/api/admin/logs')
@require_admin
def admin_logs():
    """获取最近 200 条操作历史日志"""
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_tables(cursor, is_pg)
        cursor.execute('SELECT id, action, target_id, detail, actor, created_at FROM audit_logs ORDER BY created_at DESC LIMIT 200')
        rows = cursor.fetchall() or []
        logs = []
        for r in rows:
            d = dict(r)
            d['created_at'] = format_dt(d.get('created_at'))
            logs.append(d)
        cursor.close()
        return jsonify({'logs': logs})
    finally:
        release_db(conn, is_pg)

@app.route('/api/admin/upload_csv', methods=['POST'])
@require_admin
def upload_csv():
    if 'file' not in request.files:
        return jsonify({'status': 'error', 'msg': '未找到上传的文件'})
    file = request.files['file']
    if not file.filename.endswith('.csv'):
        return jsonify({'status': 'error', 'msg': '请上传 .csv 格式的文件'})

    try:
        raw_bytes = file.read()
        try:
            text_content = raw_bytes.decode('utf-8-sig')
        except UnicodeDecodeError:
            text_content = raw_bytes.decode('gbk', errors='ignore')

        reader = csv.DictReader(io.StringIO(text_content))
        if not reader.fieldnames or 'Governor ID' not in reader.fieldnames:
            return jsonify({'status': 'error', 'msg': 'CSV 格式不正确，缺少 "Governor ID" 列！'})

        rows_to_insert = []
        for row in reader:
            gov_id_raw = str(row.get('Governor ID', '')).strip()
            if not gov_id_raw or not gov_id_raw.isdigit():
                continue
            def clean_int(val):
                try:
                    return int(float(str(val or '0').replace(',', '').strip()))
                except ValueError:
                    return 0
            rows_to_insert.append((
                int(gov_id_raw),
                str(row.get('Governor Name', '')).strip(),
                clean_int(row.get('Power')),
                clean_int(row.get('Total KP')),
                str(row.get('Clickable', 'TRUE')).strip() or 'TRUE',
                clean_int(row.get('CH'))
            ))

        if not rows_to_insert:
            return jsonify({'status': 'error', 'msg': 'CSV 中没有解析到有效玩家数据！'})

        conn, is_pg = get_db()
        try:
            cursor = conn.cursor()
            ensure_tables(cursor, is_pg)
            if is_pg:
                insert_sql = '''
                    INSERT INTO governors ("Governor ID", "Governor Name", "Power", "Total KP", "Clickable", "CH", updated_at)
                    VALUES %s
                    ON CONFLICT ("Governor ID") DO UPDATE SET
                        "Governor Name" = EXCLUDED."Governor Name",
                        "Power" = EXCLUDED."Power",
                        "Total KP" = EXCLUDED."Total KP",
                        "Clickable" = EXCLUDED."Clickable",
                        "CH" = EXCLUDED."CH",
                        updated_at = NOW()
                '''
                execute_values(cursor, insert_sql, rows_to_insert, template='(%s, %s, %s, %s, %s, %s, NOW())')
            else:
                cursor.executemany('''
                    INSERT INTO governors ("Governor ID", "Governor Name", "Power", "Total KP", "Clickable", "CH", updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT("Governor ID") DO UPDATE SET
                        "Governor Name" = excluded."Governor Name",
                        "Power" = excluded."Power",
                        "Total KP" = excluded."Total KP",
                        "Clickable" = excluded."Clickable",
                        "CH" = excluded."CH",
                        updated_at = CURRENT_TIMESTAMP
                ''', rows_to_insert)

            log_action(cursor, is_pg, '上传 CSV', None, f'无损合并导入文件 {file.filename}，共 {len(rows_to_insert)} 条记录', actor='admin')
            conn.commit()
            cursor.close()
            return jsonify({'status': 'success', 'msg': f'✅ 成功合并更新 {len(rows_to_insert)} 条玩家数据！'})
        except Exception as db_err:
            conn.rollback()
            return jsonify({'status': 'error', 'msg': f'数据库写入失败：{str(db_err)}'})
        finally:
            release_db(conn, is_pg)
    except Exception as e:
        return jsonify({'status': 'error', 'msg': f'文件解析异常：{str(e)}'})

@app.route('/api/admin/data')
@require_admin
def admin_data():
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_tables(cursor, is_pg)

        last_updated_str, is_today = get_latest_update_info(cursor)

        cursor.execute('''
            SELECT "Governor ID" AS id, "Governor Name" AS name, "Power" AS power, "Total KP" AS kp, "CH" AS ch
            FROM governors
            WHERE COALESCE(is_deleted, FALSE) = FALSE AND ("Clickable" = 'FALSE' OR "Clickable" = '0')
            ORDER BY "Power" DESC
        ''')
        hidden = [dict(r) for r in cursor.fetchall() or []]

        cursor.execute('''
            SELECT "Governor ID" AS id, "Governor Name" AS name, "Power" AS power, "Total KP" AS kp, "CH" AS ch
            FROM governors
            WHERE COALESCE(is_deleted, FALSE) = FALSE
            AND ("Clickable" = 'TRUE' OR "Clickable" = '1' OR "Clickable" IS NULL)
            AND "Power" >= 30000000
            AND "Governor ID" NOT IN (SELECT main_id FROM bindings)
            AND "Governor ID" NOT IN (SELECT farm_id FROM bindings)
            ORDER BY "Power" DESC
        ''')
        unbound_high = [dict(r) for r in cursor.fetchall() or []]

        cursor.execute('''
            SELECT "Governor ID" AS id, "Governor Name" AS name, "Power" AS power, "Total KP" AS kp, "CH" AS ch
            FROM governors
            WHERE COALESCE(is_deleted, FALSE) = FALSE
            AND ("Clickable" = 'TRUE' OR "Clickable" = '1' OR "Clickable" IS NULL)
            AND "Power" >= 30000000
            AND "Governor ID" NOT IN (SELECT gov_id FROM pass4_stats)
            AND "Governor ID" NOT IN (SELECT farm_id FROM bindings)
            ORDER BY "Power" DESC
        ''')
        unregistered_pass4_high = [dict(r) for r in cursor.fetchall() or []]

        cursor.execute('''
            SELECT "Governor ID" AS id, "Governor Name" AS name, "Power" AS power, "Total KP" AS kp, "CH" AS ch, deleted_at
            FROM governors
            WHERE COALESCE(is_deleted, FALSE) = TRUE
            ORDER BY deleted_at DESC
        ''')
        trash_raw = cursor.fetchall() or []
        trash = []
        for t in trash_raw:
            td = dict(t)
            td['deleted_at'] = format_dt(td.get('deleted_at'))
            trash.append(td)

        cursor.execute('''
            SELECT "Governor ID" AS id, "Governor Name" AS name, "Power" AS power, "Total KP" AS kp, "CH" AS ch
            FROM governors
            WHERE COALESCE(is_deleted, FALSE) = FALSE
            AND ("Clickable" = 'TRUE' OR "Clickable" = '1' OR "Clickable" IS NULL)
            AND "Governor ID" NOT IN (SELECT farm_id FROM bindings)
            ORDER BY "Power" DESC
        ''')
        mains = [dict(r) for r in cursor.fetchall() or []]

        cursor.execute('''
            SELECT b.main_id, g."Governor ID" AS id, g."Governor Name" AS name, g."Power" AS power, g."Total KP" AS kp, g."CH" AS ch
            FROM bindings b
            JOIN governors g ON b.farm_id = g."Governor ID"
            WHERE COALESCE(g.is_deleted, FALSE) = FALSE
            AND (g."Clickable" = 'TRUE' OR g."Clickable" = '1' OR g."Clickable" IS NULL)
            ORDER BY g."Power" DESC
        ''')
        all_farms = [dict(r) for r in cursor.fetchall() or []]

        farms_by_main = {}
        for f in all_farms:
            farms_by_main.setdefault(f['main_id'], []).append(f)

        hierarchy = []
        for m in mains:
            farms = farms_by_main.get(m['id'], [])
            farms_processed = []
            for f in farms:
                fc = dict(f)
                fc['kp_warning'] = fc['kp'] > m['kp']
                farms_processed.append(fc)
            hierarchy.append({'main': m, 'farms': farms_processed})

        cursor.close()
        return jsonify({
            'last_updated': last_updated_str,
            'is_today': is_today,
            'hidden': hidden,
            'unbound_high': unbound_high,
            'unregistered_pass4_high': unregistered_pass4_high,
            'trash': trash,
            'hierarchy': hierarchy
        })
    finally:
        release_db(conn, is_pg)

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=True)
