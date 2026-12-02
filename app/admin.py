import csv
import io
import re
import secrets
import sqlite3
import time
import warnings
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, send_from_directory, session, url_for
from PIL import Image, ImageOps
from werkzeug.security import check_password_hash, generate_password_hash

from . import IST, STAGES, TRANSITIONS, db, instance, now, settings, timestamp

admin = Blueprint('admin', __name__)
DUMMY_PASSWORD = generate_password_hash(secrets.token_urlsafe(32))


def authorized(*roles):
    def decorator(view):
        @wraps(view)
        def guarded(*args, **kwargs):
            user = db().execute('SELECT * FROM admins WHERE id=?', (session.get('admin_id'),)).fetchone()
            if not user or user['version'] != session.get('version') or time.time() >= session.get('expires', 0):
                if request.method == 'GET':
                    return redirect(url_for('admin.login'))
                abort(403)
            if user['role'] not in roles:
                abort(403)
            g.admin = user
            return view(*args, **kwargs)
        return guarded
    return decorator


@admin.route('/admin/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip().lower()[:64]
        password = request.form.get('password', '')
        identity = request.remote_addr or 'unknown'
        epoch = int(time.time())
        connection = db()
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('DELETE FROM login_limits WHERE since<=?', (epoch - 900,))
            limit = connection.execute('SELECT attempts FROM login_limits WHERE identity=?', (identity,)).fetchone()
            if limit and limit['attempts'] >= 8:
                abort(429, 'Too many login attempts. Try again in 15 minutes.')
            connection.execute("""
                INSERT INTO login_limits VALUES(?,1,?) ON CONFLICT(identity) DO UPDATE SET attempts=attempts+1
            """, (identity, epoch))
        user = connection.execute('SELECT * FROM admins WHERE username=?', (username,)).fetchone()
        valid = len(password) <= 128 and check_password_hash(user['password'] if user else DUMMY_PASSWORD, password)
        if user and valid:
            session.clear()
            session.update(admin_id=user['id'], version=user['version'], expires=epoch + 7200)
            return redirect(url_for('admin.dashboard' if user['role'] == 'admin' else 'admin.kitchen'))
        return render_template('login.html', error='Invalid username or password.'), 401
    return render_template('login.html')


@admin.post('/admin/logout')
@authorized('admin', 'kitchen')
def logout():
    session.clear()
    return redirect(url_for('admin.login'))


def popularity():
    return db().execute("""
        SELECT m.name, SUM(i.quantity) AS portions FROM order_items i
        JOIN menu m ON m.id=i.item_id JOIN orders o ON o.id=i.order_id
        WHERE o.status='Collected' GROUP BY i.item_id ORDER BY portions DESC LIMIT 10
    """).fetchall()


def schedule():
    return db().execute("""
        SELECT p.starts,p.closed,COUNT(o.id) AS used FROM pickup_slots p
        LEFT JOIN orders o ON o.slot=p.starts AND o.status NOT IN ('Cancelled','Rejected')
        WHERE p.starts LIKE ? GROUP BY p.starts ORDER BY p.starts
    """, (f'{now().date()}%',)).fetchall()


@admin.get('/admin')
@authorized('admin', 'kitchen')
def dashboard():
    if g.admin['role'] == 'kitchen':
        return redirect(url_for('admin.kitchen'))
    connection = db()
    today = f'{now().date()}%'
    metrics = connection.execute("""
        SELECT status,COUNT(*) AS count,SUM(total) AS value FROM orders
        WHERE created LIKE ? GROUP BY status
    """, (today,)).fetchall()
    recent = connection.execute('SELECT * FROM orders ORDER BY id DESC LIMIT 8').fetchall()
    low = connection.execute('SELECT * FROM menu WHERE archived=0 AND stock<=low_stock ORDER BY stock').fetchall()
    return render_template('dashboard.html', metrics={row['status']: row for row in metrics},
                           recent=recent, low=low, popular=popularity(), slots=schedule(), config=settings())


@admin.get('/admin/kitchen')
@authorized('admin', 'kitchen')
def kitchen():
    orders = db().execute("""
        SELECT o.*, GROUP_CONCAT(i.quantity || ' × ' || i.name, ' · ') AS summary FROM orders o
        JOIN order_items i ON i.order_id=o.id
        WHERE (o.status IN ('Placed','Accepted','Preparing','Ready') OR o.slot LIKE ?) AND o.status NOT IN ('Cancelled','Rejected')
        AND instr(lower(o.token),lower(?))>0 GROUP BY o.id ORDER BY o.slot,o.id
    """, (f'{now().date()}%', request.args.get('token','')[:40])).fetchall()
    clock = now()
    board = {stage: [] for stage in STAGES}
    for order in orders:
        wait = max(0, int((clock - datetime.fromisoformat(order['created'])).total_seconds() // 60))
        overdue = clock > datetime.fromisoformat(order['slot']) and order['status'] not in ('Ready', 'Collected')
        board[order['status']].append((order, wait, overdue))
    return render_template('kitchen.html', board=board)


@admin.post('/admin/orders/<int:order_id>/status')
@authorized('admin', 'kitchen')
def change_status(order_id):
    target = request.form.get('status')
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        order = connection.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()
        if not order:
            abort(404)
        if target not in TRANSITIONS.get(order['status'], ()):
            abort(400, 'That transition is no longer available. Reload the kitchen board.')
        created = timestamp()
        if target in ('Cancelled', 'Rejected') and not order['demo']:
            items = connection.execute('SELECT item_id,quantity FROM order_items WHERE order_id=?', (order_id,))
            for item in items:
                connection.execute('UPDATE menu SET stock=stock+? WHERE id=?', (item['quantity'], item['item_id']))
                connection.execute("""
                    INSERT INTO inventory(item_id,order_id,delta,reason,created) VALUES(?,?,?,'Restored',?)
                """, (item['item_id'], order_id, item['quantity'], created))
        connection.execute('UPDATE orders SET status=? WHERE id=?', (target, order_id))
        connection.execute('INSERT INTO status_history(order_id,status,created) VALUES(?,?,?)',
                           (order_id, target, created))
    return redirect(url_for('admin.kitchen'), code=303)


@admin.get('/admin/menu')
@authorized('admin')
def menu_admin():
    items = db().execute("""
        SELECT m.*, c.name AS category FROM menu m JOIN categories c ON c.id=m.category_id
        ORDER BY m.archived,c.id,m.name
    """).fetchall()
    return render_template('manage.html', items=items)


def bounded_int(name, minimum, maximum):
    try:
        value = int(request.form.get(name, ''))
    except ValueError:
        abort(400, f'Enter a valid {name.replace("_", " ")}.')
    if not minimum <= value <= maximum:
        abort(400, f'{name.replace("_", " ").capitalize()} must be between {minimum} and {maximum}.')
    return value


def uploaded_image():
    upload = request.files.get('image')
    if not upload or not upload.filename:
        return None
    try:
        with warnings.catch_warnings(), Image.open(upload.stream) as image:
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            if image.format not in ('JPEG', 'PNG', 'WEBP') or image.width * image.height > 16_000_000:
                abort(400, 'Upload a JPEG, PNG or WebP image under 16 megapixels.')
            image = ImageOps.exif_transpose(image).convert('RGB')
            image.thumbnail((1000, 750))
            directory = Path(instance()) / 'uploads'
            directory.mkdir(exist_ok=True)
            filename = f'{secrets.token_hex(16)}.webp'
            image.save(directory / filename, 'WEBP', quality=84)
            return f'upload:{filename}'
    except (OSError, ValueError, Image.DecompressionBombWarning, Image.DecompressionBombError):
        abort(400, 'Upload a valid JPEG, PNG or WebP image.')


@admin.get('/food-image/<filename>')
def image_file(filename):
    if not re.fullmatch(r'[a-f0-9]{32}\.webp', filename):
        abort(404)
    return send_from_directory(Path(instance()) / 'uploads', filename, max_age=86400)


def item_image(filename):
    if filename.startswith('upload:'):
        return url_for('admin.image_file', filename=filename[7:])
    return url_for('static', filename='images/' + filename)


admin.add_app_template_global(item_image)


@admin.route('/admin/menu/new', defaults={'item_id': None}, methods=['GET', 'POST'])
@admin.route('/admin/menu/<int:item_id>', methods=['GET', 'POST'])
@authorized('admin')
def edit_menu(item_id):
    connection = db()
    categories = connection.execute('SELECT * FROM categories ORDER BY id').fetchall()
    item = connection.execute('SELECT * FROM menu WHERE id=?', (item_id,)).fetchone() if item_id else None
    if item_id and item is None:
        abort(404)
    if request.method == 'GET':
        return render_template('edit_menu.html', item=item, categories=categories)
    name = request.form.get('name', '').strip()
    description = request.form.get('description', '').strip()
    dietary = request.form.get('dietary')
    category = bounded_int('category', 1, 1000)
    rupees = request.form.get('price', '')
    if not (1 <= len(name) <= 80 and 1 <= len(description) <= 240 and dietary in ('Vegetarian','Vegan','Non-vegetarian')
            and category in {row['id'] for row in categories} and re.fullmatch(r'[0-9]{1,4}(\.[0-9]{1,2})?', rupees)):
        abort(400, 'Check the item name, description, category, dietary label and price.')
    whole, _, fraction = rupees.partition('.')
    price = int(whole) * 100 + int(fraction.ljust(2, '0'))
    if price < 1:
        abort(400, 'Price must be greater than zero.')
    low = bounded_int('low_stock', 0, 10000)
    prep = bounded_int('prep', 1, 120)
    delta = bounded_int('stock', -10000 if item else 0, 10000)
    image = uploaded_image()
    previous_image = None
    try:
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            current = connection.execute('SELECT * FROM menu WHERE id=?', (item_id,)).fetchone() if item else None
            stock = delta + (current['stock'] if current else 0)
            if not 0 <= stock <= 10000:
                abort(400, 'The stock adjustment would put available portions outside 0–10,000.')
            previous_image = current['image'] if current else None
            values = (category, name, description, price, stock, low, prep, dietary,
                      image or previous_image or 'fallback.svg', int('available' in request.form),
                      int('archived' in request.form), int('special' in request.form))
            if current:
                connection.execute("""
                    UPDATE menu SET category_id=?,name=?,description=?,price=?,stock=?,low_stock=?,prep=?,
                    dietary=?,image=?,available=?,archived=?,special=? WHERE id=?
                """, (*values, item_id))
            else:
                item_id = connection.execute("""
                    INSERT INTO menu(category_id,name,description,price,stock,low_stock,prep,dietary,image,available,archived,special)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """, values).lastrowid
            if delta:
                connection.execute("INSERT INTO inventory(item_id,delta,reason,created) VALUES(?,?,'Manual',?)",
                                   (item_id, delta, timestamp()))
    except Exception as error:
        if image:
            (Path(instance()) / 'uploads' / image[7:]).unlink(missing_ok=True)
        if isinstance(error, sqlite3.IntegrityError):
            abort(400, 'A menu item already uses that name.')
        raise
    if image and previous_image and previous_image.startswith('upload:'):
        (Path(instance()) / 'uploads' / previous_image[7:]).unlink(missing_ok=True)
    flash('Menu item saved.')
    return redirect(url_for('admin.menu_admin'), code=303)


@admin.route('/admin/settings', methods=['GET', 'POST'])
@authorized('admin')
def configure():
    config = settings()
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        opens, closes = (request.form.get(key, '') for key in ('opens', 'closes'))
        if not (1 <= len(name) <= 80 and all(re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', x)
                                            for x in (opens, closes)) and opens < closes):
            abort(400, 'Enter a canteen name and same-day opening and closing times.')
        values = (name, opens, closes, bounded_int('duration', 5, 120), bounded_int('capacity', 1, 100),
                  bounded_int('prep', 1, 120), int('paused' in request.form))
        with db():
            db().execute('UPDATE settings SET name=?,opens=?,closes=?,duration=?,capacity=?,prep=?,paused=? WHERE id=1',
                         values)
        flash('Canteen settings saved.')
        return redirect(url_for('admin.configure'), code=303)
    return render_template('settings.html', config=config, slots=schedule(), date=now().date())


@admin.post('/admin/slots')
@authorized('admin')
def close_slot():
    day = request.form.get('date', '')
    at = request.form.get('time', '')
    state = request.form.get('closed')
    if day != str(now().date()) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', at) or state not in ('0','1'):
        abort(400, 'Choose a slot on today’s schedule.')
    start = datetime.fromisoformat(f'{day}T{at}').replace(tzinfo=IST)
    with db():
        db().execute("""
            INSERT INTO pickup_slots VALUES(?,?) ON CONFLICT(starts) DO UPDATE SET closed=excluded.closed
        """, (start.isoformat(timespec='minutes'), int(state)))
    flash('Slot availability updated.')
    return redirect(url_for('admin.configure'), code=303)


@admin.post('/admin/password')
@authorized('admin')
def password_change():
    old, new = (request.form.get(key, '') for key in ('old', 'new'))
    if len(old) > 128 or not 12 <= len(new) <= 128 or not check_password_hash(g.admin['password'], old):
        abort(400, 'Enter the current password and a new password of 12–128 characters.')
    with db():
        result = db().execute('UPDATE admins SET password=?,version=version+1 WHERE id=? AND version=?',
                              (generate_password_hash(new), g.admin['id'], g.admin['version']))
        if not result.rowcount:
            abort(403)
    session.clear()
    flash('Password changed. Sign in again.')
    return redirect(url_for('admin.login'), code=303)


@admin.get('/admin/reports.csv')
@admin.get('/admin/reports')
@authorized('admin')
def reports():
    connection = db()
    daily = connection.execute("""
        SELECT substr(created,1,10) AS day,demo,COUNT(*) AS orders,
        SUM(CASE WHEN status='Collected' THEN total ELSE 0 END) AS value
        FROM orders GROUP BY day,demo ORDER BY day DESC LIMIT 60
    """).fetchall()
    if request.path.endswith('.csv'):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(('Day (IST)', 'Seeded demo', 'Orders', 'Collected value (INR)'))
        writer.writerows((row['day'], bool(row['demo']), row['orders'], f"{row['value'] // 100}.{row['value'] % 100:02d}")
                         for row in daily)
        return Response(output.getvalue(), mimetype='text/csv',
                        headers={'Content-Disposition': 'attachment; filename=mit-bite-daily.csv'})
    hours = connection.execute("""
        SELECT substr(created,12,2) AS hour,COUNT(*) AS count FROM orders GROUP BY hour ORDER BY count DESC,hour LIMIT 8
    """).fetchall()
    statuses = connection.execute('SELECT status,COUNT(*) AS count FROM orders GROUP BY status ORDER BY count DESC').fetchall()
    return render_template('reports.html', daily=daily, popular=popularity(), hours=hours, statuses=statuses,
                           slots=schedule(), config=settings())
