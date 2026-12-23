import functools
import http.server
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BROWSER = Path(os.environ.get('GIDORA_BROWSER', ROOT / 'build/src/out/Default/Gidora.app/Contents/MacOS/Gidora'))
CTL = ROOT / 'gidoractl/target/release/gidoractl'
SOCKET_NAME = 'control.sock'
STARTUP_SECONDS = 40
REQUEST_CAP = 1024 * 1024

failures = []


def check(name, passed, detail=''):
    print(('PASS ' if passed else 'FAIL ') + name)
    if not passed:
        failures.append(name)
        if detail:
            print('     ' + str(detail)[:600])


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


class Fixture:
    def __enter__(self):
        handler = functools.partial(QuietHandler, directory=str(Path(__file__).parent))
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}/page.html'
        return self

    def __exit__(self, *exc):
        self.server.shutdown()


def make_profile(prefs=None):
    profile = Path(tempfile.mkdtemp(prefix='gidora-e2e-'))
    (profile / 'Default').mkdir()
    preferences = {'helium': {'completed_onboarding': True,
                              'services': {'schema_version': 1, 'user_consented': False}},
                   **(prefs or {})}
    (profile / 'Default' / 'Preferences').write_text(json.dumps(preferences))
    return profile


class Browser:
    def __init__(self, url, enabled=True, extra=(), prefs=None, profile=None):
        self.url = url
        self.enabled = enabled
        self.extra = list(extra)
        self.prefs = prefs or {}
        self.owned = profile is None
        self.profile = profile

    def __enter__(self):
        if self.owned:
            self.profile = make_profile(self.prefs)
        if self.enabled:
            local_state = {'gidora': {'control_socket': {'enabled': True}}}
            (self.profile / 'Local State').write_text(json.dumps(local_state))
        self.socket = self.profile / SOCKET_NAME
        self.process = subprocess.Popen(
            [str(BROWSER), f'--user-data-dir={self.profile}', '--use-mock-keychain', '--no-first-run',
             '--no-default-browser-check', '--window-size=1200,900', *self.extra, self.url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_until_started()
        return self

    def __exit__(self, *exc):
        self.process.send_signal(signal.SIGTERM)
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        if self.owned:
            shutil.rmtree(self.profile, ignore_errors=True)

    def wait_until_started(self):
        deadline = time.time() + STARTUP_SECONDS
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise SystemExit(f'the browser exited with {self.process.returncode} during startup')
            if self.enabled and self.socket.exists():
                return
            if not self.enabled and (self.profile / 'Default' / 'History').exists():
                time.sleep(3)
                return
            time.sleep(0.2)
        raise SystemExit('the browser did not start in time')

    def ctl(self, *args, stdin=None):
        environment = dict(os.environ, GIDORA_SOCKET=str(self.socket))
        return subprocess.run([str(CTL), *args], input=stdin, capture_output=True, env=environment, timeout=90)

    def raw(self, payload, timeout=20):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(str(self.socket))
            if payload:
                connection.sendall(payload)
            chunks = []
            while True:
                chunk = connection.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return b''.join(chunks)

    def reply(self, request):
        return json.loads(self.raw((json.dumps(request) + '\n').encode()))


def text(result):
    return result.stdout.decode(errors='replace')


def error(result):
    return result.stderr.decode(errors='replace')


def disabled_cases(fixture):
    with Browser(fixture.url, enabled=False) as browser:
        check('a browser without the pref has no socket', not browser.socket.exists())
        result = browser.ctl('tab', 'list')
        check('the client reports a missing socket with exit code 1',
              result.returncode == 1 and 'Agent control socket' in error(result), error(result))


def transport_cases(browser):
    mode = browser.socket.stat().st_mode
    check('the socket is a unix socket with mode 0600',
          stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600, oct(mode))

    result = browser.ctl('version')
    lines = text(result).splitlines()
    check('version prints the client and the browser line',
          result.returncode == 0 and len(lines) == 2 and lines[0].startswith('gidoractl ')
          and lines[1].startswith('Gidora ') and lines[1].split()[1][0].isdigit(), text(result) + error(result))

    result = browser.ctl('--json', 'version')
    line = text(result)
    check('--json prints the response line unchanged',
          result.returncode == 0 and line.endswith('\n') and json.loads(line)['ok'] is True, line)

    reply = browser.reply({'cmd': 'nope'})
    check('an unknown command is named in the error',
          reply == {'ok': False, 'error': 'unknown command: nope'}, reply)

    reply = json.loads(browser.raw(b'this is not json\n'))
    check('malformed json is an invalid request',
          reply['ok'] is False and reply['error'].startswith('invalid request'), reply)

    reply = browser.reply({'args': {}})
    check('a request without cmd is an invalid request',
          reply['ok'] is False and reply['error'].startswith('invalid request'), reply)

    reply = browser.reply({'cmd': 'version', 'args': 5})
    check('args of the wrong type is an invalid request',
          reply['ok'] is False and reply['error'].startswith('invalid request'), reply)

    oversized = b'{"cmd":"version","pad":"' + b'x' * (REQUEST_CAP + 16) + b'"}\n'
    reply = json.loads(browser.raw(oversized))
    check('a request over the cap is refused', reply == {'ok': False, 'error': 'request too large'}, reply)

    started = time.time()
    silent = browser.raw(b'')
    waited = time.time() - started
    check('a silent connection is closed after about 5 s without a reply',
          silent == b'' and 4 <= waited <= 9, f'{waited:.1f}s {silent!r}')


def tabs(browser):
    result = browser.ctl('tab', 'list')
    rows = []
    for line in text(result).splitlines():
        identifier, window, active, url, title = line.split('\t')
        rows.append({'id': identifier, 'window': window, 'active': active == '*', 'url': url, 'title': title})
    return rows


def frontmost():
    return subprocess.run(['lsappinfo', 'front'], capture_output=True, text=True).stdout.strip()


def tab_cases(browser, fixture):
    listed = tabs(browser)
    check('tab list shows the fixture tab as the active one',
          len(listed) == 1 and listed[0]['active'] and listed[0]['url'] == fixture.url
          and listed[0]['title'] == 'Gidora fixture', listed)
    first = listed[0]['id']

    front = frontmost()
    result = browser.ctl('tab', 'new', fixture.url + '?n=1')
    opened = text(result).strip()
    check('tab new prints the id of the new tab', result.returncode == 0 and opened.isdigit(),
          text(result) + error(result))
    listed = tabs(browser)
    by_id = {row['id']: row for row in listed}
    check('the new tab is listed with its url', opened in by_id and by_id[opened]['url'] == fixture.url + '?n=1',
          listed)
    check('the new tab did not take the active state',
          by_id.get(first, {}).get('active') is True and by_id.get(opened, {}).get('active') is False, listed)
    check('tab new did not change the frontmost application', frontmost() == front, f'{front} -> {frontmost()}')

    reply = browser.reply({'cmd': 'tab.new', 'args': {'url': fixture.url + '?n=json'}})
    check('tab.new replies after the load with id, url and loading',
          reply['ok'] and reply['result']['loading'] is False
          and reply['result']['url'] == fixture.url + '?n=json' and isinstance(reply['result']['id'], int), reply)
    second = str(reply['result']['id'])

    result = browser.ctl('tab', 'go', '--tab', opened, fixture.url + '?n=2')
    check('tab go prints the committed url',
          result.returncode == 0 and text(result) == fixture.url + '?n=2\n', text(result) + error(result))

    for identifier in (opened, second):
        result = browser.ctl('tab', 'close', '--tab', identifier)
        check(f'tab close succeeds quietly for tab {identifier}',
              result.returncode == 0 and text(result) == '', text(result) + error(result))
    listed = tabs(browser)
    check('closed tabs leave the list and the first tab stays active',
          [row['id'] for row in listed] == [first] and listed[0]['active'], listed)

    for arguments in (['tab', 'go', '--tab', '999999', fixture.url], ['tab', 'close', '--tab', '999999']):
        result = browser.ctl(*arguments)
        check(f'{arguments[1]} on an unknown tab id fails',
              result.returncode == 1 and 'unknown tab: 999999' in error(result), error(result))

    for url in ('chrome://settings', 'file:///etc/hosts', 'javascript:alert(1)', 'not a url'):
        result = browser.ctl('tab', 'new', url)
        check(f'tab new refuses {url}',
              result.returncode == 1 and 'unsupported URL: only http and https are allowed' in error(result),
              error(result))
    result = browser.ctl('tab', 'go', 'chrome://version')
    check('tab go refuses an internal url',
          result.returncode == 1 and 'unsupported URL' in error(result), error(result))
    check('refused urls opened no tab', len(tabs(browser)) == 1)


PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
FRAME_PROBE = ("Promise.race([new Promise(r => requestAnimationFrame(() => r('fired'))), "
               "new Promise(r => setTimeout(() => r('no frame'), 2000))])")


def page_cases(browser, fixture):
    first = tabs(browser)[0]['id']
    agent = text(browser.ctl('tab', 'new', fixture.url + '?agent')).strip()
    on_agent = ['--tab', agent]

    result = browser.ctl('tab', 'text', *on_agent)
    check('tab text returns the visible text', result.returncode == 0 and 'Fixture heading' in text(result),
          text(result) + error(result))
    result = browser.ctl('tab', 'html', *on_agent)
    check('tab html returns the markup', result.returncode == 0 and '<h1 id="heading">' in text(result),
          text(result)[:200] + error(result))

    result = browser.ctl('tab', 'eval', *on_agent, '1+1')
    check('tab eval prints the value as json', result.returncode == 0 and text(result) == '2\n', text(result))
    result = browser.ctl('tab', 'eval', *on_agent, 'document.title')
    check('tab eval quotes a string', text(result) == '"Gidora fixture"\n', text(result))
    result = browser.ctl('tab', 'eval', *on_agent, '-r', 'document.title')
    check('tab eval -r prints a string raw', text(result) == 'Gidora fixture\n', text(result))
    result = browser.ctl('tab', 'eval', *on_agent, '-', stdin=b'({a: [1, 2], b: null})\n')
    check('tab eval reads the script from stdin', text(result) == '{"a":[1,2],"b":null}\n',
          text(result) + error(result))
    result = browser.ctl('tab', 'eval', *on_agent, 'undefined')
    check('an undefined value prints as null', text(result) == 'null\n', text(result) + error(result))
    result = browser.ctl('tab', 'eval', *on_agent, 'new Promise(r => setTimeout(() => r(41 + 1), 100))')
    check('tab eval awaits a promise', text(result) == '42\n', text(result) + error(result))

    result = browser.ctl('tab', 'eval', *on_agent, '-r', FRAME_PROBE)
    check('animation frames fire in an agent tab that was never active', text(result) == 'fired\n',
          text(result) + error(result))
    result = browser.ctl('tab', 'eval', *on_agent, '-r', 'document.visibilityState')
    check('an agent tab reports itself visible', text(result) == 'visible\n', text(result))
    result = browser.ctl('tab', 'eval', *on_agent, 'navigator.webdriver')
    check('navigator.webdriver stays false', text(result) == 'false\n', text(result))

    target = browser.profile / 'shot.png'
    result = browser.ctl('tab', 'shot', *on_agent, '-o', str(target))
    check('tab shot writes a png and prints its path',
          result.returncode == 0 and text(result) == f'{target}\n' and target.exists()
          and target.read_bytes().startswith(PNG_SIGNATURE) and target.stat().st_size > 1000,
          text(result) + error(result))
    result = browser.ctl('tab', 'shot', *on_agent, '-o', '-')
    check('tab shot -o - writes the png to stdout',
          result.returncode == 0 and result.stdout.startswith(PNG_SIGNATURE), result.stdout[:20])
    result = browser.ctl('tab', 'shot', *on_agent)
    default = Path(text(result).strip())
    check('tab shot without -o names a file after the tab',
          result.returncode == 0 and default.name.startswith(f'gidora-shot-{agent}-') and default.exists(),
          text(result) + error(result))
    default.unlink(missing_ok=True)

    result = browser.ctl('tab', 'eval', *on_agent, "throw new Error('boom')")
    check('a throwing script is a script error',
          result.returncode == 1 and 'script error' in error(result) and 'boom' in error(result), error(result))
    result = browser.ctl('tab', 'eval', *on_agent, "throw 'plain'")
    check('a thrown non-error value is reported too',
          result.returncode == 1 and 'script error' in error(result) and 'plain' in error(result), error(result))
    reply = browser.reply({'cmd': 'tab.eval', 'args': {'tab': int(agent)}})
    check('tab.eval without an expression is an invalid request',
          reply['ok'] is False and reply['error'].startswith('invalid request'), reply)

    result = browser.ctl('tab', 'eval', '-r', 'location.href')
    check('a command without --tab acts on the active tab', text(result) == fixture.url + '\n',
          text(result) + error(result))
    result = browser.ctl('tab', 'text')
    check('tab text without --tab reads the active tab', 'Fixture heading' in text(result), error(result))

    browser.ctl('tab', 'close', *on_agent)
    result = browser.ctl('tab', 'text', *on_agent)
    check('a page command on a closed tab fails',
          result.returncode == 1 and f'unknown tab: {agent}' in error(result), error(result))
    listed = tabs(browser)
    check('the active tab is the same after the page commands',
          [row['id'] for row in listed if row['active']] == [first], listed)


def wait_cases(browser, fixture):
    present = 'document.getElementById("late") !== null'
    result = browser.ctl('tab', 'new', '--wait-for', '#late', fixture.url + '?late=new')
    agent = text(result).strip()
    on_agent = ['--tab', agent]
    there = text(browser.ctl('tab', 'eval', *on_agent, present))
    check('tab new --wait-for answers when the element is there',
          result.returncode == 0 and agent.isdigit() and there == 'true\n', error(result) + there)

    result = browser.ctl('tab', 'go', *on_agent, '--wait-for', '#late', fixture.url + '?late=go')
    there = text(browser.ctl('tab', 'eval', *on_agent, present))
    check('tab go --wait-for waits on the new page, not on the old one',
          result.returncode == 0 and text(result) == fixture.url + '?late=go\n' and there == 'true\n',
          text(result) + error(result) + there)

    result = browser.ctl('tab', 'text', *on_agent, '--selector', '#late')
    check('tab text --selector returns only that element', text(result) == 'Late content\n',
          text(result) + error(result))
    result = browser.ctl('tab', 'text', *on_agent, '--selector', '#missing')
    check('tab text names a selector without a match',
          result.returncode == 1 and 'selector not found: #missing' in error(result), error(result))
    result = browser.ctl('tab', 'text', *on_agent, '--selector', '##')
    check('tab text with an invalid selector is a script error',
          result.returncode == 1 and 'script error' in error(result), error(result))

    result = browser.ctl('tab', 'go', *on_agent, '--wait-for', '##', fixture.url)
    check('an invalid --wait-for selector fails at once and names the tab',
          result.returncode == 1 and f'tab {agent}: script error' in error(result), error(result))
    result = browser.ctl('tab', 'go', *on_agent, '--wait-for', '#missing', fixture.url)
    check('a --wait-for without a match still prints the url and fails after 30 s',
          result.returncode == 1 and text(result) == fixture.url + '\n'
          and 'waiting for: #missing' in error(result), text(result) + error(result))
    for command, key in (('tab.go', 'wait_for'), ('tab.text', 'selector')):
        reply = browser.reply({'cmd': command, 'args': {'tab': int(agent), 'url': fixture.url, key: 5}})
        check(f'{command} with a {key} that is not a string is an invalid request',
              reply['ok'] is False and reply['error'].startswith('invalid request'), reply)
    browser.ctl('tab', 'close', *on_agent)


def press_cases(browser, fixture):
    agent = text(browser.ctl('tab', 'new', fixture.url + '?press')).strip()
    on_agent = ['--tab', agent]

    def value(script):
        return text(browser.ctl('tab', 'eval', *on_agent, '-r', script)).strip()

    def press(key):
        return browser.ctl('tab', 'press', *on_agent, key)

    browser.ctl('tab', 'click', *on_agent, '#search')
    browser.ctl('tab', 'type', *on_agent, 'abc')
    press('ArrowLeft')
    press('Backspace')
    check('ArrowLeft moves the caret and Backspace deletes', value('search.value') == 'ac', value('search.value'))
    press('Delete')
    check('Delete removes the character after the caret', value('search.value') == 'a', value('search.value'))
    press('Space')
    check('Space types a space', value('JSON.stringify(search.value)') == '"a "', value('search.value'))
    result = press('Enter')
    check('Enter submits the form and prints nothing',
          result.returncode == 0 and text(result) == '' and value('document.title') == 'submitted',
          error(result) + value('document.title'))
    press('Tab')
    check('Tab moves the focus to the next field', value('document.activeElement.id') == 'next',
          value('document.activeElement.id'))
    browser.ctl('tab', 'eval', *on_agent,
                "document.addEventListener('keydown', e => document.title = `${e.key} ${e.code} ${e.isTrusted}`)")
    press('Escape')
    check('Escape reaches the page as a trusted key', value('document.title') == 'Escape Escape true',
          value('document.title'))
    browser.ctl('tab', 'eval', *on_agent, 'document.activeElement.blur()')
    press('End')
    bottom = value('new Promise(r => { const t = setInterval(() => scrollY > 1000 && (clearInterval(t), r(true)), 100); '
                   'setTimeout(() => r(false), 10000); })')
    check('End scrolls to the end of the page', bottom == 'true', value('scrollY'))

    for arguments, message in (({'key': 'Return'}, 'unknown key: Return'), ({}, 'invalid request')):
        reply = browser.reply({'cmd': 'tab.press', 'args': {'tab': int(agent), **arguments}})
        check(f'tab.press with {arguments} fails', reply['ok'] is False and reply['error'].startswith(message), reply)
    browser.ctl('tab', 'close', *on_agent)


def input_cases(browser, fixture):
    agent = text(browser.ctl('tab', 'new', fixture.url + '?input')).strip()
    on_agent = ['--tab', agent]

    def title():
        return text(browser.ctl('tab', 'eval', *on_agent, '-r', 'document.title')).strip()

    result = browser.ctl('tab', 'click', *on_agent, '#near')
    check('tab click by selector presses the button',
          result.returncode == 0 and text(result) == '' and title() == 'near clicked', error(result) + title())
    result = browser.ctl('tab', 'click', *on_agent, '#far')
    check('tab click scrolls an element below the fold into view',
          result.returncode == 0 and title() == 'far clicked', error(result) + title())

    browser.ctl('tab', 'eval', *on_agent, "scrollTo(0, 0); document.title = 'reset'")
    reply = browser.reply({'cmd': 'tab.click', 'args': {'tab': int(agent), 'selector': '#near'}})
    check('tab.click answers with the point it clicked',
          reply['ok'] and reply['result']['x'] > 0 and reply['result']['y'] > 0, reply)
    browser.ctl('tab', 'eval', *on_agent, "document.title = 'reset'")
    point = f"{reply['result']['x']},{reply['result']['y']}"
    result = browser.ctl('tab', 'click', *on_agent, '--at', point)
    check('tab click --at presses the same point', result.returncode == 0 and title() == 'near clicked',
          error(result) + title())

    browser.ctl('tab', 'click', *on_agent, '#field')
    result = browser.ctl('tab', 'type', *on_agent, 'hello')
    value = text(browser.ctl('tab', 'eval', *on_agent, '-r', 'document.getElementById("field").value'))
    check('tab type inserts text into the focused field',
          result.returncode == 0 and text(result) == '' and value == 'hello\n', error(result) + value)
    result = browser.ctl('tab', 'type', *on_agent, '-', stdin=b' world')
    value = text(browser.ctl('tab', 'eval', *on_agent, '-r', 'document.getElementById("field").value'))
    check('tab type reads the text from stdin', result.returncode == 0 and value == 'hello world\n',
          error(result) + value)

    result = browser.ctl('tab', 'click', *on_agent, '#missing')
    check('a selector without a match is named in the error',
          result.returncode == 1 and 'selector not found: #missing' in error(result), error(result))
    result = browser.ctl('tab', 'click', *on_agent, '##')
    check('an invalid selector is a script error', result.returncode == 1 and 'script error' in error(result),
          error(result))
    for arguments in ({}, {'selector': '#near', 'x': 1, 'y': 2}, {'x': 1}):
        reply = browser.reply({'cmd': 'tab.click', 'args': {'tab': int(agent), **arguments}})
        check(f'tab.click with {sorted(arguments)} is an invalid request',
              reply['ok'] is False and reply['error'].startswith('invalid request'), reply)
    reply = browser.reply({'cmd': 'tab.type', 'args': {'tab': int(agent)}})
    check('tab.type without text is an invalid request',
          reply['ok'] is False and reply['error'].startswith('invalid request'), reply)
    browser.ctl('tab', 'close', *on_agent)


def internal_page_cases():
    with Browser('chrome://version') as browser:
        commands = (['tab', 'text'], ['tab', 'html'], ['tab', 'eval', '1'], ['tab', 'shot', '-o', '-'],
                    ['tab', 'click', 'body'], ['tab', 'type', 'x'], ['tab', 'press', 'Enter'])
        for command in commands:
            result = browser.ctl(*command)
            check(f'{command[1]} refuses a browser-internal page',
                  result.returncode == 1 and 'does not show a web page' in error(result) and result.stdout == b'',
                  error(result))


def incognito_cases(fixture):
    with Browser(fixture.url, extra=['--incognito']) as browser:
        result = browser.ctl('tab', 'list')
        check('an incognito window is not listed', result.returncode == 0 and text(result) == '', text(result))
        result = browser.ctl('tab', 'close')
        check('an incognito window is not a target',
              result.returncode == 1 and 'no browser window' in error(result), error(result))
        result = browser.ctl('tab', 'text')
        check('a page command has no target in an incognito window',
              result.returncode == 1 and 'no browser window' in error(result), error(result))
        result = browser.ctl('tab', 'new', fixture.url)
        check('tab new does not open into an incognito window',
              result.returncode == 1 and 'no browser window' in error(result), error(result))


def inactive_tab_cases(fixture):
    threshold = 4
    switch = f'--close-inactive-tabs-after-seconds={threshold}'
    enabled = {'gidora': {'tabs': {'close_inactive_tabs': True}}}
    with Browser(fixture.url, extra=[switch], prefs=enabled) as browser:
        browser.ctl('tab', 'new', fixture.url)
        browser.ctl('tab', 'new', fixture.url)
        check('two background tabs are open before the threshold', len(tabs(browser)) == 3, tabs(browser))
        time.sleep(threshold * 2)
        left = tabs(browser)
        check('background tabs are closed after the threshold and the active tab stays',
              len(left) == 1 and left[0]['active'], left)
    with Browser(fixture.url, extra=[switch]) as browser:
        browser.ctl('tab', 'new', fixture.url)
        time.sleep(threshold * 2)
        check('background tabs stay when the pref is off', len(tabs(browser)) == 2, tabs(browser))


UBLOCK = 'blockjmkbacgjkknlgpkjjiijinjdanf'


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def launch_with_config(fixture, profile, config, until=lambda status: True):
    config_dir = profile / 'config'
    config_dir.mkdir(exist_ok=True)
    if config is None:
        (config_dir / 'config.json').unlink(missing_ok=True)
    else:
        (config_dir / 'config.json').write_text(config if isinstance(config, str) else json.dumps(config))
    status_file = profile / 'Default' / 'Gidora Config Status.json'
    status_file.unlink(missing_ok=True)
    with Browser(fixture.url, enabled=False, profile=profile):
        deadline = time.time() + 20
        while time.time() < deadline:
            status = read_json(status_file)
            if status and until(status):
                break
            time.sleep(0.2)
    preferences = json.loads((profile / 'Default' / 'Preferences').read_text())
    return preferences, read_json(status_file) or {}


def pref(preferences, dotted):
    value = preferences
    for part in dotted.split('.'):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def ublock_data(profile):
    default = profile / 'Default'
    return [path for path in (default / 'Local Extension Settings' / UBLOCK,
                              default / 'IndexedDB' / f'chrome-extension_{UBLOCK}_0.indexeddb.leveldb')
            if path.exists()]


def config_cases(fixture):
    profile = make_profile()
    try:
        preferences, status = launch_with_config(fixture, profile, None)
        check('config: no file is reported and nothing changes',
              status.get('read') == 'no file' and pref(preferences, 'gidora.tabs.close_inactive_tabs') is None, status)

        settings = {'gidora.tabs.close_inactive_tabs': True,
                    'helium.services.bangs': False,
                    'gidora.tabs.group_background_links': 'yes',
                    'browser.show_home_button': True}
        listed = [{'id': UBLOCK, 'pinned': True}]
        reconciled = lambda status: 'reconcile' in status.get('extensions', {})
        preferences, status = launch_with_config(fixture, profile, {'version': 1, 'settings': settings,
                                                                    'extensions': listed}, until=reconciled)
        check('config: allowed Gidora and Helium settings apply',
              pref(preferences, 'gidora.tabs.close_inactive_tabs') is True
              and pref(preferences, 'helium.services.bangs') is False
              and pref(status, 'settings.applied') == ['gidora.tabs.close_inactive_tabs', 'helium.services.bangs'],
              status)
        check('config: a wrong type and a key off the list are skipped',
              pref(status, 'settings.skipped') == {'gidora.tabs.group_background_links': 'wrong type',
                                                   'browser.show_home_button': 'not allowed'}
              and pref(preferences, 'browser.show_home_button') is None, status)
        check('config: the pinned list follows the file',
              pref(preferences, 'extensions.pinned_extensions') == [UBLOCK]
              and pref(status, 'extensions.reconcile') == 'ok', (status, pref(preferences, 'extensions')))
        check('config: uBlock has data while it is listed', ublock_data(profile) != [], profile)

        preferences['gidora']['tabs']['close_inactive_tabs'] = False
        (profile / 'Default' / 'Preferences').write_text(json.dumps(preferences))
        missing = 'a' * 32
        preferences, status = launch_with_config(fixture, profile, {
            'version': 1, 'settings': {'gidora.tabs.close_inactive_tabs': True},
            'extensions': [{'id': UBLOCK}, {'id': missing}]}, until=reconciled)
        check('config: the file wins over a value changed in the UI',
              pref(preferences, 'gidora.tabs.close_inactive_tabs') is True, status)
        check('config: an install without Helium services consent is reported',
              'Helium services' in str(pref(status, f'extensions.failed.{missing}')), status)
        check('config: an unpinned entry leaves the toolbar',
              pref(preferences, 'extensions.pinned_extensions') == [], pref(preferences, 'extensions'))

        for name, extensions in (('an empty list', []), ('a duplicate id', [{'id': UBLOCK}, {'id': UBLOCK}]),
                                ('an upper-case id', [{'id': UBLOCK.upper()}])):
            preferences, status = launch_with_config(fixture, profile, {'version': 1, 'extensions': extensions},
                                                     until=reconciled)
            check(f'config: {name} skips the extension pass',
                  str(pref(status, 'extensions.reconcile')).startswith('skipped:') and ublock_data(profile) != [],
                  status)

        preferences, status = launch_with_config(fixture, profile, '{"version": 1,')
        check('config: broken JSON is reported and the browser starts',
              status.get('read') == 'the file is not a JSON object', status)

        purged = lambda status: pref(status, 'extensions.ublock') == 'data deleted'
        preferences, status = launch_with_config(fixture, profile, {'version': 1, 'extensions': [{'id': missing}]},
                                                 until=purged)
        check('config: uBlock left out of the list loses its data',
              pref(status, 'extensions.ublock') == 'data deleted' and ublock_data(profile) == []
              and pref(preferences, 'gidora.config.ublock_data_may_exist') is False,
              (status, ublock_data(profile)))

        preferences, status = launch_with_config(fixture, profile, {'version': 1, 'extensions': [{'id': missing}]},
                                                 until=reconciled)
        check('config: a launch without uBlock keeps it off',
              status.get('read') == 'ok' and ublock_data(profile) == [] and 'ublock' not in status.get('extensions', {}),
              status)

        preferences, status = launch_with_config(fixture, profile, None, until=lambda status: ublock_data(profile))
        check('config: without a file uBlock is stock again', ublock_data(profile) != [], status)
        preferences, status = launch_with_config(fixture, profile, {'version': 1, 'extensions': [{'id': missing}]},
                                                 until=purged)
        check('config: uBlock data from a launch without a file is deleted too',
              pref(status, 'extensions.ublock') == 'data deleted' and ublock_data(profile) == [], status)

        preferences, status = launch_with_config(fixture, profile, {'version': 1, 'extensions': [{'id': UBLOCK}]},
                                                 until=reconciled)
        check('config: uBlock listed again loads and keeps data',
              ublock_data(profile) != [] and pref(preferences, 'gidora.config.ublock_data_may_exist') is True,
              status)
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def main():
    for path in (BROWSER, CTL):
        if not path.exists():
            raise SystemExit(f'{path} is missing, build it first')
    with Fixture() as fixture:
        disabled_cases(fixture)
        incognito_cases(fixture)
        with Browser(fixture.url) as browser:
            transport_cases(browser)
            tab_cases(browser, fixture)
            page_cases(browser, fixture)
            input_cases(browser, fixture)
            wait_cases(browser, fixture)
            press_cases(browser, fixture)
            check('one tab is left and it is active',
                  len(tabs(browser)) == 1 and tabs(browser)[0]['active'], tabs(browser))
        internal_page_cases()
        inactive_tab_cases(fixture)
        config_cases(fixture)
    if failures:
        print(f'\n{len(failures)} failed: ' + '; '.join(failures))
        sys.exit(1)
    print('\nall passed')


main()
