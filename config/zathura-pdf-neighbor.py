#!/usr/bin/env python3
"""Open the next/previous PDF in the invoking Zathura window via D-Bus."""

import ast
import fcntl
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def run(*args):
    return subprocess.check_output(
        args, text=True, encoding='utf-8', stderr=subprocess.PIPE, timeout=10,
        env=dict(os.environ, LC_ALL='C.UTF-8'),
    ).strip()


def is_zathura(pid):
    try:
        return (Path('/proc') / str(pid) / 'comm').read_text().strip() == 'zathura'
    except OSError:
        return False


def invoking_pid():
    # This works when the helper is a direct or indirect child of Zathura.
    pid = os.getppid()
    while pid > 1:
        if is_zathura(pid):
            return pid
        try:
            status = (Path('/proc') / str(pid) / 'status').read_text()
            pid = int(re.search(r'^PPid:\s+(\d+)', status, re.MULTILINE).group(1))
        except (OSError, AttributeError):
            break
    # GLib can detach external commands. The shortcut still has keyboard focus
    # in its own window, whose X11 PID is in the same container namespace.
    for query in ('getwindowfocus', 'getactivewindow'):
        try:
            pid = int(run('xdotool', query, 'getwindowpid'))
            if is_zathura(pid):
                return pid
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    raise RuntimeError('Could not identify the Zathura window invoking the shortcut')


def call(bus, method, *args):
    return run('gdbus', 'call', '--session', '--dest', bus,
               '--object-path', '/org/pwmt/zathura', '--method', method, *args)


def natural_key(path):
    return [int(part) if part.isdigit() else part.casefold()
            for part in re.split(r'(\d+)', path.name)]


def filename_on_bus(bus):
    response = call(bus, 'org.freedesktop.DBus.Properties.Get',
                    'org.pwmt.zathura', 'filename')
    if not (response.startswith('(<') and response.endswith('>,)')):
        raise RuntimeError('Unexpected Zathura filename response: ' + response)
    return ast.literal_eval(response[2:-3])


def document_bus(filename):
    try:
        pid = invoking_pid()
        bus = 'org.pwmt.zathura.PID-{}'.format(pid)
        current = filename_on_bus(bus) if filename else None
        if not filename or current.split() == filename.split():
            return bus
    except (RuntimeError, subprocess.SubprocessError):
        if not filename:
            raise

    # Native Wayland windows have no X11 window ID. Match the path Zathura
    # passed with $FILE and avoid guessing if two windows show that same PDF.
    response = run('gdbus', 'call', '--session', '--dest', 'org.freedesktop.DBus',
                   '--object-path', '/org/freedesktop/DBus',
                   '--method', 'org.freedesktop.DBus.ListNames')
    names, = ast.literal_eval(response)
    matches = []
    for bus in names:
        if bus.startswith('org.pwmt.zathura.PID-'):
            try:
                if filename_on_bus(bus) == filename:
                    matches.append(bus)
            except subprocess.SubprocessError:
                continue
    if len(matches) != 1:
        raise RuntimeError('Could not identify a unique Zathura window for ' + filename)
    return matches[0]


def open_document(bus, target):
    # The viewer retains the last fit choice, or width after manual zoom.
    # INT_MIN asks for the page remembered by this window (page 1 if unseen).
    # Do not inject keys or reset adjust-open when moving between PDFs.
    if call(bus, 'org.pwmt.zathura.OpenDocument', str(target), '', 'int32 -2147483648') != '(true,)':
        raise RuntimeError('Zathura could not open ' + str(target))


def navigate(bus, delta):
    filename = filename_on_bus(bus)
    if not isinstance(filename, str) or not filename:
        return
    current = Path(filename).absolute()
    files = sorted((p for p in current.parent.iterdir()
                    if p.is_file() and p.suffix.casefold() == '.pdf'),
                   key=natural_key)
    if len(files) < 2:
        return
    try:
        index = files.index(current)
        target = files[(index + delta) % len(files)]
    except ValueError:
        target = files[0 if delta > 0 else -1]
    open_document(bus, target)


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ('next', 'previous'):
        raise ValueError('Usage: zathura-pdf-neighbor.py next|previous [current-pdf]')
    # Older Zathura splits expanded file paths at spaces; newer versions
    # pass the entire path. Read the exact path back from the selected viewer.
    filename = ' '.join(sys.argv[2:]) or None
    bus = document_bus(filename)
    delta = 1 if sys.argv[1] == 'next' else -1

    runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or Path.home() / '.cache')
    locks = runtime / 'workbox-zathura'
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (locks / (bus + '.lock')).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        navigate(bus, delta)
        # OpenDocument returns before rendering finishes. Drop key repeats
        # briefly so an older renderer is less likely to crash on close.
        if os.environ.get('WORKBOX_ZATHURA_RENDER_WAIT') != '1':
            time.sleep(0.75)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('PDF navigation: {}'.format(error), file=sys.stderr)
        sys.exit(1)
