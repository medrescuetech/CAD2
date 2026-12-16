"""Phusion Passenger WSGI entry point for shared cPanel hosting.

Configure in cPanel -> Software -> Setup Python App:
  - Application startup file: passenger_wsgi.py
  - Application Entry point:  application
"""
import os
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)
os.chdir(APP_DIR)

# Load optional .env file from the application root (chmod 600 .env).
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(APP_DIR, '.env'))
except ImportError:
    pass

# Shared cPanel Passenger does not run eventlet WebSockets reliably; CAD2
# consoles (Call Taker, Event CAD, CAD Main, CAD Reports) poll over HTTP.
os.environ.setdefault('FLASK_ENV', 'production')
os.environ.setdefault('SKIP_WEBSOCKET_INIT', '1')

# Default SQLite database to an absolute path inside instance/ so Passenger's
# working directory never causes read-only DB errors.
if not os.environ.get('DATABASE_URL'):
    instance_dir = os.path.join(APP_DIR, 'instance')
    os.makedirs(instance_dir, exist_ok=True)
    os.environ['DATABASE_URL'] = f"sqlite:///{os.path.join(instance_dir, 'app.db')}"

from app import create_app

application = create_app()
