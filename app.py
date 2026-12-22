"""
=============================================================================
File Name   : app.py
Project     : Rise of Kingdoms (ROK) Kingdom Account Management System
Version     : 2.1 (Pass 4 4-Option Status, Hours & Manual Governor Maintenance)
Author      : ROK Kingdom Management Team
Created     : 2026-10-21
Description : Flask core server application providing REST APIs for player 
              searches, farm batch bindings/unbindings, admin CSV upload, 
              manual governor maintenance, Pass 4 march & hours statistics.
=============================================================================
"""

import os
import io
import csv
import sqlite3
from datetime import datetime, timezone, timedelta
import psycopg2
from psycopg2.pool import SimpleConnectionPool
from psycopg2.extras import RealDictCursor, execute_values
from flask import Flask, render_template, request, jsonify

app = Flask(__name__)

# ---------------------------------------------------------------------------
# 1. 建立长连接池（避免每次请求都重新连接数据库）
# ---------------------------------------------------------------------------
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

def ensure_pass4_table(cursor, is_pg):
    """确保 SQLite 本地环境下也存在 pass4_stats 表及 hours 字段"""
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

def get_latest_update_info(cursor):
    """查询 governors 表最新更新时间戳并判断是否为今日 (UTC+8)"""
    last_updated_str = "未知 / Unknown"
    is_today = False
    try:
        cursor.execute('SELECT MAX(updated_at) AS latest FROM governors')
        latest_row = cursor.fetchone()
        if latest_row and latest_row['latest']:
            latest_val = latest_row['latest']
            tz_8 = timezone(timedelta(hours=8))
            if isinstance(latest_val, str):
                dt = datetime.fromisoformat(latest_val.replace('Z', '+00:00'))
            else:
                dt = latest_val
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
# 路由与 API
# ---------------------------------------------------------------------------
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/status')
def api_status():
    """供前台页面打开时立即获取最新数据更新日期"""
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        last_updated_str, is_today = get_latest_update_info(cursor)
        cursor.close()
        return jsonify({
            'last_updated': last_updated_str,
            'is_today': is_today
        })
    finally:
        release_db(conn, is_pg)

