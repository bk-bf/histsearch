#!/usr/bin/env python3
import calendar
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ghmode

HOME = os.path.expanduser('~')
ATUIN_DB = os.path.join(HOME, '.local/share/atuin/history.db')
PROJECTS = os.path.join(HOME, '.claude/projects')
CODEX_SESSIONS = os.path.join(HOME, '.codex/sessions')
AGY_DIR = os.path.join(HOME, '.gemini/antigravity-cli')
AGY_BRAIN = os.path.join(AGY_DIR, 'brain')
AGY_DB = os.path.join(AGY_DIR, 'conversation_summaries.db')
STATE = os.path.join(os.environ.get('XDG_STATE_HOME', os.path.join(HOME, '.local/state')), 'histsearch', 'last.json')
CACHE = os.path.join(os.environ.get('XDG_CACHE_HOME', os.path.join(HOME, '.cache')), 'histsearch', 'ses')
PENDING = os.path.join(os.path.dirname(STATE), 'pending.json')
HIDDEN = os.path.join(os.path.dirname(STATE), 'hidden.json')
BACKDROP = os.path.join(os.path.dirname(STATE), 'keys-backdrop')
RESUMES = os.path.join(os.path.dirname(STATE), 'resumes.log')
CONFIRM = 'delete '
GH_POLL_S = 20
TEXT_CAP = 400
MODES = ('all', 'sh', 'ses', 'gh')
ICONS = {'all': '', 'sh': '\ue957 ', 'ses': '\uec77 ', 'msg': '\ueac7 ', 'gh': '\uf408 '}
AGENT_ICONS = {'cc': '\uec82 ', 'cdx': '\uec81 ', 'agy': '\uec21 '}
FOOTERS = {
    'gh': '↵ view  ctrl-o browser  ctrl-r refresh  tab mode  ? keys',
    'ses:sessions': '↵ resume  ctrl-t messages  ctrl-x delete  ctrl-d here  tab mode  ? keys',
    'ses:messages': '↵ resume  ctrl-t sessions  ctrl-x hide  ctrl-d here  tab mode  ? keys',
}
FOOTER = '↵ open  ctrl-x delete  ctrl-d here  tab mode  ? keys'
COMMON_KEYS = [('ctrl-r', 'refresh'), ('tab / shift-tab', 'next / previous mode'),
               ('ctrl-p / ctrl-n', 'earlier searches'), ('?', 'this list'), ('esc', 'close')]
KEYS = {'gh': [('↵', 'read it here'), ('ctrl-o', 'open in the browser'), ('alt-↵', 'copy the url'),
               ('ctrl-d', 'next repo'), ('ctrl-t', 'all, issues, pull requests, commits'),
               ('alt-c', 'open or closed'), ('ctrl-s', 'next sort column'), ('alt-s', 'flip the sort')],
        '': [('↵', 'insert the command, or resume the session'), ('alt-↵', 'copy it'),
             ('ctrl-x', 'delete / hide it'), ('ctrl-d', 'only this directory'),
             ('ctrl-t', 'in ses: toggle sessions / messages'),
             ('ctrl-s', 'shell history only'), ('ctrl-c', 'sessions only')]}
PREVIEW_PCT = 44
ANSI = re.compile(r'\x1b\[[0-9;]*m')
EDITOR_NOISE = re.compile(r'^\s*(<|Stop hook feedback|\[Request interrupted|This session is being continued from a previous)')
USER_REQUEST_RE = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.S)
INDEX_VERSION = 4

DIM, RESET, BOLD, RED, ACCENT = '\x1b[2m', '\x1b[0m', '\x1b[1m', '\x1b[31m', '\x1b[35m'
BLUE, CYAN, GREEN = '\x1b[34m', '\x1b[36m', '\x1b[32m'
SPEAKERS = {'you': ACCENT + BOLD, 'claude': BLUE, 'codex': GREEN, 'agy': CYAN, 'bash': CYAN, 'title': DIM}
AGENT_COLORS = {'cc': ACCENT, 'cdx': GREEN, 'agy': CYAN}
AGENT_NAMES = {'cc': 'claude', 'cdx': 'codex', 'agy': 'agy'}


def flat(s):
    return ' '.join(s.split())[:TEXT_CAP]


def tilde(p):
    return '~' + p[len(HOME):] if p == HOME or p.startswith(HOME + '/') else p


def short_loc(p):
    p = tilde(p)
    parts = p.split('/')
    if len(parts) > 3:
        p = '/'.join([parts[0]] + [s[:1] for s in parts[1:-1]] + [parts[-1]])
    return p


def age(epoch, now):
    d = max(0, now - epoch)
    for unit, n in (('y', 31536000), ('mo', 2592000), ('w', 604800), ('d', 86400), ('h', 3600), ('m', 60)):
        if d >= n:
            return f'{int(d // n)}{unit}'
    return 'now'


