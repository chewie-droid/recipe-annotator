#!/usr/bin/env python3
"""Recipe Annotator - A local web app for importing, annotating, and sharing recipes."""

import os
import sys
import json
import sqlite3
import hashlib
import socket
import pickle
import threading
import time
import re
import urllib.parse
from datetime import datetime, timedelta
from contextlib import contextmanager

from flask import (
    Flask, render_template, request, jsonify, redirect, url_for,
    send_file, abort, g
)

# Optional PDF export
try:
    from weasyprint import HTML as WeasyHTML
    HAS_WEASYPRINT = True
except Exception:
    HAS_WEASYPRINT = False

try:
    from bs4 import BeautifulSoup
    import requests as http_requests
    HAS_SCRAPING = True
except ImportError:
    HAS_SCRAPING = False

# Optional browser-based login
try:
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service as ChromeService
    from selenium.webdriver.chrome.options import Options as ChromeOptions
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    try:
        from webdriver_manager.chrome import ChromeDriverManager
        HAS_WEBDRIVER_MANAGER = True
    except ImportError:
        HAS_WEBDRIVER_MANAGER = False
    HAS_SELENIUM = True
except ImportError:
    HAS_SELENIUM = False

app = Flask(__name__, static_folder='static', template_folder='templates')
app.config['SECRET_KEY'] = 'recipe-annotator-local-key'

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'recipes.db')

