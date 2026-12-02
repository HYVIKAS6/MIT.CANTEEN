import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path

import click
from flask import Blueprint, abort, jsonify, render_template, request, session, url_for
from flask.cli import with_appcontext

from . import IST, STAGES, TERMINAL, db, now, settings
from .data import MENU
from .accounts import guest_key

student = Blueprint('student', __name__)


def menu_items():
    return db().execute("""
        SELECT m.*, c.name AS category, COALESCE(p.sold, 0) AS sold
        FROM menu m JOIN categories c ON c.id=m.category_id
        LEFT JOIN (
            SELECT i.item_id, SUM(i.quantity) AS sold
            FROM order_items i JOIN orders o ON o.id=i.order_id
            WHERE o.status='Collected' GROUP BY i.item_id
        ) p ON m.id=p.item_id
        WHERE m.archived=0 ORDER BY c.id,m.id
    """).fetchall()


def pickup_slots(config, prep, clock):
    if config['paused']:
        return []
    start = datetime.fromisoformat(f"{clock.date()}T{config['opens']}").replace(tzinfo=IST)
    close = datetime.fromisoformat(f"{clock.date()}T{config['closes']}").replace(tzinfo=IST)
    interval = timedelta(minutes=config['duration'])
    earliest = clock + timedelta(minutes=max(config['prep'], prep))
    booked = {
        row['starts']: row for row in db().execute("""
            SELECT p.starts,p.closed,COUNT(o.id) AS used FROM pickup_slots p
            LEFT JOIN orders o ON o.slot=p.starts AND o.status NOT IN ('Cancelled','Rejected')
            WHERE substr(p.starts,1,10) BETWEEN ? AND ? GROUP BY p.starts
        """, (str(clock.date()), str(clock.date()+timedelta(days=1))))
    }
    slots = []
    for day in range(2):
        cursor = start + timedelta(days=day)
        while cursor < close + timedelta(days=day):
            key = cursor.isoformat(timespec='minutes')
            record = booked.get(key)
            if cursor >= earliest and (not record or (not record['closed'] and record['used'] < config['capacity'])):
                slots.append({'value': key, 'label': cursor.strftime('%d %b · %I:%M %p').lstrip('0')})
            cursor += interval
    return slots


def order_details(reference):
    order = db().execute('SELECT * FROM orders WHERE reference=?', (reference,)).fetchone()
    if order is not None:
        owner = db().execute('SELECT * FROM order_owners WHERE order_id=?', (order['id'],)).fetchone()
        if owner:
            allowed = (owner['customer_id'] is not None and owner['customer_id'] == session.get('customer')
                       or owner['guest_key'] is not None and owner['guest_key'] == session.get('guest_key'))
        else:
            # Older tickets were issued as private bearer links, before accounts existed.
            # Seeded examples have no customer. Their references stay staff-side.
            allowed = not order['demo']
        if not allowed:
            abort(404)
    if order is None:
        abort(404)
    items = db().execute('SELECT * FROM order_items WHERE order_id=? ORDER BY item_id', (order['id'],)).fetchall()
    history = db().execute('SELECT * FROM status_history WHERE order_id=? ORDER BY id', (order['id'],)).fetchall()
    return order, items, history


@student.get('/')
def home():
    config = settings()
    clock = now()
    open_now = not config['paused'] and config['opens'] <= clock.strftime('%H:%M') < config['closes']
    return render_template('home.html', config=config, open_now=open_now, items=menu_items(),
                           categories=db().execute('SELECT * FROM categories ORDER BY id').fetchall())


@student.get('/menu')
def menu():
    return render_template('menu.html', items=menu_items(),
                           categories=db().execute('SELECT * FROM categories ORDER BY id').fetchall())


@student.get('/checkout')
def checkout():
    guest_key()
    key = session.get('checkout_key')
    if not key or db().execute('SELECT 1 FROM orders WHERE request_key=?', (key,)).fetchone():
        session['checkout_key'] = secrets.token_urlsafe(24)
    return render_template('checkout.html', items=menu_items(), config=settings(), date=now().date(),
                           checkout_key=session['checkout_key'])


@student.get('/api/slots')
def slots():
    try:
        prep = int(request.args.get('prep', 0))
        if not 0 <= prep <= 120:
            raise ValueError
    except ValueError:
        abort(400, 'Invalid preparation duration.')
    config = settings()
    return jsonify(slots=pickup_slots(config, prep, now()), prep=max(config['prep'], prep))


def save_order(connection, guest, usn, notes, slot, request_key, items, created, demo=0):
    total = sum(item['price'] * quantity for item, quantity in items)
    reference = secrets.token_urlsafe(32)
    connection.execute('INSERT OR IGNORE INTO pickup_slots(starts) VALUES(?)', (slot,))
    order_id = connection.execute("""
        INSERT INTO orders(reference,request_key,guest,usn,notes,slot,created,total,demo)
        VALUES(?,?,?,?,?,?,?,?,?)
    """, (reference, request_key, guest, usn, notes, slot, created, total, demo)).lastrowid
    connection.execute('UPDATE orders SET token=? WHERE id=?', (f'MIT-{order_id:04d}', order_id))
    connection.execute("INSERT INTO status_history(order_id,status,created) VALUES(?,'Placed',?)", (order_id, created))
    for item, quantity in items:
        connection.execute('INSERT INTO order_items VALUES(?,?,?,?,?)',
                           (order_id, item['id'], item['name'], item['price'], quantity))
        if not demo:
            connection.execute('UPDATE menu SET stock=stock-? WHERE id=?', (quantity, item['id']))
            connection.execute("""
                INSERT INTO inventory(item_id,order_id,delta,reason,created) VALUES(?,?,?,'Order',?)
            """, (item['id'], order_id, -quantity, created))
    return reference, order_id