def shell_rows(cwd_filter=None):
    if not os.path.exists(ATUIN_DB):
        return []
    db = sqlite3.connect(f'file:{ATUIN_DB}?mode=ro', uri=True)
    q = ('select id, max(timestamp), duration, exit, command, cwd, hostname, count(*) from history '
         'where deleted_at is null {} group by command')
    args = ()
    if cwd_filter:
        q = q.format('and cwd = ?')
        args = (cwd_filter,)
    else:
        q = q.format('')
    out = []
    for hid, ts, dur, ex, cmd, cwd, host, n in db.execute(q, args):
        out.append((ts / 1e9, 'sh', hid, cwd, f'{ex}|{dur}|{host}|{n}', flat(cmd.replace('\n', ' ↵ ')), ex > 0))
    db.close()
    return out


def parse_ts(s):
    try:
        return calendar.timegm(time.strptime(s[:19], '%Y-%m-%dT%H:%M:%S'))
    except (TypeError, ValueError):
        return 0.0


def resume_cmd(agent, sid):
    if agent == 'cdx':
        return f'codex resume {sid}'
    if agent == 'agy':
        return f'agy --resume {sid}'
    return f'claude --resume {sid}'


def log_resume(cmd, cwd):
    os.makedirs(os.path.dirname(RESUMES), exist_ok=True)
    with open(RESUMES, 'a', encoding='utf-8') as fh:
        fh.write(f'{time.strftime("%F %T")}\t{cwd}\t{cmd}\n')


def index_claude_session(path):
    rows, title, cwd, sid = [], '', '', os.path.basename(path)[:-6]
    with open(path, encoding='utf-8', errors='replace') as fh:
        for line in fh:
            if '"type":"attachment"' in line[:40]:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t = r.get('type')
            if t == 'ai-title':
                title = r.get('aiTitle') or title
                continue
            if t not in ('user', 'assistant') or r.get('isSidechain') or r.get('isMeta'):
                continue
            cwd = cwd or r.get('cwd', '')
            ts = parse_ts(r.get('timestamp'))
            content = (r.get('message') or {}).get('content')
            if isinstance(content, str):
                content = [{'type': 'text', 'text': content}]
            for b in content or ():
                bt = b.get('type')
                if t == 'user' and bt == 'text' and not EDITOR_NOISE.match(b.get('text', '')):
                    rows.append((ts, 'you', flat(b['text'])))
                elif t == 'assistant' and bt == 'text' and b.get('text', '').strip():
                    rows.append((ts, 'claude', flat(b['text'])))
                elif t == 'assistant' and bt == 'tool_use' and b.get('name') == 'Bash':
                    rows.append((ts, 'bash', flat(b.get('input', {}).get('command', ''))))
    if title and rows:
        rows.insert(0, (rows[0][0], 'title', flat(title)))
    return sid, cwd, title, rows


def index_codex_session(path):
    rows, title, cwd, sid = [], '', '', ''
    with open(path, encoding='utf-8', errors='replace') as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t = r.get('type')
            p = r.get('payload')
            if not isinstance(p, dict):
                continue
            ts = parse_ts(r.get('timestamp'))
            if t == 'session_meta':
                sid = p.get('id') or p.get('session_id') or sid
                cwd = p.get('cwd') or cwd
                continue
            if t == 'event_msg':
                pt = p.get('type')
                if pt == 'item_completed':
                    item = p.get('item') or {}
                    if item.get('type') == 'UserMessage':
                        parts = [b.get('text', '') for b in (item.get('content') or ()) if isinstance(b, dict) and b.get('text')]
                        txt = flat(' '.join(parts))
                        if txt:
                            rows.append((ts, 'you', txt))
                elif pt == 'user_message' and p.get('message'):
                    txt = flat(p['message'])
                    if txt:
                        rows.append((ts, 'you', txt))
            elif t == 'response_item':
                pt = p.get('type')
                if pt == 'message' and p.get('role') == 'assistant':
                    parts = [b.get('text', '') for b in (p.get('content') or ()) if isinstance(b, dict) and b.get('text')]
                    txt = flat(' '.join(parts))
                    if txt:
                        rows.append((ts, 'codex', txt))
                elif pt == 'custom_tool_call' and p.get('name') in ('exec', 'shell', 'exec_command'):
                    inp = p.get('input') or ''
                    if isinstance(inp, str) and inp.strip():
                        rows.append((ts, 'bash', flat(inp)))
                elif pt == 'function_call' and p.get('name') in ('shell', 'shell_command', 'exec_command'):
                    try:
                        args = json.loads(p.get('arguments') or '{}')
                        cmd = args.get('cmd') or args.get('command') or ''
                        if isinstance(cmd, list):
                            cmd = ' '.join(str(x) for x in cmd)
                        if cmd:
                            rows.append((ts, 'bash', flat(cmd)))
                    except ValueError:
                        pass
    if not sid:
        m = re.search(r'([0-9a-f]{8}-[0-9a-f-]{27})$', os.path.basename(path)[:-6])
        sid = m.group(1) if m else os.path.basename(path)[:-6]
    return sid, cwd, title, rows


