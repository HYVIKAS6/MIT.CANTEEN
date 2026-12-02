import os
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import click
from flask import Flask, abort, g, jsonify, render_template, request, session
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parent.parent
IST = ZoneInfo('Asia/Kolkata')
STAGES = ('Placed', 'Accepted', 'Preparing', 'Ready', 'Collected')
TERMINAL = ('Cancelled', 'Rejected')
TRANSITIONS = {
    'Placed': ('Preparing', 'Accepted', 'Rejected', 'Cancelled'),
    'Accepted': ('Preparing', 'Cancelled'),
    'Preparing': ('Ready',),
    'Ready': ('Collected',),
}
LABELS = {'Placed': 'Order Placed', 'Ready': 'Ready for Pickup'}


def now():
    return datetime.now(IST)


def timestamp():
    return now().isoformat(timespec='seconds')


def db():
    if 'db' not in g:
        g.db = sqlite3.connect(Path(instance()) / 'canteen.sqlite3', timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys = ON')
        g.db.execute('PRAGMA busy_timeout = 10000')
    return g.db


def instance():
    from flask import current_app
    return current_app.instance_path


def settings():
    return db().execute('SELECT * FROM settings WHERE id=1').fetchone()


def csrf_token():
    if 'csrf' not in session:
        session['csrf'] = secrets.token_urlsafe(32)
    return session['csrf']


def create_app(config=None):
    app = Flask(__name__, root_path=str(ROOT),
                instance_path=str(Path(os.environ.get('MIT_BITE_INSTANCE', ROOT / 'instance')).resolve()))
    app.config.update(
        SECRET_KEY=os.environ.get('MIT_BITE_SECRET'),
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.environ.get('MIT_BITE_SECURE_COOKIE') == '1',
        PERMANENT_SESSION_LIFETIME=timedelta(hours=2), SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=5 * 1024 * 1024, MAX_FORM_MEMORY_SIZE=128 * 1024,
    )
    app.config.update(config or {})
    if len(app.config.get('SECRET_KEY') or '') < 32:
        raise RuntimeError('Set MIT_BITE_SECRET to a random value of at least 32 characters.')
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)

    @app.teardown_appcontext
    def close_db(error):
        connection = g.pop('db', None)
        if connection is not None:
            connection.close()

    @app.before_request
    def protect_post():
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            supplied = request.headers.get('X-CSRF-Token') or request.form.get('csrf', '')
            expected = session.get('csrf', '')
            if not expected or not secrets.compare_digest(supplied.encode(), expected.encode()):
                abort(400, 'Your session form expired. Reload the page and try again.')

    @app.after_request
    def security_headers(response):
        response.headers.update({
            'Content-Security-Policy': "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
            'X-Content-Type-Options': 'nosniff',
            'X-Frame-Options': 'DENY',
            'Referrer-Policy': 'no-referrer',
            'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
        })
        if request.path.startswith(('/admin', '/api/', '/order/', '/checkout', '/my-orders', '/account/')):
            response.headers['Cache-Control'] = 'no-store'
            response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        return response

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    @app.errorhandler(429)
    @app.errorhandler(500)
    def error_page(error):
        if request.path.startswith('/api/'):
            return jsonify(error=error.description), error.code
        return render_template('error.html', error=error), error.code

    app.jinja_env.globals.update(csrf_token=csrf_token, labels=LABELS, transitions=TRANSITIONS)
    app.jinja_env.filters['money'] = lambda value: f'₹{value // 100:,}' + (f'.{value % 100:02d}' if value % 100 else '')
    app.jinja_env.filters['pickup'] = lambda value: datetime.fromisoformat(value).strftime('%d %b · %I:%M %p')

    @app.cli.command('init-db')
    def init_db():
        connection = db()
        connection.execute('PRAGMA journal_mode=WAL')
        connection.executescript((ROOT / 'app/schema.sql').read_text())
        click.echo('Database initialized.')

    @app.cli.command('create-admin')
    @click.argument('username')
    @click.option('--role', type=click.Choice(['admin', 'kitchen']), default='admin')
    @click.password_option()
    def create_admin(username, role, password):
        username = username.strip().lower()
        if not username or len(username) > 64 or not 12 <= len(password) <= 128:
            raise click.ClickException('Use a username of 1–64 characters and password of 12–128 characters.')
        try:
            with db():
                db().execute('INSERT INTO admins(username,password,role) VALUES(?,?,?)',
                             (username, generate_password_hash(password), role))
        except sqlite3.IntegrityError as error:
            raise click.ClickException('That username already exists.') from error
        click.echo(f'Created {role} account {username}.')

    from .student import student, seed_demo
    from .admin import admin
    from .accounts import accounts
    app.register_blueprint(accounts)
    app.register_blueprint(student)
    app.register_blueprint(admin)
    app.cli.add_command(seed_demo)
    return app