# In-memory store for active browser login sessions
_browser_login_sessions = {}


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            source_url TEXT,
            author TEXT,
            yield_amount TEXT,
            total_time TEXT,
            description TEXT,
            image_url TEXT,
            ingredients TEXT NOT NULL,  -- JSON array
            instructions TEXT NOT NULL, -- JSON array
            tags TEXT,                  -- JSON array
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS annotations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL,
            target_type TEXT NOT NULL,
            target_index INTEGER,
            annotation_type TEXT NOT NULL,
            content TEXT NOT NULL,
            original_text TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS shares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL,
            share_token TEXT UNIQUE NOT NULL,
            include_annotations INTEGER DEFAULT 1,
            note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS nyt_session (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            cookies BLOB,
            email TEXT,
            login_method TEXT,  -- 'password' or 'google'
            logged_in_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS recipe_edits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL,
            target_type TEXT NOT NULL,       -- 'ingredient' or 'instruction'
            action TEXT NOT NULL,            -- 'edit', 'add', 'remove'
            target_index INTEGER NOT NULL,
            old_value TEXT,
            new_value TEXT,
            is_undone INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS meal_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            week_start DATE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS meal_slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meal_plan_id INTEGER NOT NULL,
            day_of_week INTEGER NOT NULL,
            meal_type TEXT NOT NULL,
            recipe_id INTEGER,
            items TEXT,             -- JSON array for kid meals (snack_pack, packed_lunch)
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (meal_plan_id) REFERENCES meal_plans(id) ON DELETE CASCADE,
            FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS shopping_list_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meal_plan_id INTEGER NOT NULL,
            ingredient_text TEXT NOT NULL,
            item_name TEXT,
            quantity TEXT,
            is_checked INTEGER DEFAULT 0,
            is_custom INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (meal_plan_id) REFERENCES meal_plans(id) ON DELETE CASCADE
        );
    """)

    # Migration: add items column to meal_slots for kid meals
    try:
        db.execute("ALTER TABLE meal_slots ADD COLUMN items TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists

    # Migration: add original_ingredients/original_instructions columns
    try:
        db.execute("ALTER TABLE recipes ADD COLUMN original_ingredients TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        db.execute("ALTER TABLE recipes ADD COLUMN original_instructions TEXT")
    except sqlite3.OperationalError:
        pass

    # Backfill originals for any existing recipes that don't have them
    db.execute("""
        UPDATE recipes SET original_ingredients = ingredients
        WHERE original_ingredients IS NULL
    """)
    db.execute("""
        UPDATE recipes SET original_instructions = instructions
        WHERE original_instructions IS NULL
    """)
    db.commit()
    db.close()


# ---------------------------------------------------------------------------
# NYT Session / Cookie Management
# ---------------------------------------------------------------------------

def _get_nyt_session():
    """Build a requests.Session with stored NYT cookies if available."""
    session = http_requests.Session()
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/122.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
    })

    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    row = db.execute("SELECT cookies FROM nyt_session WHERE id = 1").fetchone()
    db.close()

    if row and row['cookies']:
        try:
            cookies = pickle.loads(row['cookies'])
            session.cookies = cookies
        except Exception:
            pass

    return session


def _save_nyt_cookies(cookies, email='', login_method='password'):
    """Persist NYT session cookies to the database."""
    db = sqlite3.connect(DB_PATH)
    db.execute(
        """INSERT OR REPLACE INTO nyt_session (id, cookies, email, login_method, logged_in_at)
           VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP)""",
        (pickle.dumps(cookies), email, login_method)
    )
    db.commit()
    db.close()


def _clear_nyt_session():
    """Remove stored NYT session."""
    db = sqlite3.connect(DB_PATH)
    db.execute("DELETE FROM nyt_session")
    db.commit()
    db.close()


def _get_nyt_login_status():
    """Check if we have a stored NYT session and return info."""
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    row = db.execute("SELECT email, login_method, logged_in_at FROM nyt_session WHERE id = 1").fetchone()
    db.close()

    if not row:
        return {'logged_in': False}

    return {
        'logged_in': True,
        'email': row['email'] or '',
        'login_method': row['login_method'] or '',
        'logged_in_at': row['logged_in_at'] or '',
    }


def _nyt_password_login(email, password):
    """
    Log in to NYT using email and password.
    NYT uses a multi-step auth flow:
      1. Check email at samizdat endpoint
      2. Submit credentials to get auth token
      3. Exchange for cookies
    """
    session = http_requests.Session()
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/122.0.0.0 Safari/537.36',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
    })

    # Step 1: Check the email with NYT's auth API
    try:
        # NYT uses this endpoint for email-based login
        login_url = 'https://myaccount.nytimes.com/svc/ios/v2/login'
        payload = {
            'login_email': email,
            'login_password': password,
        }
        resp = session.post(login_url, json=payload, timeout=15)

        if resp.status_code == 200:
            data = resp.json()
            if data.get('status') == 'OK' or data.get('success'):
                _save_nyt_cookies(session.cookies, email=email, login_method='password')
                return True, "Logged in successfully."
            else:
                error_msg = data.get('errors', [{}])
                if isinstance(error_msg, list) and error_msg:
                    error_msg = error_msg[0].get('message', 'Login failed.')
                else:
                    error_msg = 'Login failed. Check your credentials.'
                return False, error_msg

        # Try alternative auth endpoint
        alt_url = 'https://auth.nytimes.com/login'
        session2 = http_requests.Session()
        session2.headers.update(session.headers)

        # First, get the login page to obtain any CSRF tokens
        page_resp = session2.get('https://myaccount.nytimes.com/auth/login', timeout=15)

        # Now attempt the login
        login_payload = {
            'username': email,
            'password': password,
            'remember_me': True,
        }
        resp2 = session2.post(
            'https://myaccount.nytimes.com/svc/ios/v2/login',
            json=login_payload,
            timeout=15
        )

        if resp2.status_code == 200:
            _save_nyt_cookies(session2.cookies, email=email, login_method='password')
            return True, "Logged in successfully."

        return False, f"Login failed (status {resp.status_code}). Try using browser login instead."

    except Exception as e:
        return False, f"Login error: {str(e)}"


def _nyt_browser_login(method='google'):
    """
    Open a real browser for the user to complete login (supports Google OAuth).
    Returns a session_id to track the browser login progress.
    """
    if not HAS_SELENIUM:
        return None, "Selenium is not installed. Run: pip install selenium webdriver-manager"

    session_id = hashlib.sha256(f"browser-{time.time()}".encode()).hexdigest()[:10]
    _browser_login_sessions[session_id] = {
        'status': 'launching',
        'method': method,
        'error': None,
    }

    def _run_browser():
        driver = None
        try:
            _browser_login_sessions[session_id]['status'] = 'launching'

            options = ChromeOptions()
            # Don't use headless - user needs to interact
            options.add_argument('--no-sandbox')
            options.add_argument('--disable-dev-shm-usage')
            options.add_argument('--window-size=500,700')
            options.add_argument('--disable-blink-features=AutomationControlled')
            options.add_experimental_option('excludeSwitches', ['enable-automation'])

            if HAS_WEBDRIVER_MANAGER:
                service = ChromeService(ChromeDriverManager().install())
                driver = webdriver.Chrome(service=service, options=options)
            else:
                driver = webdriver.Chrome(options=options)

            _browser_login_sessions[session_id]['status'] = 'waiting_for_login'

            # Navigate to NYT login page
            if method == 'google':
                # Go to NYT login and look for Google button
                driver.get('https://myaccount.nytimes.com/auth/login')
                time.sleep(2)
            else:
                driver.get('https://myaccount.nytimes.com/auth/login')
                time.sleep(2)

            # Poll until we detect the user has logged in
            # (indicated by cookies like nyt-a, NYT-S, etc.)
            max_wait = 300  # 5 minutes
            start = time.time()
            while time.time() - start < max_wait:
                try:
                    cookies = driver.get_cookies()
                    cookie_names = {c['name'] for c in cookies}

                    # NYT sets these cookies when logged in
                    logged_in = (
                        'nyt-a' in cookie_names and
                        ('NYT-S' in cookie_names or 'nyt-auth-method' in cookie_names
                         or 'nyt-jkidd' in cookie_names)
                    )

                    # Also check if we've been redirected to a logged-in page
                    current_url = driver.current_url
                    if logged_in or 'myaccount.nytimes.com/seg' in current_url:
                        # Grab all cookies and save them
                        jar = http_requests.cookies.RequestsCookieJar()
                        for c in cookies:
                            jar.set(
                                c['name'], c['value'],
                                domain=c.get('domain', '.nytimes.com'),
                                path=c.get('path', '/'),
                            )

                        # Try to get email from page
                        email = ''
                        try:
                            email_el = driver.find_element(By.CSS_SELECTOR, '[data-testid="user-email"], .user-email, .email')
                            email = email_el.text
                        except Exception:
                            pass

                        _save_nyt_cookies(jar, email=email, login_method=method)
                        _browser_login_sessions[session_id]['status'] = 'success'
                        driver.quit()
                        return

                except Exception:
                    pass

                time.sleep(2)

            # Timeout
            _browser_login_sessions[session_id]['status'] = 'timeout'
            _browser_login_sessions[session_id]['error'] = 'Login timed out after 5 minutes.'

        except Exception as e:
            _browser_login_sessions[session_id]['status'] = 'error'
            _browser_login_sessions[session_id]['error'] = str(e)
        finally:
            if driver:
                try:
                    driver.quit()
                except Exception:
                    pass

    thread = threading.Thread(target=_run_browser, daemon=True)
    thread.start()
    return session_id, None


# ---------------------------------------------------------------------------
# Recipe scraping (now with authenticated session support)
# ---------------------------------------------------------------------------

def scrape_nyt_recipe(url):
    """Attempt to extract recipe data from a NYT Cooking URL using JSON-LD."""
    if not HAS_SCRAPING:
        return None, "beautifulsoup4 and requests are not installed."

    # Use authenticated session if available
    session = _get_nyt_session()

    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        return None, f"Failed to fetch URL: {e}"

    soup = BeautifulSoup(resp.text, 'html.parser')

    # Check if we hit a paywall / login page
    if _is_paywall_page(soup, resp.text):
        return None, (
            "This recipe is behind a paywall. "
            "Please log in to your NYT Cooking account first via Settings."
        )

    # Try JSON-LD first (most reliable)
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            data = json.loads(script.string)
            items = data if isinstance(data, list) else [data]
            for item in items:
                if item.get('@type') == 'Recipe' or (
                    isinstance(item.get('@type'), list) and 'Recipe' in item['@type']
                ):
                    return _parse_jsonld_recipe(item, url), None
                for node in item.get('@graph', []):
                    if node.get('@type') == 'Recipe' or (
                        isinstance(node.get('@type'), list) and 'Recipe' in node['@type']
                    ):
                        return _parse_jsonld_recipe(node, url), None
        except (json.JSONDecodeError, TypeError):
            continue

    return _scrape_fallback(soup, url)


def _is_paywall_page(soup, html_text):
    """Detect if the page is showing a paywall or login prompt."""
    paywall_signals = [
        'gateway-content',
        'subscriber-only',
        'You must be a subscriber',
        'Log in or create a free account',
        'Subscribe to continue',
    ]
    for signal in paywall_signals:
        if signal.lower() in html_text.lower():
            return True

    # Check for paywall overlay elements
    if soup.select('.gateway-content, .paywall, [data-testid="inline-message"]'):
        return True

    return False


def _parse_jsonld_recipe(data, url):
    """Parse a JSON-LD Recipe object."""
    ingredients = data.get('recipeIngredient', [])
    if not isinstance(ingredients, list):
        ingredients = [ingredients]

    instructions = []
    raw_instructions = data.get('recipeInstructions', [])
    if isinstance(raw_instructions, str):
        instructions = [raw_instructions]
    elif isinstance(raw_instructions, list):
        for item in raw_instructions:
            if isinstance(item, str):
                instructions.append(item)
            elif isinstance(item, dict):
                if item.get('@type') == 'HowToSection':
                    section_name = item.get('name', '')
                    for step in item.get('itemListElement', []):
                        text = step.get('text', '') if isinstance(step, dict) else str(step)
                        if section_name:
                            instructions.append(f"**{section_name}**: {text}")
                        else:
                            instructions.append(text)
                else:
                    instructions.append(item.get('text', str(item)))

    author = data.get('author', '')
    if isinstance(author, dict):
        author = author.get('name', '')
    elif isinstance(author, list):
        author = ', '.join(a.get('name', str(a)) if isinstance(a, dict) else str(a) for a in author)

    image = data.get('image', '')
    if isinstance(image, dict):
        image = image.get('url', '')
    elif isinstance(image, list):
        image = image[0] if image else ''
        if isinstance(image, dict):
            image = image.get('url', '')

    tags = data.get('keywords', [])
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(',') if t.strip()]

    return {
        'title': data.get('name', 'Untitled Recipe'),
        'source_url': url,
        'author': author,
        'yield_amount': data.get('recipeYield', ''),
        'total_time': data.get('totalTime', '').replace('PT', '').lower(),
        'description': data.get('description', ''),
        'image_url': image,
        'ingredients': ingredients,
        'instructions': instructions,
        'tags': tags,
    }


def _scrape_fallback(soup, url):
    """Fallback scraper using common HTML patterns."""
    title = ''
    title_el = soup.find('h1')
    if title_el:
        title = title_el.get_text(strip=True)

    ingredients = []
    for li in soup.select('[class*="ingredient"] li, .recipe-ingredients li, .ingredients li'):
        text = li.get_text(strip=True)
        if text:
            ingredients.append(text)

    instructions = []
    for li in soup.select('[class*="instruction"] li, [class*="direction"] li, [class*="step"] li, .recipe-steps li'):
        text = li.get_text(strip=True)
        if text:
            instructions.append(text)

    if not ingredients and not instructions:
        return None, "Could not extract recipe data from the page. Try manual entry instead."

    return {
        'title': title or 'Imported Recipe',
        'source_url': url,
        'author': '',
        'yield_amount': '',
        'total_time': '',
        'description': '',
        'image_url': '',
        'ingredients': ingredients,
        'instructions': instructions,
        'tags': [],
    }, None


# ---------------------------------------------------------------------------
# Routes - Pages
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/recipe/<int:recipe_id>')
def view_recipe(recipe_id):
    return render_template('recipe.html', recipe_id=recipe_id)


@app.route('/recipe/<int:recipe_id>/edit')
def edit_recipe(recipe_id):
    return render_template('recipe.html', recipe_id=recipe_id, edit_mode=True)


@app.route('/share/<token>')
def view_shared(token):
    return render_template('shared.html', token=token)


@app.route('/settings')
def settings_page():
    return render_template('settings.html')


# ---------------------------------------------------------------------------
# Routes - API: NYT Account
# ---------------------------------------------------------------------------

@app.route('/api/nyt/status', methods=['GET'])
def api_nyt_status():
    """Check current NYT login status."""
    status = _get_nyt_login_status()
    status['has_selenium'] = HAS_SELENIUM
    return jsonify(status)


@app.route('/api/nyt/login/password', methods=['POST'])
def api_nyt_login_password():
    """Log in to NYT with email and password."""
    data = request.json
    email = data.get('email', '').strip()
    password = data.get('password', '')

    if not email or not password:
        return jsonify({'success': False, 'error': 'Email and password are required.'}), 400

    success, message = _nyt_password_login(email, password)
    return jsonify({'success': success, 'message': message})


@app.route('/api/nyt/login/browser', methods=['POST'])
def api_nyt_login_browser():
    """Start a browser-based login session (for Google Sign-In or any method)."""
    data = request.json or {}
    method = data.get('method', 'google')

    session_id, error = _nyt_browser_login(method=method)
    if error:
        return jsonify({'success': False, 'error': error}), 400

    return jsonify({'success': True, 'session_id': session_id})


@app.route('/api/nyt/login/browser/<session_id>/status', methods=['GET'])
def api_nyt_browser_status(session_id):
    """Poll the status of a browser login session."""
    session_info = _browser_login_sessions.get(session_id)
    if not session_info:
        return jsonify({'status': 'not_found'}), 404

    result = {
        'status': session_info['status'],
        'error': session_info.get('error'),
    }

    # Clean up completed sessions
    if session_info['status'] in ('success', 'error', 'timeout'):
        _browser_login_sessions.pop(session_id, None)

    return jsonify(result)


@app.route('/api/nyt/logout', methods=['POST'])
def api_nyt_logout():
    """Clear stored NYT session."""
    _clear_nyt_session()
    return jsonify({'success': True})


@app.route('/api/nyt/test', methods=['GET'])
def api_nyt_test():
    """Test if the stored NYT session can access subscriber content."""
    session = _get_nyt_session()
    try:
        resp = session.get('https://cooking.nytimes.com/recipes/1-test', timeout=10)
        # Try accessing a known subscriber page
        resp2 = session.get('https://cooking.nytimes.com/', timeout=10)
        soup = BeautifulSoup(resp2.text, 'html.parser')

        # Check for logged-in indicators
        is_logged_in = not _is_paywall_page(soup, resp2.text)

        # Look for user-specific elements
        user_elements = soup.select('[data-testid="user-menu"], .user-icon, .logged-in')
        if user_elements:
            is_logged_in = True

        return jsonify({
            'working': is_logged_in,
            'message': 'Session is active and can access NYT Cooking.' if is_logged_in
                       else 'Session may have expired. Try logging in again.'
        })
    except Exception as e:
        return jsonify({'working': False, 'message': f'Connection error: {str(e)}'})


# ---------------------------------------------------------------------------
# Routes - API: Recipes
# ---------------------------------------------------------------------------

@app.route('/api/recipes', methods=['GET'])
def api_list_recipes():
    db = get_db()
    recipes = db.execute(
        "SELECT id, title, author, source_url, total_time, yield_amount, image_url, tags, created_at "
        "FROM recipes ORDER BY updated_at DESC"
    ).fetchall()
    result = []
    for r in recipes:
        result.append({
            'id': r['id'],
            'title': r['title'],
            'author': r['author'],
            'source_url': r['source_url'],
            'total_time': r['total_time'],
            'yield_amount': r['yield_amount'],
            'image_url': r['image_url'],
            'tags': json.loads(r['tags'] or '[]'),
            'created_at': r['created_at'],
        })
    return jsonify(result)


@app.route('/api/recipes', methods=['POST'])
def api_create_recipe():
    data = request.json
    if not data:
        return jsonify({'error': 'No data provided'}), 400

    ingredients_json = json.dumps(data.get('ingredients', []))
    instructions_json = json.dumps(data.get('instructions', []))

    db = get_db()
    cur = db.execute(
        """INSERT INTO recipes (title, source_url, author, yield_amount, total_time,
           description, image_url, ingredients, instructions, tags,
           original_ingredients, original_instructions)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            data.get('title', 'Untitled'),
            data.get('source_url', ''),
            data.get('author', ''),
            data.get('yield_amount', ''),
            data.get('total_time', ''),
            data.get('description', ''),
            data.get('image_url', ''),
            ingredients_json,
            instructions_json,
            json.dumps(data.get('tags', [])),
            ingredients_json,
            instructions_json,
        )
    )
    db.commit()
    return jsonify({'id': cur.lastrowid}), 201