def agy_summaries():
    meta = {}
    if not os.path.exists(AGY_DB):
        return meta
    try:
        db = sqlite3.connect(f'file:{AGY_DB}?mode=ro', uri=True)
        for cid, title, uris, parent in db.execute(
                'select conversation_id, title, workspace_uris, parent_conversation_id from conversation_summaries'):
            cwd = ''
            try:
                ul = json.loads(uris or '[]')
                if ul and isinstance(ul[0], str):
                    u = ul[0]
                    cwd = u[7:] if u.startswith('file://') else u
            except ValueError:
                pass
            meta[cid] = {'title': title or '', 'cwd': cwd, 'parent': parent or ''}
        db.close()
    except sqlite3.Error:
        pass
    return meta


def unquote_agy_arg(val):
    if not isinstance(val, str):
        return ''
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            return json.loads(val)
        except ValueError:
            return val[1:-1]
    return val


def index_agy_session(path, summary):
    sid = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))
    title = summary.get('title', '')
    cwd = summary.get('cwd', '')
    rows = []
    with open(path, encoding='utf-8', errors='replace') as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            ts = parse_ts(r.get('created_at'))
            t, src = r.get('type'), r.get('source')
            if t == 'USER_INPUT' and src == 'USER_EXPLICIT':
                c = r.get('content') or ''
                m = USER_REQUEST_RE.search(c)
                txt = flat(m.group(1) if m else c)
                if txt:
                    rows.append((ts, 'you', txt))
            elif t == 'PLANNER_RESPONSE' and src == 'MODEL':
                c = (r.get('content') or '').strip()
                if c:
                    rows.append((ts, 'agy', flat(c)))
                for tc in r.get('tool_calls') or ():
                    if tc.get('name') == 'run_command':
                        cmd = unquote_agy_arg((tc.get('args') or {}).get('CommandLine', ''))
                        if cmd:
                            rows.append((ts, 'bash', flat(cmd)))
    if title and rows:
        rows.insert(0, (rows[0][0], 'title', flat(title)))
    return sid, cwd, title, rows


def _update_cache(cache_key, agent, path, indexer, *extra):
    st = os.stat(path)
    stamp = f'v{INDEX_VERSION} {st.st_mtime_ns} {st.st_size}'
    cache = os.path.join(CACHE, cache_key + '.tsv')
    try:
        with open(cache, encoding='utf-8') as fh:
            if fh.readline().rstrip('\n') == stamp:
                return
    except OSError:
        pass
    sid, cwd, title, rows = indexer(path, *extra)
    tmp = cache + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        fh.write(stamp + '\n')
        fh.write(json.dumps({'agent': agent, 'sid': sid, 'cwd': cwd, 'title': title, 'path': path}) + '\n')
        for ts, kind, text in rows:
            fh.write(f'{ts:.0f}\t{kind}\t{text}\n')
    os.replace(tmp, cache)


def refresh_index():
    os.makedirs(CACHE, exist_ok=True)
    live = set()
    for path in glob.glob(os.path.join(PROJECTS, '*', '*.jsonl')):
        key = 'cc_' + os.path.basename(path)[:-6]
        live.add(key)
        _update_cache(key, 'cc', path, index_claude_session)
    for path in glob.glob(os.path.join(CODEX_SESSIONS, '**', '*.jsonl'), recursive=True):
        m = re.search(r'([0-9a-f]{8}-[0-9a-f-]{27})$', os.path.basename(path)[:-6])
        key = 'cdx_' + (m.group(1) if m else os.path.basename(path)[:-6])
        live.add(key)
        _update_cache(key, 'cdx', path, index_codex_session)
    summaries = agy_summaries()
    for path in glob.glob(os.path.join(AGY_BRAIN, '*', '.system_generated', 'logs', 'transcript.jsonl')):
        cid = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))
        s = summaries.get(cid, {})
        if s.get('parent'):
            continue
        key = 'agy_' + cid
        live.add(key)
        _update_cache(key, 'agy', path, index_agy_session, s)
    for f in glob.glob(os.path.join(CACHE, '*.tsv')):
        if os.path.basename(f)[:-4] not in live:
            os.unlink(f)


def read_session(key):
    with open(os.path.join(CACHE, key + '.tsv'), encoding='utf-8') as fh:
        fh.readline()
        meta = json.loads(fh.readline())
        rows = [l.rstrip('\n').split('\t', 2) for l in fh]
    return meta, rows


def row_id(key, row):
    return hashlib.sha1('\t'.join([key, *row]).encode()).hexdigest()[:16]


def load_hidden():
    try:
        with open(HIDDEN, encoding='utf-8') as fh:
            return set(json.load(fh))
    except (OSError, ValueError):
        return set()


def message_rows(cwd_filter=None):
    out = []
    hidden = load_hidden()
    for f in glob.glob(os.path.join(CACHE, '*.tsv')):
        key = os.path.basename(f)[:-4]
        try:
            meta, rows = read_session(key)
        except (OSError, ValueError):
            continue
        if cwd_filter and meta['cwd'] != cwd_filter:
            continue
        agent = meta.get('agent', 'cc')
        for i, (ts, kind, text) in enumerate(rows):
            if kind == 'title' or row_id(key, rows[i]) in hidden:
                continue
            shown = f'{DIM}${RESET} {text}' if kind == 'bash' else f'{DIM}{text}{RESET}' if kind in ('claude', 'codex', 'agy') else text
            out.append((float(ts), 'msg', key, meta['cwd'], f'{kind}|{i}|{agent}', shown, False))
    return out