@app.route('/api/search/<int:gov_id>')
def search_gov(gov_id):
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_pass4_table(cursor, is_pg)
        placeholder = '%s' if is_pg else '?'

        # 1. 检查是否为农场号
        query_farm = f'SELECT main_id FROM bindings WHERE farm_id = {placeholder}'
        cursor.execute(query_farm, (gov_id,))
        farm_check = cursor.fetchone()
        
        if farm_check:
            farm_dict = dict(farm_check)
            return jsonify({
                'status': 'redirect', 
                'main_id': farm_dict['main_id'], 
                'msg': 'Farm account detected, redirected to main. / 该账号为农场号，已自动跳转至主账号。'
            })

        # 2. 查询主账号
        query_main = f'''
            SELECT "Governor ID" AS id, 
                   "Governor Name" AS name, 
                   "Power" AS power, 
                   "Total KP" AS kp,
                   "CH" AS ch
            FROM governors WHERE "Governor ID" = {placeholder}
        '''
        cursor.execute(query_main, (gov_id,))
        gov_row = cursor.fetchone()
        
        if not gov_row:
            return jsonify({'status': 'error', 'msg': 'ID not found in database. / 未查找到该账号 ID，请检查。'})

        gov = dict(gov_row)

        # 3. 查询该主账号是否已登记关四统计
        pass4_info = None
        try:
            cursor.execute(
                f'SELECT marches, status, COALESCE(hours, 0) AS hours, updated_at FROM pass4_stats WHERE gov_id = {placeholder}',
                (gov_id,)
            )
            p4_row = cursor.fetchone()
            if p4_row:
                p4_dict = dict(p4_row)
                p4_dict['hours'] = float(p4_dict.get('hours') or 0)
                u_val = p4_dict.get('updated_at')
                if u_val:
                    tz_8 = timezone(timedelta(hours=8))
                    dt = datetime.fromisoformat(u_val.replace('Z', '+00:00')) if isinstance(u_val, str) else u_val
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    p4_dict['updated_at'] = dt.astimezone(tz_8).strftime('%Y-%m-%d %H:%M')
                pass4_info = p4_dict
        except Exception:
            pass

        # 4. 查询名下农场号
        query_farms = f'''
            SELECT g."Governor ID" AS id, 
                   g."Governor Name" AS name, 
                   g."Power" AS power, 
                   g."Total KP" AS kp,
                   g."CH" AS ch
            FROM bindings b 
            JOIN governors g ON b.farm_id = g."Governor ID" 
            WHERE b.main_id = {placeholder} 
            ORDER BY g."Power" DESC
        '''
        cursor.execute(query_farms, (gov_id,))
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
    """保存或更新玩家的关四野战部队数量、参加状态（4选1）及可参战小时数"""
    data = request.json or {}
    gov_id = data.get('gov_id')
    marches = data.get('marches')
    status = data.get('status')
    hours_raw = data.get('hours', 0)

    if not gov_id:
        return jsonify({'status': 'error', 'msg': '缺少玩家 ID / Missing Governor ID'})

    if status not in ('self', 'pilot', 'both', 'absent'):
        return jsonify({'status': 'error', 'msg': '请选择有效的参加状态 / Invalid status'})

    try:
        marches_int = int(marches)
        if marches_int < 1 or marches_int > 7:
            return jsonify({'status': 'error', 'msg': '野战部队数量必须在 1 到 7 之间 / Marches must be 1-7'})
    except (ValueError, TypeError):
        return jsonify({'status': 'error', 'msg': '请输入有效的部队数量 (1-7)'})

    try:
        hours_val = float(hours_raw or 0)
        if hours_val < 0:
            hours_val = 0
    except (ValueError, TypeError):
        hours_val = 0

    conn, is_pg = get_db()
    try:
        cursor = conn.cursor()
        ensure_pass4_table(cursor, is_pg)

        if is_pg:
            cursor.execute('''
                INSERT INTO pass4_stats (gov_id, marches, status, hours, updated_at)
                VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (gov_id) DO UPDATE
                SET marches = EXCLUDED.marches,
                    status = EXCLUDED.status,
                    hours = EXCLUDED.hours,
                    updated_at = NOW()
            ''', (int(gov_id), marches_int, status, hours_val))
        else:
            cursor.execute('''
                INSERT INTO pass4_stats (gov_id, marches, status, hours, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(gov_id) DO UPDATE SET
                    marches = excluded.marches,
                    status = excluded.status,
                    hours = excluded.hours,
                    updated_at = CURRENT_TIMESTAMP
            ''', (int(gov_id), marches_int, status, hours_val))

        conn.commit()
        cursor.close()
        return jsonify({'status': 'success', 'msg': '✅ 关四信息已保存！ / Pass 4 info saved!'})
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'msg': '保存失败 / Save failed: ' + str(e)})
    finally:
        release_db(conn, is_pg)

@app.route('/api/admin/pass4')
def admin_pass4():
    """管理员后台获取关四统计列表、有效总部队数（忽略无法参加）及可参战时长"""
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        ensure_pass4_table(cursor, is_pg)

        cursor.execute('''
            SELECT p.gov_id AS id,
                   COALESCE(g."Governor Name", '未知玩家') AS name,
                   COALESCE(g."CH", 0) AS ch,
                   COALESCE(g."Power", 0) AS power,
                   COALESCE(g."Total KP", 0) AS kp,
                   p.marches,
                   p.status,
                   COALESCE(p.hours, 0) AS hours,
                   p.updated_at
            FROM pass4_stats p
            LEFT JOIN governors g ON p.gov_id = g."Governor ID"
            ORDER BY g."Power" DESC NULLS LAST, p.updated_at DESC
        ''' if is_pg else '''
            SELECT p.gov_id AS id,
                   COALESCE(g."Governor Name", '未知玩家') AS name,
                   COALESCE(g."CH", 0) AS ch,
                   COALESCE(g."Power", 0) AS power,
                   COALESCE(g."Total KP", 0) AS kp,
                   p.marches,
                   p.status,
                   COALESCE(p.hours, 0) AS hours,
                   p.updated_at
            FROM pass4_stats p
            LEFT JOIN governors g ON p.gov_id = g."Governor ID"
            ORDER BY g."Power" DESC, p.updated_at DESC
        ''')
        rows = cursor.fetchall() or []

        tz_8 = timezone(timedelta(hours=8))
        records = []
        total_valid_marches = 0
        count_self = 0
        count_pilot = 0
        count_both = 0
        count_absent = 0

        for r in rows:
            d = dict(r)
            d['hours'] = float(d.get('hours') or 0)
            u_val = d.get('updated_at')
            if u_val:
                dt = datetime.fromisoformat(u_val.replace('Z', '+00:00')) if isinstance(u_val, str) else u_val
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                d['updated_at'] = dt.astimezone(tz_8).strftime('%Y-%m-%d %H:%M')
            else:
                d['updated_at'] = '-'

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