@app.route('/api/recipes/<int:recipe_id>', methods=['GET'])
def api_get_recipe(recipe_id):
    db = get_db()
    r = db.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if not r:
        return jsonify({'error': 'Recipe not found'}), 404

    annotations = db.execute(
        "SELECT * FROM annotations WHERE recipe_id = ? ORDER BY target_type, target_index, created_at",
        (recipe_id,)
    ).fetchall()

    edits = db.execute(
        "SELECT * FROM recipe_edits WHERE recipe_id = ? AND is_undone = 0 ORDER BY created_at DESC",
        (recipe_id,)
    ).fetchall()

    return jsonify({
        'id': r['id'],
        'title': r['title'],
        'source_url': r['source_url'],
        'author': r['author'],
        'yield_amount': r['yield_amount'],
        'total_time': r['total_time'],
        'description': r['description'],
        'image_url': r['image_url'],
        'ingredients': json.loads(r['ingredients']),
        'instructions': json.loads(r['instructions']),
        'original_ingredients': json.loads(r['original_ingredients'] or r['ingredients']),
        'original_instructions': json.loads(r['original_instructions'] or r['instructions']),
        'tags': json.loads(r['tags'] or '[]'),
        'created_at': r['created_at'],
        'updated_at': r['updated_at'],
        'annotations': [{
            'id': a['id'],
            'target_type': a['target_type'],
            'target_index': a['target_index'],
            'annotation_type': a['annotation_type'],
            'content': a['content'],
            'original_text': a['original_text'],
            'created_at': a['created_at'],
        } for a in annotations],
        'edits': [{
            'id': e['id'],
            'target_type': e['target_type'],
            'action': e['action'],
            'target_index': e['target_index'],
            'old_value': e['old_value'],
            'new_value': e['new_value'],
            'created_at': e['created_at'],
        } for e in edits],
    })