def session_rows(cwd_filter=None):
    newest, groups = {}, {}
    for f in glob.glob(os.path.join(CACHE, '*.tsv')):
        key = os.path.basename(f)[:-4]
        try:
            meta, rows = read_session(key)
        except (OSError, ValueError):
            continue
        if not rows or (cwd_filter and meta['cwd'] != cwd_filter):
            continue
        agent = meta.get('agent', 'cc')
        sid = meta.get('sid', key)
        prompts = [r[2] for r in rows if r[1] == 'you']
        label = meta['title'] or (prompts[0] if prompts else sid[:8])
        row = (max(float(r[0]) for r in rows), 'ses', key, meta['cwd'], f'session|0|{agent}', label, False)
        k = (agent, label, meta['cwd'])
        groups.setdefault(k, []).append(key)
        if k not in newest or row[0] > newest[k][0]:
            newest[k] = row
    return [r[:4] + (f'session|{",".join(groups[k])}|{k[0]}',) + r[5:] for k, r in newest.items()]


def cells(s):
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(c) in 'WF' else 0 if unicodedata.combining(c) else 1
               for c in ANSI.sub('', s))


def fit(s, width):
    if cells(s) <= width:
        return s + ' ' * (width - cells(s))
    out, used, i = [], 0, 0
    while i < len(s):
        m = ANSI.match(s, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        w = cells(s[i])
        if used + w > width - 1:
            break
        out.append(s[i])
        used += w
        i += 1
    return ''.join(out) + RESET + '…' + ' ' * (width - used - 1)


def list_width(mode):
    cols = int(os.environ.get('HS_COLS') or 0) or 120
    if has_preview(mode):
        cols -= -(-cols * PREVIEW_PCT // 100) + 1
    return cols - 3


def has_preview(mode):
    return True


def place(src, cwd):
    if cwd in ('', 'unknown'):
        return ''
    if cwd == HOME:
        return '~'
    return os.path.basename(cwd.rstrip('/')) or cwd


def gh_rows():
    _, items = ghmode.cached_items('open')
    out = []
    for it in items or ():
        r = ghmode.item_row(it)
        out.append((r['updated'], 'gh', r['key'], '', r['kind'], f'{DIM}{r["id"]}{RESET} {r["title"]}', False))
    return out


def gh_column(name, width, st, right=False):
    if st['sort'] != name:
        return DIM + (name.rjust(width) if right else name.ljust(width)) + RESET
    arrow = '▼' if st['desc'] else '▲'
    return ACCENT + (f'{arrow} {name}'.rjust(width) if right else f'{name} {arrow}'.ljust(width)) + RESET


def gh_list():
    st = ghmode.load_state()
    try:
        at, rows = ghmode.rows(st)
        repos, status = ghmode.filter_line(st, at)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as e:
        repos, status = ghmode.filter_line(st, 0)
        rows, status = [], f'{status}   {RED}{e}{RESET}'
    width = list_width('gh')
    tw = max(10, width - 41)
    now = time.time()
    print(f'gh\t\t\t\t{fit(repos, width).rstrip()}')
    print(f'gh\t\t\t\t{fit(status, width).rstrip()}')
    print(f'gh\t\t\t\t  {gh_column("type", 8, st)} {gh_column("id", 8, st)} {gh_column("title", tw, st)} '
          f'{gh_column("repo", 14, st, True)} {gh_column("age", 5, st, True)}')
    for r in rows:
        c = ghmode.COLOURS.get(r['type'], '')
        title = f'{DIM}{r["title"]}{RESET}' if r['state'] != 'open' else r['title']
        if r['comments']:
            title += f' {DIM}[{r["comments"]}]{RESET}'
        repo = ghmode.short(r['repo'])[:14]
        icon, ic = ghmode.STATE_ICONS.get((r['kind'], r['state']), (ghmode.ICONS[r['kind']], c))
        tc = c if r['state'] == 'open' else DIM
        print(f'gh\t{r["key"]}\t{r["cwd"]}\t{r["kind"]}\t{ic}{icon}{RESET} {tc}{r["type"]:<8}{RESET} '
              f'{DIM}{r["id"]:<8}{RESET} {fit(title, tw)} {DIM}{repo:>14} {age(r["updated"], now):>5}{RESET}')


def cmd_list(mode, cwd_filter, ses_view='sessions'):
    if mode == 'gh':
        gh_list()
        return
    rows = []
    if mode in ('all', 'sh'):
        rows += shell_rows(cwd_filter)
    if mode != 'sh':
        refresh_index()
    if mode == 'all' or (mode == 'ses' and ses_view == 'messages'):
        rows += message_rows(cwd_filter)
    if mode == 'all' or (mode == 'ses' and ses_view == 'sessions'):
        rows += session_rows(cwd_filter)
    if mode == 'all' and not cwd_filter:
        rows += gh_rows()
    rows.sort(key=lambda r: r[0], reverse=True)
    now = time.time()
    width = list_width(mode)
    w = sys.stdout.write
    for ts, src, key, cwd, meta, text, failed in rows:
        if src in ('ses', 'msg'):
            agent = meta.split('|')[2] if meta.count('|') >= 2 else 'cc'
            colour = AGENT_COLORS.get(agent, ACCENT)
            icon = AGENT_ICONS.get(agent, ICONS[src])
            tag = f'{colour}{icon}{agent:<3}{RESET}'
        else:
            colour = RED if failed else ACCENT if src != 'sh' else ''
            tag = f'{colour}{ICONS[src]}{src:<3}{RESET}'
        loc = ghmode.short(key.split('#')[0]) if src == 'gh' else place(src, cwd)
        right = f'{DIM}{loc[:14]:>14} {age(ts, now):>3}{RESET}'
        body = fit(text, max(10, width - cells(tag) - cells(right) - 2))
        w(f'{src}\t{key}\t{cwd}\t{meta}\t{tag} {body} {right}\n')


def shell_command(hid):
    db = sqlite3.connect(f'file:{ATUIN_DB}?mode=ro', uri=True)
    row = db.execute('select command from history where id = ?', (hid,)).fetchone()
    db.close()
    return row[0] if row else ''


def fmt_dur(ns):
    s = int(ns) / 1e9
    if s < 1:
        return f'{s * 1000:.0f}ms'
    if s < 60:
        return f'{s:.1f}s'
    m, s = divmod(int(s), 60)
    h, m = divmod(m, 60)
    return f'{h}h{m}m' if h else f'{m}m{s}s'


def cmd_preview(src, key, cwd, meta):
    if src == 'gh':
        if key:
            ghmode.preview(key, meta, int(os.environ.get('FZF_PREVIEW_COLUMNS') or 60) - 1)
        return
    if src == 'sh':
        ex, dur, host, n = meta.split('|')
        db = sqlite3.connect(f'file:{ATUIN_DB}?mode=ro', uri=True)
        last = db.execute('select max(timestamp) from history where id = ?', (key,)).fetchone()[0]
        db.close()
        exs = f'{RED}{ex}{RESET}' if int(ex) > 0 else ex
        print(shell_command(key))
        print()
        fields = (('dir', tilde(cwd), cwd != 'unknown'), ('exit', exs, int(ex) >= 0),
                  ('took', fmt_dur(dur) if int(dur) > 0 else '', int(dur) > 0),
                  ('when', time.strftime('%Y-%m-%d %H:%M', time.localtime(last / 1e9)), True),
                  ('host', host, True), ('runs', n, True))
        for k, v, known in fields:
            if known:
                print(f'{DIM}{k:<5}{RESET} {v}')
        return
    m, rows = read_session(key)
    if src == 'ses':
        session_preview(key, m, rows)
        return
    parts = meta.split('|')
    idx = int(parts[1])
    agent = m.get('agent', 'cc')
    sid = m.get('sid', key)
    print(f'{ACCENT}{BOLD}{m["title"] or "untitled"}{RESET}')
    ts = float(rows[idx][0]) if rows else 0
    ago = age(ts, time.time())
    print(f'{DIM}{AGENT_NAMES.get(agent, agent)} · {tilde(m["cwd"])} · {sid[:8]} · {ago if ago == "now" else ago + " ago"}{RESET}\n')
    lo, hi = max(0, idx - 3), min(len(rows), idx + 5)
    for i in range(lo, hi):
        _, k, text = rows[i]
        bar, weight = (f'{ACCENT}▌{RESET}', BOLD) if i == idx else (' ', '')
        if k == 'bash':
            body = f'{DIM}${RESET} {GREEN}{weight}{text}'
        else:
            text = re.sub(r'\*\*(.+?)\*\*', lambda b: f'{BOLD}{b.group(1)}{RESET}{weight}', text)
            body = weight + ghmode.styled([text])[0].replace(RESET, RESET + weight)
        print(f'{bar}{SPEAKERS.get(k, BLUE)}{k:<6}{RESET} {body}{RESET}\n')


def session_preview(key, m, rows):
    first, last = float(rows[0][0]), max(float(r[0]) for r in rows)
    fmt = lambda t: time.strftime('%Y-%m-%d %H:%M', time.localtime(t))
    agent = m.get('agent', 'cc')
    sid = m.get('sid', key)
    prompts = [r[2] for r in rows if r[1] == 'you']
    title = m['title'] or (prompts[0] if prompts else 'untitled')
    print(f'{ACCENT}{BOLD}{title}{RESET}')
    print(f'{DIM}{AGENT_NAMES.get(agent, agent)} · {tilde(m["cwd"])}{RESET}\n')
    for k, v in (('start', fmt(first)), ('last', fmt(last)), ('id', sid)):
        print(f'{DIM}{k:<5}{RESET} {v}')
    turns = [r for r in rows if r[1] != 'title']
    if turns:
        print()
        for _, k, text in turns[-6:]:
            if k == 'bash':
                body = f'{DIM}${RESET} {GREEN}{text}'
            else:
                text = re.sub(r'\*\*(.+?)\*\*', lambda b: f'{BOLD}{b.group(1)}{RESET}', text)
                body = ghmode.styled([text])[0]
            print(f' {SPEAKERS.get(k, BLUE)}{k:<6}{RESET} {body}{RESET}\n')


def preview_window(mode):
    return f'right,{PREVIEW_PCT}%,wrap,border-left' if has_preview(mode) else 'hidden'


def prompt_for(mode, here, ses_view='sessions'):
    label = 'ses·msg' if mode == 'ses' and ses_view == 'messages' else mode
    return f'{label}{" ⌂" if here and mode != "gh" else ""} ❯ '


def footer_for(mode, ses_view='sessions'):
    if mode == 'ses':
        return FOOTERS.get(f'ses:{ses_view}', FOOTER)
    return FOOTERS.get(mode, FOOTER)


def header_lines(mode):
    return 3 if mode == 'gh' else 0


def header_for(mode, ses_view='sessions'):
    parts = []
    for m in MODES:
        lbl = f'{ICONS["msg"]}ses·msg' if m == 'ses' and ses_view == 'messages' else f'{ICONS[m]}{m}'
        parts.append(f'{ACCENT}{BOLD}{lbl}{RESET}' if m == mode else f'{DIM}{lbl}{RESET}')
    return '  '.join(parts)


def parse_prompt(prompt):
    if prompt.startswith(CONFIRM):
        prompt = load_pending().get('prompt', '')
    words = prompt.split()
    w0 = words[0] if words else 'all'
    if w0 == 'ses·msg':
        return 'ses', '⌂' in prompt, 'messages'
    return (w0 if w0 in MODES else 'all'), '⌂' in prompt, 'sessions'


def load_state():
    try:
        with open(STATE, encoding='utf-8') as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        st = {}
    mode = st.get('mode', 'all')
    ses_view = st.get('ses_view', 'sessions')
    if mode == 'cc':
        mode, ses_view = 'ses', 'messages'
    elif mode not in MODES:
        mode = 'all'
    return {'query': st.get('query', ''), 'mode': mode, 'ses_view': ses_view,
            'here': bool(st.get('here')), 'pos': int(st.get('pos') or 1)}


def cmd_remember(query):
    if os.environ.get('FZF_PROMPT', '').startswith(CONFIRM):
        query = load_pending().get('query', '')
        clear_pending()
    mode, here, ses_view = parse_prompt(os.environ.get('FZF_PROMPT', ''))
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump({'query': query, 'mode': mode, 'ses_view': ses_view, 'here': here, 'pos': os.environ.get('FZF_POS', '1')}, fh)
    os.replace(tmp, STATE)


def list_command(py, me, mode, here, cwd, ses_view='sessions'):
    extra = ' --msg' if mode == 'ses' and ses_view == 'messages' else ''
    return f'{py} {me} list {mode}{extra}' + (f' --dir {quote(cwd)}' if here and cwd else '')


GH_ACTIONS = {'here': 'repo', 'sh': 'sort', 'kind': 'kind', 'flip': 'flip', 'closed': 'closed'}


def cmd_transform(action):
    mode, here, ses_view = parse_prompt(os.environ.get('FZF_PROMPT', 'all ❯ '))
    if mode == 'gh' and action in GH_ACTIONS:
        ghmode.cycle(ghmode.load_state(), GH_ACTIONS[action])
    elif mode == 'ses' and action == 'kind':
        ses_view = 'messages' if ses_view == 'sessions' else 'sessions'
    elif action in ('kind', 'flip', 'closed'):
        return
    elif action == 'refresh':
        if mode not in ('gh', 'all') or load_pending():
            return
    elif action == 'reload':
        if load_pending():
            return
    elif action in ('next', 'prev'):
        mode = MODES[(MODES.index(mode) + (1 if action == 'next' else -1)) % len(MODES)]
    elif action in MODES and action != 'all':
        mode = 'all' if mode == action else action
    elif action == 'here':
        here = not here
    cmd = list_command(sys.executable, os.path.abspath(__file__), mode, here, os.environ.get('HS_CWD', ''), ses_view)
    me = f'{sys.executable} {os.path.abspath(__file__)}'
    keep = '' if action in ('refresh', 'reload') else '+first'
    sync = f'+bg-transform({me} ghsync force)' if action == 'reload' and mode in ('gh', 'all') else ''
    print(f'change-prompt({prompt_for(mode, here, ses_view)})+change-header({header_for(mode, ses_view)})'
          f'+change-footer({footer_for(mode, ses_view)})+change-header-lines({header_lines(mode)})'
          f'+change-preview-window({preview_window(mode)})+reload({cmd}){keep}{sync}')


def atuin(*args, check=True):
    env = dict(os.environ)
    env.setdefault('ATUIN_SESSION', 'histsearch')
    r = subprocess.run(['atuin', *args], env=env, capture_output=True, text=True, timeout=30)
    if check and r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else 'atuin failed')
    return r.stdout


def utc(ts):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))


