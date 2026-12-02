import re
import secrets
import sqlite3
from flask import Blueprint, abort, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from . import db

accounts = Blueprint('accounts', __name__)


def guest_key():
    return session.setdefault('guest_key', secrets.token_urlsafe(32))


@accounts.route('/account/<action>', methods=['GET', 'POST'])
def account(action):
    if action not in ('register', 'login'):
        abort(404)
    error = None
    if request.method == 'POST':
        username = request.form.get('username', '').strip().lower()
        password = request.form.get('password', '')
        connection = db()
        if not re.fullmatch(r'[a-z0-9_]{3,32}', username) or not 12 <= len(password) <= 128:
            error = 'Use a 3–32 character username and a password of 12–128 characters.'
        elif action == 'register':
            try:
                with connection:
                    customer = connection.execute('INSERT INTO customers(username,password) VALUES(?,?)',
                                                  (username, generate_password_hash(password))).lastrowid
            except sqlite3.IntegrityError:
                error = 'That username is already registered.'
        else:
            row = connection.execute('SELECT * FROM customers WHERE username=?', (username,)).fetchone()
            if not row or not check_password_hash(row['password'], password):
                error = 'Invalid username or password.'
            else:
                customer = row['id']
        if not error:
            with connection:
                connection.execute('UPDATE order_owners SET customer_id=?,guest_key=NULL WHERE guest_key=?',
                                   (customer, guest_key()))
            session.clear()
            session.update(customer=customer, username=username)
            session.permanent = True
            return redirect('/checkout' if request.args.get('next') == 'checkout' else '/my-orders')
    return render_template('account.html', action=action, error=error), 400 if error else 200


@accounts.post('/customer/logout')
def logout():
    session.clear()
    return redirect('/')


@accounts.get('/my-orders')
def orders():
    rows = db().execute("""
        SELECT o.* FROM orders o JOIN order_owners a ON a.order_id=o.id
        WHERE a.customer_id=? OR a.guest_key=? ORDER BY o.id DESC
    """, (session.get('customer'), guest_key())).fetchall()
    return render_template('orders.html', orders=rows)