@student.post('/api/orders')
def place_order():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        abort(400, 'Invalid order.')
    allowed = {'guest', 'usn', 'notes', 'slot', 'items', 'key'}
    if payload.keys() - allowed:
        abort(400, 'Unexpected order fields. Prices are calculated at the canteen.')
    fields = [payload.get(name, '') for name in ('guest', 'usn', 'notes', 'slot', 'key')]
    if any(not isinstance(value, str) for value in fields):
        abort(400, 'Enter valid checkout details.')
    guest, usn, notes, slot, key = (value.strip() for value in fields)
    if not (1 <= len(guest) <= 60 and re.fullmatch(r'[A-Za-z0-9]{4,20}', usn) and len(notes) <= 250):
        abort(400, 'Enter a demo name, an alphanumeric sample USN and up to 250 characters of instructions.')
    if not key or key != session.get('checkout_key'):
        abort(400, 'Reload checkout to start a new order.')
    quantities = payload.get('items')
    if not isinstance(quantities, dict) or not 1 <= len(quantities) <= 30:
        abort(400, 'Add between 1 and 30 different food items.')
    if any(not re.fullmatch(r'[1-9][0-9]{0,17}', item_id) or type(qty) is not int or not 1 <= qty <= 20
           for item_id, qty in quantities.items()):
        abort(400, 'Each quantity must be between 1 and 20.')
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        prior = connection.execute('SELECT reference FROM orders WHERE request_key=?', (key,)).fetchone()
        if prior:
            reference = prior['reference']
        else:
            items = []
            for item_id, quantity in quantities.items():
                item = connection.execute('SELECT * FROM menu WHERE id=?',
                                          (item_id,)).fetchone()
                if not item or item['archived'] or not item['available'] or item['stock'] < quantity:
                    abort(400, f"{item['name'] if item else 'An item'} has insufficient stock or is unavailable.")
                items.append((item, quantity))
            clock = now()
            if slot not in {entry['value'] for entry in pickup_slots(settings(), max(i['prep'] for i, _ in items), clock)}:
                abort(400, 'That pickup time is unavailable. Choose another slot.')
            reference, order_id = save_order(connection, guest, usn.upper(), notes, slot, key, items,
                                      clock.isoformat(timespec='seconds'))
            customer = session.get('customer')
            connection.execute('INSERT INTO order_owners VALUES(?,?,?)',
                               (order_id, customer, None if customer else guest_key()))
    return jsonify(url=url_for('student.receipt', reference=reference))


@student.get('/order/<reference>')
def receipt(reference):
    order, items, history = order_details(reference)
    return render_template('receipt.html', order=order, items=items, history=history)


@student.get('/order/<reference>/track')
def track(reference):
    order, _, history = order_details(reference)
    return render_template('track.html', order=order, history=history, stages=STAGES, terminal=TERMINAL)


@student.get('/api/order/<reference>')
def status(reference):
    order, _, history = order_details(reference)
    return jsonify(status=order['status'], history=[dict(row) for row in history])


@click.command('seed-demo')
@with_appcontext
def seed_demo():
    """Add fictional menu entries and labelled historical orders without resetting selected edits."""
    connection = db()
    assets = Path(__file__).resolve().parent.parent / 'static/images'
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        for category, entries in MENU.items():
            connection.execute('INSERT OR IGNORE INTO categories(name) VALUES(?)', (category,))
            category_id = connection.execute('SELECT id FROM categories WHERE name=?', (category,)).fetchone()[0]
            for name, description, price, image in entries:
                filename = f'{image}.webp'
                if not (assets / filename).exists():
                    filename = 'fallback.svg'
                connection.execute("""
                    INSERT OR IGNORE INTO menu(category_id,name,description,price,image,stock,special)
                    VALUES(?,?,?,?,?,?,?)
                """, (category_id, name, description, price * 100, filename,
                      0 if name == 'Badam Milk' else 40, int(name in ('Masala Dosa', 'Pav Bhaji Combo'))))
        sample_time = (now() - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        for number, name in enumerate(('Masala Dosa', 'Idli & Chutney', 'Punjabi Samosa', 'Filter Coffee')):
            key = f'seed-demo-{number}'
            if connection.execute('SELECT 1 FROM orders WHERE request_key=?', (key,)).fetchone():
                continue
            item = connection.execute('SELECT * FROM menu WHERE name=?', (name,)).fetchone()
            if item is None:
                continue
            _, order_id = save_order(connection, f'Demo Guest {number + 1}', f'DEMO000{number + 1}', '',
                                     sample_time.isoformat(timespec='minutes'), key, [(item, 5 - number)],
                                     (sample_time - timedelta(minutes=30)).isoformat(timespec='seconds'), demo=1)
            connection.execute("UPDATE orders SET status='Collected' WHERE id=?", (order_id,))
            connection.executemany('INSERT INTO status_history(order_id,status,created) VALUES(?,?,?)',
                                   [(order_id, status, sample_time.isoformat(timespec='seconds')) for status in STAGES[1:]])
    click.echo('Fictional menu and labelled demonstration orders are available.')