def delete_shell(cmd):
    base = ['search', '--filter-mode', 'global', '--search-mode', 'prefix', '--include-duplicates']
    every = [m for m in atuin(*base, '--print0', '--format', '{command}', '--', cmd).split('\0') if m]
    if every and all(m == cmd for m in every):
        atuin(*base, '--delete', '--', cmd)
        return 0
    db = sqlite3.connect(f'file:{ATUIN_DB}?mode=ro', uri=True)
    stamps = [t / 1e9 for (t,) in db.execute('select timestamp from history where command = ? and deleted_at is null', (cmd,))]
    db.close()
    skipped = 0
    for ts in stamps:
        window = ['--after', utc(int(ts) - 1), '--before', utc(int(ts) + 2)]
        found = [m for m in atuin(*base, *window, '--print0', '--format', '{command}', '--', cmd).split('\0') if m]
        if found and all(m == cmd for m in found):
            atuin(*base, *window, '--delete', '--', cmd)
        else:
            skipped += 1
    return skipped


def delete_sessions(keys):
    for key in keys:
        try:
            meta, _ = read_session(key)
        except (OSError, ValueError):
            meta = {}
        agent = meta.get('agent', 'cc')
        sid = meta.get('sid', key)
        path = meta.get('path', '')
        if agent == 'cc':
            for p in glob.glob(os.path.join(PROJECTS, '*', sid + '.jsonl')):
                os.unlink(p)
            for p in glob.glob(os.path.join(PROJECTS, '*', sid)):
                if os.path.isdir(p):
                    shutil.rmtree(p)
        elif agent == 'cdx':
            if path and os.path.exists(path):
                os.unlink(path)
        elif agent == 'agy':
            brain_dir = os.path.join(AGY_BRAIN, sid)
            if os.path.isdir(brain_dir):
                shutil.rmtree(brain_dir)
        try:
            os.unlink(os.path.join(CACHE, key + '.tsv'))
        except FileNotFoundError:
            pass