@app.route('/api/bind', methods=['POST'])
def bind_farm():
    data = request.json or {}
    main_id = data.get('main_id')
    farm_ids = data.get('farm_ids', [])
    
    if not farm_ids and data.get('farm_id'):
        farm_ids = [data.get('farm_id')]

    if not farm_ids:
        return jsonify({'status': 'error', 'msg': 'No farm IDs provided! / 未提供任何待绑定的小号 ID！'})

    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()
        p = '%s' if is_pg else '?'

        bound_success = []
        errors = []

        for farm_id in farm_ids:
            try:
                farm_id = int(farm_id)
            except ValueError:
                errors.append(f'ID {farm_id}: Invalid ID format! / ID 格式不正确！')
                continue

            if int(main_id) == farm_id:
                errors.append(f'ID {farm_id}: Cannot bind yourself! / 不能绑定自己！')
                continue

            cursor.execute(f'SELECT "Governor Name" FROM governors WHERE "Governor ID" = {p}', (farm_id,))
            farm_info = cursor.fetchone()
            if not farm_info:
                errors.append(f'ID {farm_id}: ID not found! / 账号不存在！')
                continue

            cursor.execute(f'SELECT 1 FROM bindings WHERE farm_id = {p}', (farm_id,))
            if cursor.fetchone():
                errors.append(f'ID {farm_id}: Already bound to another main! / 已被其他账号绑定！')
                continue

            cursor.execute(f'SELECT 1 FROM bindings WHERE main_id = {p}', (farm_id,))
            if cursor.fetchone():
                errors.append(f'ID {farm_id}: Already a Main Account! / 该账号已是主账号且绑定了农场！')
                continue

            cursor.execute(
                f'INSERT INTO bindings (main_id, farm_id, bind_date) VALUES ({p}, {p}, CURRENT_TIMESTAMP)', 
                (main_id, farm_id)
            )
            bound_success.append(farm_id)

        conn.commit()
        cursor.close()

        if errors and not bound_success:
            return jsonify({'status': 'error', 'msg': '<br>'.join(errors)})
        elif errors and bound_success:
            return jsonify({'status': 'warning', 'msg': f'部分绑定成功！<br>失败原因：<br>' + '<br>'.join(errors)})
        
        return jsonify({'status': 'success', 'msg': f'成功绑定 {len(bound_success)} 个农场账号！ / Successfully bound!'})

    except Exception as e:
        return jsonify({'status': 'error', 'msg': 'Failed / 绑定失败：' + str(e)})
    finally:
        release_db(conn, is_pg)

@app.route('/api/unbind', methods=['POST'])
def unbind_farm():
    data = request.json or {}
    farm_id = data.get('farm_id')
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor()
        p = '%s' if is_pg else '?'
        cursor.execute(f'DELETE FROM bindings WHERE farm_id = {p}', (farm_id,))
        conn.commit()
        cursor.close()
        return jsonify({'status': 'success', 'msg': 'Unbound successfully! / 解绑成功！'})
    except Exception as e:
        return jsonify({'status': 'error', 'msg': 'Failed / 解绑失败：' + str(e)})
    finally:
        release_db(conn, is_pg)