@app.route('/api/recipes/<int:recipe_id>', methods=['PUT'])
def api_update_recipe(recipe_id):
    data = request.json
    db = get_db()
    r = db.execute("SELECT id FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if not r:
        return jsonify({'error': 'Recipe not found'}), 404

    db.execute(
        """UPDATE recipes SET title=?, source_url=?, author=?, yield_amount=?, total_time=?,
           description=?, image_url=?, ingredients=?, instructions=?, tags=?,
           updated_at=CURRENT_TIMESTAMP WHERE id=?""",
        (
            data.get('title', ''),
            data.get('source_url', ''),
            data.get('author', ''),
            data.get('yield_amount', ''),
            data.get('total_time', ''),
            data.get('description', ''),
            data.get('image_url', ''),
            json.dumps(data.get('ingredients', [])),
            json.dumps(data.get('instructions', [])),
            json.dumps(data.get('tags', [])),
            recipe_id,
        )
    )
    db.commit()
    return jsonify({'success': True})


@app.route('/api/recipes/<int:recipe_id>', methods=['DELETE'])
def api_delete_recipe(recipe_id):
    db = get_db()
    db.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
    db.commit()
    return jsonify({'success': True})


@app.route('/api/import', methods=['POST'])
def api_import_recipe():
    data = request.json
    url = data.get('url', '').strip()
    if not url:
        return jsonify({'error': 'No URL provided'}), 400

    recipe_data, error = scrape_nyt_recipe(url)
    if error:
        return jsonify({'error': error}), 400

    return jsonify(recipe_data)


# ---------------------------------------------------------------------------
# Routes - API: Recipe Edits (Version Control)
# ---------------------------------------------------------------------------

def _shift_annotation_indices(db, recipe_id, target_type, start_index, shift):
    """Shift annotation indices when items are added or removed."""
    if shift > 0:
        # Adding: shift indices >= start_index
        db.execute(
            """UPDATE annotations SET target_index = target_index + ?
               WHERE recipe_id = ? AND target_type = ? AND target_index >= ?""",
            (shift, recipe_id, target_type, start_index)
        )
    elif shift < 0:
        # Removing: delete annotations at the removed index, shift others down
        db.execute(
            """DELETE FROM annotations
               WHERE recipe_id = ? AND target_type = ? AND target_index = ?""",
            (recipe_id, target_type, start_index)
        )
        db.execute(
            """UPDATE annotations SET target_index = target_index + ?
               WHERE recipe_id = ? AND target_type = ? AND target_index > ?""",
            (shift, recipe_id, target_type, start_index)
        )


@app.route('/api/recipes/<int:recipe_id>/edits', methods=['GET'])
def api_list_edits(recipe_id):
    """List all active (non-undone) edits for a recipe."""
    db = get_db()
    edits = db.execute(
        "SELECT * FROM recipe_edits WHERE recipe_id = ? AND is_undone = 0 ORDER BY created_at DESC",
        (recipe_id,)
    ).fetchall()
    return jsonify({
        'edits': [{
            'id': e['id'],
            'target_type': e['target_type'],
            'action': e['action'],
            'target_index': e['target_index'],
            'old_value': e['old_value'],
            'new_value': e['new_value'],
            'created_at': e['created_at'],
        } for e in edits]
    })


@app.route('/api/recipes/<int:recipe_id>/edits', methods=['POST'])
def api_create_edit(recipe_id):
    """Record an edit and update the recipe's current arrays."""
    data = request.json
    db = get_db()

    r = db.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if not r:
        return jsonify({'error': 'Recipe not found'}), 404

    target_type = data.get('target_type')  # 'ingredient' or 'instruction'
    action = data.get('action')            # 'edit', 'add', 'remove'
    target_index = data.get('target_index')
    old_value = data.get('old_value')
    new_value = data.get('new_value')

    if target_type not in ('ingredient', 'instruction'):
        return jsonify({'error': 'Invalid target_type'}), 400
    if action not in ('edit', 'add', 'remove'):
        return jsonify({'error': 'Invalid action'}), 400

    # Get the correct field name (ingredients/instructions)
    field = target_type + 's'  # 'ingredients' or 'instructions'
    current = json.loads(r[field])

    # Apply the edit to the current array
    if action == 'edit':
        if target_index < 0 or target_index >= len(current):
            return jsonify({'error': 'Index out of range'}), 400
        old_value = current[target_index]
        current[target_index] = new_value
    elif action == 'add':
        if target_index < 0 or target_index > len(current):
            return jsonify({'error': 'Index out of range'}), 400
        current.insert(target_index, new_value)
        _shift_annotation_indices(db, recipe_id, target_type, target_index, 1)
    elif action == 'remove':
        if target_index < 0 or target_index >= len(current):
            return jsonify({'error': 'Index out of range'}), 400
        old_value = current[target_index]
        del current[target_index]
        _shift_annotation_indices(db, recipe_id, target_type, target_index, -1)

    # Record the edit
    cur = db.execute(
        """INSERT INTO recipe_edits (recipe_id, target_type, action, target_index,
           old_value, new_value)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (recipe_id, target_type, action, target_index, old_value, new_value)
    )

    # Update the recipe
    db.execute(
        f"UPDATE recipes SET {field} = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (json.dumps(current), recipe_id)
    )
    db.commit()

    return jsonify({'id': cur.lastrowid, 'success': True}), 201


@app.route('/api/recipes/<int:recipe_id>/edits/<int:edit_id>/undo', methods=['POST'])
def api_undo_edit(recipe_id, edit_id):
    """Revert a specific edit."""
    db = get_db()

    edit = db.execute(
        "SELECT * FROM recipe_edits WHERE id = ? AND recipe_id = ? AND is_undone = 0",
        (edit_id, recipe_id)
    ).fetchone()
    if not edit:
        return jsonify({'error': 'Edit not found or already undone'}), 404

    r = db.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if not r:
        return jsonify({'error': 'Recipe not found'}), 404

    field = edit['target_type'] + 's'
    current = json.loads(r[field])
    action = edit['action']
    idx = edit['target_index']

    # Reverse the operation
    if action == 'edit':
        if idx < len(current):
            current[idx] = edit['old_value']
    elif action == 'add':
        # Reverse of add is remove
        if idx < len(current):
            del current[idx]
            _shift_annotation_indices(db, recipe_id, edit['target_type'], idx, -1)
    elif action == 'remove':
        # Reverse of remove is add
        current.insert(idx, edit['old_value'])
        _shift_annotation_indices(db, recipe_id, edit['target_type'], idx, 1)

    # Mark as undone
    db.execute("UPDATE recipe_edits SET is_undone = 1 WHERE id = ?", (edit_id,))
    db.execute(
        f"UPDATE recipes SET {field} = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (json.dumps(current), recipe_id)
    )
    db.commit()

    return jsonify({'success': True})


@app.route('/api/recipes/<int:recipe_id>/diff', methods=['GET'])
def api_get_diff(recipe_id):
    """Compute a diff between original and current recipe."""
    db = get_db()
    r = db.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if not r:
        return jsonify({'error': 'Recipe not found'}), 404

    result = {}
    for target_type in ('ingredient', 'instruction'):
        field = target_type + 's'
        original = json.loads(r['original_' + field] or r[field])
        current = json.loads(r[field])

        # Get active edits for this target type
        edits = db.execute(
            """SELECT * FROM recipe_edits WHERE recipe_id = ? AND target_type = ?
               AND is_undone = 0 ORDER BY created_at""",
            (recipe_id, target_type)
        ).fetchall()

        # Build a simple diff using longest common subsequence approach
        segments = _compute_diff_segments(original, current, edits)
        result[target_type + 's'] = {
            'original': original,
            'current': current,
            'segments': segments,
            'has_changes': original != current,
        }

    return jsonify(result)


def _compute_diff_segments(original, current, edits):
    """Compute diff segments between original and current lists."""
    # Build edit lookup: map from (action, value) to edit metadata
    edit_info = {}
    for e in edits:
        key = (e['action'], e['new_value'] or '', e['old_value'] or '')
        edit_info[key] = {
            'id': e['id'],
            'created_at': e['created_at'],
        }

    segments = []

    # Use a simple LCS-based diff
    m, n = len(original), len(current)
    # Build LCS table
    dp = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(1, m + 1):
        for j in range(1, n + 1):
            if original[i-1] == current[j-1]:
                dp[i][j] = dp[i-1][j-1] + 1
            else:
                dp[i][j] = max(dp[i-1][j], dp[i][j-1])

    # Trace back to build diff
    i, j = m, n
    diff = []
    while i > 0 or j > 0:
        if i > 0 and j > 0 and original[i-1] == current[j-1]:
            diff.append(('unchanged', original[i-1], i-1, j-1))
            i -= 1
            j -= 1
        elif j > 0 and (i == 0 or dp[i][j-1] >= dp[i-1][j]):
            diff.append(('added', current[j-1], None, j-1))
            j -= 1
        else:
            diff.append(('removed', original[i-1], i-1, None))
            i -= 1

    diff.reverse()

    # Now check for modifications (removed + added pairs at same conceptual position)
    # and attach edit metadata
    result = []
    skip_next = set()
    for idx, (dtype, text, orig_idx, curr_idx) in enumerate(diff):
        if idx in skip_next:
            continue

        if dtype == 'removed' and idx + 1 < len(diff) and diff[idx+1][0] == 'added':
            # This is a modification
            next_d = diff[idx + 1]
            skip_next.add(idx + 1)
            meta = _find_edit_meta(edit_info, 'edit', next_d[1], text)
            result.append({
                'type': 'modified',
                'original_text': text,
                'current_text': next_d[1],
                'original_index': orig_idx,
                'current_index': next_d[3],
                'edit_id': meta.get('id') if meta else None,
                'created_at': meta.get('created_at') if meta else None,
            })
        elif dtype == 'unchanged':
            result.append({
                'type': 'unchanged',
                'text': text,
                'original_index': orig_idx,
                'current_index': curr_idx,
            })
        elif dtype == 'added':
            meta = _find_edit_meta(edit_info, 'add', text, '')
            result.append({
                'type': 'added',
                'text': text,
                'current_index': curr_idx,
                'edit_id': meta.get('id') if meta else None,
                'created_at': meta.get('created_at') if meta else None,
            })
        elif dtype == 'removed':
            meta = _find_edit_meta(edit_info, 'remove', '', text)
            result.append({
                'type': 'removed',
                'text': text,
                'original_index': orig_idx,
                'edit_id': meta.get('id') if meta else None,
                'created_at': meta.get('created_at') if meta else None,
            })

    return result


def _find_edit_meta(edit_info, action, new_val, old_val):
    """Find matching edit metadata."""
    key = (action, new_val, old_val)
    if key in edit_info:
        return edit_info[key]
    # Try partial matches
    for (a, nv, ov), meta in edit_info.items():
        if a == action and (nv == new_val or ov == old_val):
            return meta
    return None


@app.route('/api/recipes/<int:recipe_id>/annotations', methods=['POST'])
def api_add_annotation(recipe_id):
    data = request.json
    db = get_db()
    cur = db.execute(
        """INSERT INTO annotations (recipe_id, target_type, target_index,
           annotation_type, content, original_text)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            recipe_id,
            data.get('target_type', 'general'),
            data.get('target_index'),
            data.get('annotation_type', 'tip'),
            data.get('content', ''),
            data.get('original_text', ''),
        )
    )
    db.execute("UPDATE recipes SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (recipe_id,))
    db.commit()
    return jsonify({'id': cur.lastrowid}), 201


@app.route('/api/annotations/<int:ann_id>', methods=['PUT'])
def api_update_annotation(ann_id):
    data = request.json
    db = get_db()
    db.execute(
        "UPDATE annotations SET content=?, annotation_type=? WHERE id=?",
        (data.get('content', ''), data.get('annotation_type', 'tip'), ann_id)
    )
    db.commit()
    return jsonify({'success': True})


@app.route('/api/annotations/<int:ann_id>', methods=['DELETE'])
def api_delete_annotation(ann_id):
    db = get_db()
    db.execute("DELETE FROM annotations WHERE id = ?", (ann_id,))
    db.commit()
    return jsonify({'success': True})


@app.route('/api/recipes/<int:recipe_id>/share', methods=['POST'])
def api_create_share(recipe_id):
    data = request.json or {}
    db = get_db()
    token = hashlib.sha256(
        f"{recipe_id}-{datetime.now().isoformat()}".encode()
    ).hexdigest()[:12]

    db.execute(
        "INSERT INTO shares (recipe_id, share_token, include_annotations, note) VALUES (?, ?, ?, ?)",
        (recipe_id, token, int(data.get('include_annotations', True)), data.get('note', ''))
    )
    db.commit()

    host = request.host
    share_url = f"http://{host}/share/{token}"
    return jsonify({'token': token, 'url': share_url})


@app.route('/api/share/<token>', methods=['GET'])
def api_get_shared(token):
    db = get_db()
    share = db.execute("SELECT * FROM shares WHERE share_token = ?", (token,)).fetchone()
    if not share:
        return jsonify({'error': 'Share not found'}), 404

    r = db.execute("SELECT * FROM recipes WHERE id = ?", (share['recipe_id'],)).fetchone()
    if not r:
        return jsonify({'error': 'Recipe not found'}), 404

    result = {
        'id': r['id'],
        'title': r['title'],
        'source_url': r['source_url'],
        'author': r['author'],
        'yield_amount': r['yield_amount'],
        'total_time': r['total_time'],
        'description': r['description'],
        'image_url': r['image_url'],
        'ingredients': json.loads(r['ingredients']),
        'instructions': json.loads(r['instructions']),
        'tags': json.loads(r['tags'] or '[]'),
        'note': share['note'],
        'annotations': [],
    }

    if share['include_annotations']:
        annotations = db.execute(
            "SELECT * FROM annotations WHERE recipe_id = ? ORDER BY target_type, target_index",
            (share['recipe_id'],)
        ).fetchall()
        result['annotations'] = [{
            'target_type': a['target_type'],
            'target_index': a['target_index'],
            'annotation_type': a['annotation_type'],
            'content': a['content'],
            'original_text': a['original_text'],
        } for a in annotations]

    return jsonify(result)


@app.route('/api/recipes/<int:recipe_id>/export/html', methods=['GET'])
def api_export_html(recipe_id):
    db = get_db()
    r = db.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if not r:
        return jsonify({'error': 'Recipe not found'}), 404

    annotations = db.execute(
        "SELECT * FROM annotations WHERE recipe_id = ? ORDER BY target_type, target_index",
        (recipe_id,)
    ).fetchall()

    edits = db.execute(
        "SELECT * FROM recipe_edits WHERE recipe_id = ? AND is_undone = 0 ORDER BY created_at DESC",
        (recipe_id,)
    ).fetchall()

    html = render_template('export.html', recipe=dict(r), annotations=[dict(a) for a in annotations],
                           edits=[dict(e) for e in edits],
                           ingredients=json.loads(r['ingredients']),
                           instructions=json.loads(r['instructions']),
                           tags=json.loads(r['tags'] or '[]'))

    filename = f"{r['title'].replace(' ', '_')[:40]}.html"
    filepath = os.path.join('/tmp', filename)
    with open(filepath, 'w') as f:
        f.write(html)
    return send_file(filepath, as_attachment=True, download_name=filename, mimetype='text/html')


@app.route('/api/recipes/<int:recipe_id>/export/pdf', methods=['GET'])
def api_export_pdf(recipe_id):
    if not HAS_WEASYPRINT:
        return jsonify({'error': 'PDF export requires weasyprint. Install it with: pip install weasyprint'}), 500

    db = get_db()
    r = db.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if not r:
        return jsonify({'error': 'Recipe not found'}), 404

    annotations = db.execute(
        "SELECT * FROM annotations WHERE recipe_id = ? ORDER BY target_type, target_index",
        (recipe_id,)
    ).fetchall()

    edits = db.execute(
        "SELECT * FROM recipe_edits WHERE recipe_id = ? AND is_undone = 0 ORDER BY created_at DESC",
        (recipe_id,)
    ).fetchall()

    html = render_template('export.html', recipe=dict(r), annotations=[dict(a) for a in annotations],
                           edits=[dict(e) for e in edits],
                           ingredients=json.loads(r['ingredients']),
                           instructions=json.loads(r['instructions']),
                           tags=json.loads(r['tags'] or '[]'))

    filename = f"{r['title'].replace(' ', '_')[:40]}.pdf"
    filepath = os.path.join('/tmp', filename)
    WeasyHTML(string=html).write_pdf(filepath)
    return send_file(filepath, as_attachment=True, download_name=filename, mimetype='application/pdf')


# ---------------------------------------------------------------------------
# Meal Planner
# ---------------------------------------------------------------------------

MEAL_TYPES = ['breakfast', 'lunch', 'dinner', 'snack_pack', 'packed_lunch']
MEAL_TYPE_LABELS = {
    'breakfast': 'Breakfast',
    'lunch': 'Lunch',
    'dinner': 'Dinner',
    'snack_pack': 'Snack Pack',
    'packed_lunch': 'Packed Lunch',
}
DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


def _monday_of_week(date_str=None):
    """Return the Monday of the week for the given date string (YYYY-MM-DD) or today."""
    if date_str:
        d = datetime.strptime(date_str, '%Y-%m-%d').date()
    else:
        d = datetime.now().date()
    monday = d - timedelta(days=d.weekday())
    return monday.isoformat()


def _parse_ingredient(text):
    """Parse an ingredient string into quantity, unit, and item name."""
    text = text.strip()
    # Match patterns like "2 cups flour", "1/2 tsp salt", "1 1/2 cups sugar", "3 large eggs"
    pattern = r'^([\d]+(?:\s*/\s*[\d]+)?(?:\s+[\d]+(?:\s*/\s*[\d]+)?)?)\s*(cups?|tbsps?|tablespoons?|tsps?|teaspoons?|oz|ounces?|lbs?|pounds?|g|grams?|kg|ml|liters?|cloves?|cans?|packages?|bunch(?:es)?|pieces?|slices?|stalks?|heads?|pinch(?:es)?|dash(?:es)?|sticks?)?\s+(.+)'
    match = re.match(pattern, text, re.IGNORECASE)
    if match:
        qty_str, unit, item = match.groups()
        return {
            'quantity': qty_str.strip() if qty_str else '',
            'unit': (unit or '').strip().lower(),
            'item_name': item.strip().lower(),
            'original': text,
        }
    # Fallback: no parseable quantity
    return {
        'quantity': '',
        'unit': '',
        'item_name': text.lower().strip(),
        'original': text,
    }


def _aggregate_shopping_list(db, meal_plan_id):
    """Build aggregated shopping list from all recipes and kid meal items in a meal plan."""
    # Get all slots (both recipe-based and item-based)
    all_slots = db.execute(
        "SELECT * FROM meal_slots WHERE meal_plan_id = ?",
        (meal_plan_id,)
    ).fetchall()

    # Collect all ingredients from recipes
    parsed_items = []
    seen_recipe_ids = set()
    for slot in all_slots:
        if slot['recipe_id'] and slot['recipe_id'] not in seen_recipe_ids:
            seen_recipe_ids.add(slot['recipe_id'])
            recipe = db.execute("SELECT ingredients, title FROM recipes WHERE id = ?",
                                (slot['recipe_id'],)).fetchone()
            if recipe:
                ingredients = json.loads(recipe['ingredients'])
                for ing in ingredients:
                    parsed = _parse_ingredient(ing)
                    parsed['source_recipe_id'] = slot['recipe_id']
                    parsed['source_recipe_title'] = recipe['title']
                    parsed_items.append(parsed)

        # Kid meal items (snack_pack, packed_lunch)
        if slot['items']:
            items_list = json.loads(slot['items'])
            day_label = DAY_NAMES[slot['day_of_week']] if 0 <= slot['day_of_week'] <= 6 else '?'
            source_label = f"{MEAL_TYPE_LABELS.get(slot['meal_type'], slot['meal_type'])} ({day_label})"
            for item_text in items_list:
                parsed = _parse_ingredient(item_text)
                parsed['source_recipe_id'] = None
                parsed['source_recipe_title'] = source_label
                parsed_items.append(parsed)

    # Group by normalized item name
    groups = {}
    for item in parsed_items:
        key = item['item_name']
        if key not in groups:
            groups[key] = []
        groups[key].append(item)

    # Build result list
    result = []
    for item_name, entries in sorted(groups.items()):
        # Combine quantities if they have the same unit
        by_unit = {}
        for entry in entries:
            unit = entry['unit'] or ''
            if unit not in by_unit:
                by_unit[unit] = {'texts': [], 'sources': []}
            by_unit[unit]['texts'].append(entry['original'])
            by_unit[unit]['sources'].append(entry['source_recipe_title'])

        for unit, data in by_unit.items():
            display = data['texts'][0] if len(data['texts']) == 1 else f"{item_name} ({len(data['texts'])}x)"
            result.append({
                'item_name': item_name,
                'ingredient_text': display,
                'unit': unit,
                'count': len(data['texts']),
                'sources': list(set(data['sources'])),
                'is_custom': False,
                'is_checked': False,
                'id': None,  # auto-generated items have no DB id
            })

    # Add custom items from DB
    custom = db.execute(
        "SELECT * FROM shopping_list_items WHERE meal_plan_id = ? AND is_custom = 1",
        (meal_plan_id,)
    ).fetchall()
    for c in custom:
        result.append({
            'id': c['id'],
            'item_name': c['item_name'] or c['ingredient_text'],
            'ingredient_text': c['ingredient_text'],
            'unit': '',
            'count': 1,
            'sources': ['Custom'],
            'is_custom': True,
            'is_checked': bool(c['is_checked']),
        })

    return result


@app.route('/meal-planner')
def meal_planner_page():
    return render_template('meal_planner.html')


@app.route('/api/meal-plans', methods=['GET'])
def api_list_meal_plans():
    db = get_db()
    plans = db.execute("SELECT * FROM meal_plans ORDER BY week_start DESC").fetchall()
    return jsonify([{
        'id': p['id'],
        'name': p['name'],
        'week_start': p['week_start'],
        'created_at': p['created_at'],
    } for p in plans])


@app.route('/api/meal-plans', methods=['POST'])
def api_create_meal_plan():
    data = request.json or {}
    db = get_db()
    week_start = _monday_of_week(data.get('week_start'))
    name = data.get('name', f"Week of {week_start}")

    # Check if plan already exists for this week
    existing = db.execute("SELECT id FROM meal_plans WHERE week_start = ?",
                          (week_start,)).fetchone()
    if existing:
        return jsonify({'id': existing['id'], 'existing': True})

    cur = db.execute(
        "INSERT INTO meal_plans (name, week_start) VALUES (?, ?)",
        (name, week_start)
    )
    db.commit()
    return jsonify({'id': cur.lastrowid, 'name': name, 'week_start': week_start}), 201


@app.route('/api/meal-plans/<int:plan_id>', methods=['GET'])
def api_get_meal_plan(plan_id):
    db = get_db()
    plan = db.execute("SELECT * FROM meal_plans WHERE id = ?", (plan_id,)).fetchone()
    if not plan:
        return jsonify({'error': 'Meal plan not found'}), 404

    slots = db.execute("""
        SELECT ms.*, r.title as recipe_title, r.image_url as recipe_image,
               r.total_time as recipe_time, r.yield_amount as recipe_yield
        FROM meal_slots ms
        LEFT JOIN recipes r ON ms.recipe_id = r.id
        WHERE ms.meal_plan_id = ?
        ORDER BY ms.day_of_week, ms.meal_type
    """, (plan_id,)).fetchall()

    return jsonify({
        'id': plan['id'],
        'name': plan['name'],
        'week_start': plan['week_start'],
        'slots': [{
            'id': s['id'],
            'day_of_week': s['day_of_week'],
            'meal_type': s['meal_type'],
            'recipe_id': s['recipe_id'],
            'recipe_title': s['recipe_title'],
            'recipe_image': s['recipe_image'],
            'recipe_time': s['recipe_time'],
            'recipe_yield': s['recipe_yield'],
            'items': json.loads(s['items']) if s['items'] else [],
            'notes': s['notes'],
        } for s in slots],
    })


@app.route('/api/meal-plans/<int:plan_id>', methods=['DELETE'])
def api_delete_meal_plan(plan_id):
    db = get_db()
    db.execute("DELETE FROM meal_plans WHERE id = ?", (plan_id,))
    db.commit()
    return jsonify({'success': True})


KID_MEAL_TYPES = ('snack_pack', 'packed_lunch')


@app.route('/api/meal-plans/<int:plan_id>/slots', methods=['POST'])
def api_add_slot(plan_id):
    data = request.json
    db = get_db()

    day = data.get('day_of_week')
    meal_type = data.get('meal_type')
    recipe_id = data.get('recipe_id')
    items = data.get('items')  # JSON array of strings for kid meals

    if meal_type not in MEAL_TYPES:
        return jsonify({'error': 'Invalid meal_type'}), 400
    if day is None or day < 0 or day > 6:
        return jsonify({'error': 'Invalid day_of_week'}), 400

    # Remove existing entry in this slot (replace)
    db.execute(
        "DELETE FROM meal_slots WHERE meal_plan_id = ? AND day_of_week = ? AND meal_type = ?",
        (plan_id, day, meal_type)
    )

    items_json = json.dumps(items) if items else None

    cur = db.execute(
        "INSERT INTO meal_slots (meal_plan_id, day_of_week, meal_type, recipe_id, items, notes) VALUES (?, ?, ?, ?, ?, ?)",
        (plan_id, day, meal_type, recipe_id if meal_type not in KID_MEAL_TYPES else None,
         items_json, data.get('notes', ''))
    )
    db.execute("UPDATE meal_plans SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (plan_id,))
    db.commit()

    result = {
        'id': cur.lastrowid,
        'day_of_week': day,
        'meal_type': meal_type,
        'items': items or [],
    }

    if recipe_id and meal_type not in KID_MEAL_TYPES:
        recipe = db.execute("SELECT title, image_url, total_time FROM recipes WHERE id = ?",
                            (recipe_id,)).fetchone()
        result['recipe_id'] = recipe_id
        result['recipe_title'] = recipe['title'] if recipe else None
        result['recipe_image'] = recipe['image_url'] if recipe else None

    return jsonify(result), 201


@app.route('/api/meal-plans/<int:plan_id>/slots/<int:slot_id>', methods=['PUT'])
def api_update_slot(plan_id, slot_id):
    data = request.json
    db = get_db()
    updates = []
    params = []
    if 'day_of_week' in data:
        updates.append('day_of_week = ?')
        params.append(data['day_of_week'])
    if 'meal_type' in data:
        updates.append('meal_type = ?')
        params.append(data['meal_type'])
    if 'recipe_id' in data:
        updates.append('recipe_id = ?')
        params.append(data['recipe_id'])
    if 'items' in data:
        updates.append('items = ?')
        params.append(json.dumps(data['items']) if data['items'] else None)
    if 'notes' in data:
        updates.append('notes = ?')
        params.append(data['notes'])
    if updates:
        params.extend([slot_id, plan_id])
        db.execute(
            f"UPDATE meal_slots SET {', '.join(updates)} WHERE id = ? AND meal_plan_id = ?",
            params
        )
        db.execute("UPDATE meal_plans SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (plan_id,))
        db.commit()
    return jsonify({'success': True})


@app.route('/api/meal-plans/<int:plan_id>/slots/<int:slot_id>', methods=['DELETE'])
def api_delete_slot(plan_id, slot_id):
    db = get_db()
    db.execute("DELETE FROM meal_slots WHERE id = ? AND meal_plan_id = ?", (slot_id, plan_id))
    db.execute("UPDATE meal_plans SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (plan_id,))
    db.commit()
    return jsonify({'success': True})


@app.route('/api/meal-plans/<int:plan_id>/shopping-list', methods=['GET'])
def api_get_shopping_list(plan_id):
    db = get_db()
    items = _aggregate_shopping_list(db, plan_id)
    return jsonify({'items': items})


@app.route('/api/meal-plans/<int:plan_id>/shopping-list/items', methods=['POST'])
def api_add_shopping_item(plan_id):
    data = request.json
    db = get_db()
    text = data.get('ingredient_text', '').strip()
    if not text:
        return jsonify({'error': 'ingredient_text required'}), 400

    cur = db.execute(
        "INSERT INTO shopping_list_items (meal_plan_id, ingredient_text, item_name, is_custom) VALUES (?, ?, ?, 1)",
        (plan_id, text, text.lower())
    )
    db.commit()
    return jsonify({'id': cur.lastrowid, 'success': True}), 201


@app.route('/api/meal-plans/<int:plan_id>/shopping-list/items/<int:item_id>', methods=['PUT'])
def api_update_shopping_item(plan_id, item_id):
    data = request.json
    db = get_db()
    if 'is_checked' in data:
        db.execute(
            "UPDATE shopping_list_items SET is_checked = ? WHERE id = ? AND meal_plan_id = ?",
            (int(data['is_checked']), item_id, plan_id)
        )
        db.commit()
    return jsonify({'success': True})


@app.route('/api/meal-plans/<int:plan_id>/shopping-list/items/<int:item_id>', methods=['DELETE'])
def api_delete_shopping_item(plan_id, item_id):
    db = get_db()
    db.execute("DELETE FROM shopping_list_items WHERE id = ? AND meal_plan_id = ? AND is_custom = 1",
               (item_id, plan_id))
    db.commit()
    return jsonify({'success': True})


@app.route('/api/meal-plans/<int:plan_id>/shopping-list/instacart', methods=['GET'])
def api_instacart_url(plan_id):
    db = get_db()
    items = _aggregate_shopping_list(db, plan_id)
    # Filter out checked items
    unchecked = [i for i in items if not i['is_checked']]
    if not unchecked:
        return jsonify({'error': 'No items to add to cart'}), 400

    # Build Instacart URL with ingredient names
    ingredient_names = [i['item_name'] for i in unchecked]
    instacart_url = "https://www.instacart.com/store/partner_recipe?" + urllib.parse.urlencode({
        'ingredients': ','.join(ingredient_names),
        'title': 'Weekly Meal Plan',
    })
    return jsonify({'url': instacart_url})


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == '__main__':
    init_db()
    port = int(os.environ.get('PORT', 5000))

    # Support running behind a reverse proxy under a sub-path.
    # Set SCRIPT_NAME env var (e.g. "/recipes") to enable this.
    script_name = os.environ.get('SCRIPT_NAME', '').rstrip('/')
    if script_name:
        class ScriptNameMiddleware:
            def __init__(self, wsgi_app, script_name):
                self.wsgi_app = wsgi_app
                self.script_name = script_name
            def __call__(self, environ, start_response):
                environ['SCRIPT_NAME'] = self.script_name
                path_info = environ.get('PATH_INFO', '')
                if path_info.startswith(self.script_name):
                    environ['PATH_INFO'] = path_info[len(self.script_name):]
                return self.wsgi_app(environ, start_response)
        app.wsgi_app = ScriptNameMiddleware(app.wsgi_app, script_name)

    local_ip = get_local_ip()
    print(f"\n{'='*60}")
    print(f"  Recipe Annotator is running!")
    print(f"  Local:   http://localhost:{port}")
    print(f"  Network: http://{local_ip}:{port}")
    print(f"  (Share the Network URL with others on your network)")
    print(f"{'='*60}\n")
    app.run(host='0.0.0.0', port=port, debug=True)