def hide_message(sid, idx):
    _, rows = read_session(sid)
    hidden = load_hidden() | {row_id(sid, rows[idx])}
    os.makedirs(os.path.dirname(HIDDEN), exist_ok=True)
    with open(HIDDEN + '.tmp', 'w', encoding='utf-8') as fh:
        json.dump(sorted(hidden), fh)
    os.replace(HIDDEN + '.tmp', HIDDEN)


def load_pending():
    try:
        with open(PENDING, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def clear_pending():
    try:
        os.unlink(PENDING)
    except FileNotFoundError:
        pass


def plain(s):
    return re.sub(r'[()\[\]]', '', ANSI.sub('', s))


def delete_label(src, key, meta):
    if src == 'sh':
        return 'command ' + plain(shell_command(key))[:50]
    if src == 'msg':
        _, rows = read_session(key)
        return 'message ' + plain(rows[int(meta.split('|')[1])][2])[:50]
    keys = meta.split('|')[1].split(',')
    m, _ = read_session(key)
    n = f' {len(keys)} transcripts' if len(keys) > 1 else ''
    return f'session{n} ' + plain(m['title'] or m.get('sid', key)[:8])[:50]


def cmd_askdelete(src, key, meta, query):
    if src not in ('sh', 'msg', 'ses') or not key or os.environ.get('FZF_PROMPT', '').startswith(CONFIRM):
        return
    os.makedirs(os.path.dirname(PENDING), exist_ok=True)
    with open(PENDING, 'w', encoding='utf-8') as fh:
        json.dump({'prompt': os.environ.get('FZF_PROMPT', ''), 'query': query, 'src': src, 'key': key, 'meta': meta}, fh)
    print(f'rebind(change)+change-prompt({CONFIRM}{delete_label(src, key, meta)}? y/n ❯ )+change-query()')


def cmd_confirm(answer):
    if not answer:
        return
    p = load_pending()
    clear_pending()
    if not p:
        print('unbind(change)')
        return
    note = ''
    if answer.lower() == 'y':
        try:
            if p['src'] == 'sh':
                skipped = delete_shell(shell_command(p['key']))
                note = f'{skipped} occurrence(s) kept: other commands share their second' if skipped else ''
            elif p['src'] == 'msg':
                hide_message(p['key'], int(p['meta'].split('|')[1]))
            else:
                delete_sessions(p['meta'].split('|')[1].split(','))
        except (OSError, ValueError, IndexError, RuntimeError, subprocess.SubprocessError) as e:
            note = f'delete failed: {plain(str(e))[:80]}'
    mode, here, ses_view = parse_prompt(p['prompt'])
    cmd = list_command(sys.executable, os.path.abspath(__file__), mode, here, os.environ.get('HS_CWD', ''), ses_view)
    foot = f'+change-footer({note})' if note else ''
    print(f'unbind(change)+change-prompt({p["prompt"]}){foot}+reload({cmd})+change-query:{p["query"]}')


def fzf_ancestor():
    pid = os.getppid()
    while pid > 1:
        try:
            with open(f'/proc/{pid}/stat') as fh:
                stat = fh.read()
        except OSError:
            return 0
        if stat[stat.index('(') + 1:stat.rindex(')')] == 'fzf':
            return pid
        pid = int(stat[stat.rindex(')') + 2:].split()[1])
    return 0


def cmd_ghsync(how):
    if not ghmode.available():
        return
    fzf = fzf_ancestor()
    if how == 'wait':
        time.sleep(GH_POLL_S)
        if not fzf or not os.path.exists(f'/proc/{fzf}'):
            return
    me = f'{sys.executable} {os.path.abspath(__file__)}'
    try:
        changed = ghmode.sync(ghmode.load_state()['states'] == 'closed', force=how == 'force')
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        changed = False
    actions = [f'transform({me} transform refresh)'] if changed else []
    if how != 'force':
        actions.append(f'bg-transform({me} ghsync wait)')
    print('+'.join(actions))


def cmd_snap():
    to = os.environ.get('HS_KITTY') or os.environ.get('KITTY_LISTEN_ON', '')
    wid = os.environ.get('KITTY_WINDOW_ID', '')
    cmd = ['kitty', '@', *(['--to', to] if to else []), 'get-text', '--extent', 'screen',
           '--match', f'id:{wid}' if wid else 'state:focused']
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=2, stdin=subprocess.DEVNULL)
        text, err = (r.stdout, '') if r.returncode == 0 else ('', r.stderr)
    except (OSError, subprocess.SubprocessError) as e:
        text, err = '', str(e)
    if err:
        with open(BACKDROP + '.log', 'a') as fh:
            fh.write(f'{time.strftime("%F %T")} {cmd} {err.strip()}\n')
    with open(BACKDROP, 'w') as fh:
        fh.write(text)