@app.route('/admin')
def admin():
    return render_template('admin.html')

@app.route('/api/admin/governor/save', methods=['POST'])
def save_governor_manual():
    """管理员手动新增或更新单个玩家信息"""
    data = request.json or {}
    gov_id_raw = str(data.get('id', '')).strip()
    name = str(data.get('name', '')).strip()
    
    if not gov_id_raw or not gov_id_raw.isdigit():
        return jsonify({'status': 'error', 'msg': '请输入有效的数字 Governor ID！'})
    if not name:
        return jsonify({'status': 'error', 'msg': '玩家名称不能为空！'})

    gov_id = int(gov_id_raw)
    
    def clean_int(val):
        s = str(val or '0').replace(',', '').strip()
        try:
            return int(float(s))
        except ValueError:
            return 0

    ch = clean_int(data.get('ch', 25))
    power = clean_int(data.get('power', 0))
    kp = clean_int(data.get('kp', 0))
    clickable = 'TRUE' if data.get('clickable', True) else 'FALSE'

    conn, is_pg = get_db()
    try:
        cursor = conn.cursor()
        if is_pg:
            cursor.execute('''
                INSERT INTO governors ("Governor ID", "Governor Name", "Power", "Total KP", "Clickable", "CH", updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT ("Governor ID") DO UPDATE SET
                    "Governor Name" = EXCLUDED."Governor Name",
                    "Power" = EXCLUDED."Power",
                    "Total KP" = EXCLUDED."Total KP",
                    "Clickable" = EXCLUDED."Clickable",
                    "CH" = EXCLUDED."CH",
                    updated_at = NOW()
            ''', (gov_id, name, power, kp, clickable, ch))
        else:
            cursor.execute('''
                INSERT INTO governors ("Governor ID", "Governor Name", "Power", "Total KP", "Clickable", "CH", updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT("Governor ID") DO UPDATE SET
                    "Governor Name" = excluded."Governor Name",
                    "Power" = excluded."Power",
                    "Total KP" = excluded."Total KP",
                    "Clickable" = excluded."Clickable",
                    "CH" = excluded."CH",
                    updated_at = CURRENT_TIMESTAMP
            ''', (gov_id, name, power, kp, clickable, ch))

        conn.commit()
        cursor.close()
        return jsonify({
            'status': 'success',
            'msg': f'✅ 已保存玩家：{name} (ID: {gov_id})'
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'status': 'error', 'msg': f'保存失败：{str(e)}'})
    finally:
        release_db(conn, is_pg)

@app.route('/api/admin/upload_csv', methods=['POST'])
def upload_csv():
    if 'file' not in request.files:
        return jsonify({'status': 'error', 'msg': '未找到上传的文件 / No file uploaded'})
    
    file = request.files['file']
    if not file.filename.endswith('.csv'):
        return jsonify({'status': 'error', 'msg': '请上传 .csv 格式的文件 / Please upload a CSV file'})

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
            gov_id = int(gov_id_raw)
            name = str(row.get('Governor Name', '')).strip()
            
            def clean_int(val):
                s = str(val or '0').replace(',', '').strip()
                try:
                    return int(float(s))
                except ValueError:
                    return 0

            power = clean_int(row.get('Power'))
            kp = clean_int(row.get('Total KP'))
            ch = clean_int(row.get('CH'))
            clickable = str(row.get('Clickable', 'TRUE')).strip() or 'TRUE'

            rows_to_insert.append((gov_id, name, power, kp, clickable, ch))

        if not rows_to_insert:
            return jsonify({'status': 'error', 'msg': 'CSV 中没有解析到有效玩家数据！'})

        conn, is_pg = get_db()
        try:
            cursor = conn.cursor()
            if is_pg:
                cursor.execute('TRUNCATE TABLE governors;')
                insert_sql = '''
                    INSERT INTO governors ("Governor ID", "Governor Name", "Power", "Total KP", "Clickable", "CH", updated_at)
                    VALUES %s
                '''
                execute_values(
                    cursor, 
                    insert_sql, 
                    rows_to_insert, 
                    template='(%s, %s, %s, %s, %s, %s, NOW())'
                )
            else:
                cursor.execute('DELETE FROM governors;')
                cursor.executemany('''
                    INSERT INTO governors ("Governor ID", "Governor Name", "Power", "Total KP", "Clickable", "CH", updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ''', rows_to_insert)
            
            conn.commit()
            cursor.close()
            return jsonify({
                'status': 'success', 
                'msg': f'✅ 成功导入 {len(rows_to_insert)} 条最新玩家数据！绑定关系与关四登记已完整保留。'
            })
        except Exception as db_err:
            conn.rollback()
            return jsonify({'status': 'error', 'msg': f'数据库写入失败：{str(db_err)}'})
        finally:
            release_db(conn, is_pg)

    except Exception as e:
        return jsonify({'status': 'error', 'msg': f'文件解析异常：{str(e)}'})

