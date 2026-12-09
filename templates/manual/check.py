# SPDX-License-Identifier: Apache-2.0
"""Check the built example's stylesheet bytes and their effect in Chromium."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from threading import Thread
from pathlib import Path

from playwright.sync_api import sync_playwright

assert Path('site/assets/brand.css').read_bytes() == Path('docs/assets/brand.css').read_bytes()
with ThreadingHTTPServer(('127.0.0.1', 0), partial(SimpleHTTPRequestHandler, directory='site')) as server, sync_playwright() as playwright:
    Thread(target=server.serve_forever, daemon=True).start()
    browser = playwright.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH', '/usr/bin/chromium'),
                                         args=['--no-sandbox'])
    page = browser.new_page()
    page.route('https://**/*', lambda route: route.abort())
    page.goto(f'http://127.0.0.1:{server.server_port}/')
    heading = page.get_by_role('heading', level=1)
    assert heading.evaluate("el => getComputedStyle(el).fontFamily.includes('Instrument Serif')")