def cmd_keys():
    import termios
    import tty
    mode, _, _ = parse_prompt(os.environ.get('FZF_PROMPT', 'all ❯ '))
    keys = KEYS['gh' if mode == 'gh' else ''] + COMMON_KEYS
    kw = max(cells(k) for k, _ in keys)
    body = [f'{ACCENT}{k}{RESET}{" " * (kw - cells(k))}   {d}' for k, d in keys]
    inner = max(cells(ANSI.sub('', l)) for l in body) + 4
    try:
        with open(BACKDROP) as fh:
            backdrop = fh.read().split('\n')
        os.unlink(BACKDROP)
    except OSError:
        backdrop = []
    fd = os.open('/dev/tty', os.O_RDWR)
    cols, rows = os.get_terminal_size(fd)
    title = f' {mode} keys '
    box = [f'{DIM}╭─{RESET}{ACCENT}{BOLD}{title}{RESET}{DIM}{"─" * (inner - 1 - cells(title))}╮{RESET}',
           f'{DIM}│{RESET}{" " * inner}{DIM}│{RESET}']
    box += [f'{DIM}│{RESET}  {l}{" " * (inner - 2 - cells(ANSI.sub('', l)))}{DIM}│{RESET}' for l in body]
    box += [f'{DIM}│{RESET}{" " * inner}{DIM}│{RESET}', f'{DIM}╰{"─" * inner}╯{RESET}']
    top, left = max(0, (rows - len(box)) // 2), max(0, (cols - inner - 2) // 2)
    out = '\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H' + DIM
    out += '\r\n'.join(fit(l.replace('\xa0', ' '), cols).rstrip() for l in backdrop[:rows]) + RESET
    out += ''.join(f'\x1b[{top + n + 1};{left + 1}H{l}' for n, l in enumerate(box))
    saved = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        os.write(fd, out.encode())
        os.read(fd, 32)
    finally:
        os.write(fd, b'\x1b[?25h\x1b[?1049l')
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        os.close(fd)


def cmd_enter(src, key, kind):
    if src == 'gh' and key:
        print(f'execute({sys.executable} {os.path.abspath(__file__)} view {quote(key)} {quote(kind)})')
    elif src != 'gh':
        print('accept')


def quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


def main(argv):
    cmd = argv[1] if len(argv) > 1 else 'list'
    if cmd == 'list':
        mode = argv[2] if len(argv) > 2 else 'all'
        cwd = argv[argv.index('--dir') + 1] if '--dir' in argv else None
        ses_view = 'messages' if '--msg' in argv else 'sessions'
        try:
            cmd_list(mode, cwd, ses_view)
        except BrokenPipeError:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    elif cmd == 'preview':
        cmd_preview(*argv[2:6])
    elif cmd == 'remember':
        cmd_remember(argv[2] if len(argv) > 2 else '')
    elif cmd == 'transform':
        cmd_transform(argv[2])
    elif cmd == 'askdelete':
        cmd_askdelete(*argv[2:6])
    elif cmd == 'confirm':
        cmd_confirm(argv[2] if len(argv) > 2 else '')
    elif cmd == 'ghsync':
        cmd_ghsync(argv[2] if len(argv) > 2 else '')
    elif cmd == 'keys':
        cmd_keys()
    elif cmd == 'snap':
        cmd_snap()
    elif cmd == 'enter':
        cmd_enter(*argv[2:5])
    elif cmd == 'view':
        ghmode.view(argv[2], argv[3])
    elif cmd == 'browse':
        if argv[2] == 'gh' and argv[3]:
            ghmode.browse(argv[3], argv[4])
    elif cmd == 'index':
        t = time.time()
        refresh_index()
        print(f'{len(glob.glob(os.path.join(CACHE, "*.tsv")))} sessions in {time.time() - t:.1f}s')


if __name__ == '__main__':
    main(sys.argv)