@app.route('/api/admin/data')
def admin_data():
    conn, is_pg = get_db()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor) if is_pg else conn.cursor()

        last_updated_str, is_today = get_latest_update_info(cursor)

        cursor.execute('''
            SELECT "Governor ID" AS id, "Governor Name" AS name, "Power" AS power, "Total KP" AS kp, "CH" AS ch 
            FROM governors 
            WHERE "Clickable" = 'FALSE' OR "Clickable" = '0' 
            ORDER BY "Power" DESC
        ''')
        hidden = [dict(r) for r in cursor.fetchall() or []]

        cursor.execute('''
            SELECT "Governor ID" AS id, "Governor Name" AS name, "Power" AS power, "Total KP" AS kp, "CH" AS ch 
            FROM governors 
            WHERE ("Clickable" = 'TRUE' OR "Clickable" = '1' OR "Clickable" IS NULL) 
            AND "Power" >= 30000000 
            AND "Governor ID" NOT IN (SELECT main_id FROM bindings)
            AND "Governor ID" NOT IN (SELECT farm_id FROM bindings)
            ORDER BY "Power" DESC
        ''')
        unbound_high = [dict(r) for r in cursor.fetchall() or []]

        cursor.execute('''
            SELECT "Governor ID" AS id, "Governor Name" AS name, "Power" AS power, "Total KP" AS kp, "CH" AS ch 
            FROM governors 
            WHERE ("Clickable" = 'TRUE' OR "Clickable" = '1' OR "Clickable" IS NULL) 
            AND "Governor ID" NOT IN (SELECT farm_id FROM bindings)
            ORDER BY "Power" DESC
        ''')
        mains = [dict(r) for r in cursor.fetchall() or []]

        cursor.execute('''
            SELECT b.main_id, g."Governor ID" AS id, g."Governor Name" AS name, g."Power" AS power, g."Total KP" AS kp, g."CH" AS ch 
            FROM bindings b 
            JOIN governors g ON b.farm_id = g."Governor ID" 
            WHERE (g."Clickable" = 'TRUE' OR g."Clickable" = '1' OR g."Clickable" IS NULL)
            ORDER BY g."Power" DESC
        ''')
        all_farms = [dict(r) for r in cursor.fetchall() or []]

        farms_by_main = {}
        for f in all_farms:
            m_id = f['main_id']
            if m_id not in farms_by_main:
                farms_by_main[m_id] = []
            farms_by_main[m_id].append(f)

        hierarchy = []
        for m in mains:
            m_id = m['id']
            farms = farms_by_main.get(m_id, [])
            farms_processed = []
            for f in farms:
                f_copy = dict(f)
                f_copy['kp_warning'] = f_copy['kp'] > m['kp']
                farms_processed.append(f_copy)

            hierarchy.append({
                'main': m,
                'farms': farms_processed
            })

        cursor.close()
        return jsonify({
            'last_updated': last_updated_str,
            'is_today': is_today,
            'hidden': hidden, 
            'unbound_high': unbound_high, 
            'hierarchy': hierarchy
        })
    finally:
        release_db(conn, is_pg)

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=True)
