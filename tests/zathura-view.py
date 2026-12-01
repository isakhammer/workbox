#!/usr/bin/env python3
"""Live X11 regression check. Run with a desktop and patched Zathura available.

    python3 tests/zathura-view.py /path/to/zathura

Requires cc, xdotool, gdbus and the PDF plugin. Creates temporary test PDFs,
briefly focuses its own window, then closes it and restores the previous focus.
"""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parents[1]
PROBE = r'''
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
struct allocation { int x, y, width, height; };
static void allocated(void *widget, struct allocation *a, void *data) {
    (void)widget; (void)data;
    fprintf(stderr, "WB_VIEW %d %d\n", a->width, a->height);
}
void *gtk_scrolled_window_new(void *h, void *v) {
    void *(*real)(void *, void *) = dlsym(RTLD_NEXT, "gtk_scrolled_window_new");
    unsigned long (*connect)(void *, const char *, void (*)(void), void *, void *, int)
        = dlsym(RTLD_NEXT, "g_signal_connect_data");
    void *widget = real(h, v);
    connect(widget, "size-allocate", (void (*)(void))allocated, NULL, NULL, 0);
    return widget;
}
void gtk_widget_set_size_request(void *widget, int width, int height) {
    void (*real)(void *, int, int) = dlsym(RTLD_NEXT, "gtk_widget_set_size_request");
    if (width > 0 && height > 0) fprintf(stderr, "WB_SIZE %d %d\n", width, height);
    real(widget, width, height);
}
'''


def run(*args, **kwargs):
    return subprocess.check_output(args, text=True, stderr=subprocess.PIPE,
                                   timeout=15, **kwargs).strip()


def pdf(path, width, height):
    stream = f'0 0 0 RG 4 w 4 4 {width-8} {height-8} re S\n'.encode()
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R 5 0 R 7 0 R 9 0 R] /Count 4 >>']
    for i in range(4):
        page_id = 3+2*i
        objects += [f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] /Contents {page_id+1} 0 R >>'.encode(),
                    f'<< /Length {len(stream)} >>\nstream\n'.encode()+stream+b'endstream']
    data = b'%PDF-1.4\n'
    offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f'{i} 0 obj\n'.encode()+obj+b'\nendobj\n'
    xref = len(data)
    data += f'xref\n0 {len(objects)+1}\n0000000000 65535 f \n'.encode()
    data += b''.join(f'{off:010d} 00000 n \n'.encode() for off in offsets[1:])
    data += f'trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()
    path.write_bytes(data)


def main():
    binary = sys.argv[1] if len(sys.argv) > 1 else 'zathura'
    try:
        previous = run('xdotool', 'getactivewindow')
    except subprocess.SubprocessError:
        previous = None
    with tempfile.TemporaryDirectory(prefix='workbox-view-') as name:
        root = Path(name)
        first = root/('1 '+('long document name '*8)+'.pdf')
        second = root/'2 second document.pdf'
        pdf(first, 600, 800)
        pdf(second, 450, 900)
        (root/'probe.c').write_text(PROBE)
        run('cc', '-shared', '-fPIC', '-o', str(root/'probe.so'), str(root/'probe.c'), '-ldl')
        env = dict(os.environ, GDK_BACKEND='x11', LD_PRELOAD=str(root/'probe.so'))
        logpath = root/'viewer.log'
        with logpath.open('w') as log:
            viewer = subprocess.Popen([binary, '--config-dir', str(REPO/'config'),
                                       '--data-dir', str(root/'data'), str(first)],
                                      env=env, stdout=log, stderr=log)
            try:
                for _ in range(60):
                    try:
                        # Container PIDs can match unrelated windows on the host.
                        window = run('xdotool', 'search', '--onlyvisible',
                                     '--name', str(root)).splitlines()[0]
                        break
                    except (subprocess.SubprocessError, IndexError):
                        if viewer.poll() is not None:
                            raise RuntimeError(logpath.read_text())
                        time.sleep(.1)
                else:
                    raise RuntimeError('Test window did not open')

                def dimensions(tag):
                    matches = re.findall(r'^'+tag+r' (\d+) (\d+)$', logpath.read_text(), re.M)
                    assert matches, (tag, logpath.read_text())
                    return tuple(map(int, matches[-1]))

                def key(value):
                    run('xdotool', 'windowactivate', '--sync', window)
                    run('xdotool', 'windowfocus', '--sync', window)
                    assert run('xdotool', 'getwindowfocus') == window
                    run('xdotool', 'key', '--clearmodifiers', value)
                    time.sleep(.25)

                def fitted(mode):
                    width, height = dimensions('WB_SIZE')
                    vw, vh = dimensions('WB_VIEW')
                    if mode == 'width':
                        assert abs(width-vw) <= 2, (mode, (width, height), (vw, vh))
                    else:
                        assert width <= vw+2 and height <= vh+2, (mode, (width, height), (vw, vh))
                        assert min(abs(width-vw), abs(height-vh)) <= 2

                bus = 'org.pwmt.zathura.PID-'+str(viewer.pid)

                def navigate(direction, target):
                    # Test the actual key bindings and helper's inherited environment.
                    key('Page_Down' if direction == 'next' else 'Page_Up')
                    for _ in range(50):
                        filename = run('gdbus', 'call', '--session', '--dest', bus,
                                       '--object-path', '/org/pwmt/zathura', '--method',
                                       'org.freedesktop.DBus.Properties.Get', 'org.pwmt.zathura', 'filename')
                        if str(target) in filename:
                            # The helper drops repeats while its short navigation lock is held.
                            time.sleep(.8)
                            return
                        time.sleep(.1)
                    raise AssertionError('Navigation did not open '+str(target))

                run('xdotool', 'windowsize', '--sync', window, '800', '600')
                time.sleep(.4)
                fitted('width')  # Default for a new window.
                # Zoom and wide layouts must not become the window's minimum width.
                run('xdotool', 'windowsize', '--sync', window, '1600', '700')
                for _ in range(5):
                    key('K')
                key('D')
                run('xdotool', 'windowsize', '--sync', window, '640', '480')
                time.sleep(.4)
                geometry = run('xdotool', 'getwindowgeometry', '--shell', window)
                assert re.search(r'^WIDTH=640$', geometry, re.M), geometry
                key('s')
                key('D')
                key('s')
                fitted('width')
                for cycle in range(6):
                    for shortcut, mode in [('a', 'page'), ('s', 'width'),
                                           ('ctrl+a', 'page'), ('ctrl+s', 'width')]:
                        key(shortcut)
                        fitted(mode)
                    before = dimensions('WB_SIZE')[0]
                    key('J')
                    assert dimensions('WB_SIZE')[0] < before
                    key('K')
                    assert abs(dimensions('WB_SIZE')[0]-before) <= 2
                    key('F11')
                for shortcut, mode in [('a', 'page'), ('s', 'width'), ('a', 'page')]:
                    key(shortcut)
                    navigate('next', second)
                    fitted(mode)
                    navigate('previous', first)  # Revisited PDF has cached zoom.
                    fitted(mode)
                key('F11')
                navigate('next', second)
                fitted('page')
                navigate('previous', first)
                fitted('page')
                key('F11')
                key('J')
                manual = dimensions('WB_SIZE')
                key('r')
                assert dimensions('WB_SIZE') == manual, 'Reload changed manual zoom'
                navigate('next', second)
                fitted('width')
                navigate('previous', first)
                fitted('width')
                def page():
                    response = run('gdbus', 'call', '--session', '--dest', bus,
                                   '--object-path', '/org/pwmt/zathura', '--method',
                                   'org.freedesktop.DBus.Properties.Get', 'org.pwmt.zathura', 'pagenumber')
                    return int(re.search(r'uint32 (\d+)', response).group(1))

                def goto(number):
                    run('gdbus', 'call', '--session', '--dest', bus,
                        '--object-path', '/org/pwmt/zathura', '--method',
                        'org.pwmt.zathura.GotoPage', str(number))
                    time.sleep(.3)
                    assert page() == number

                goto(2)
                navigate('next', second)
                goto(1)
                navigate('previous', first)
                assert page() == 2, 'First PDF lost its remembered page'
                navigate('next', second)
                assert page() == 1, 'Second PDF lost its remembered page'
                # Keep the same disk history, but start a new viewer process.
                viewer.terminate()
                viewer.wait(timeout=10)
                viewer = subprocess.Popen([binary, '--config-dir', str(REPO/'config'),
                                           '--data-dir', str(root/'data'), str(second)],
                                          env=env, stdout=log, stderr=log)
                bus = 'org.pwmt.zathura.PID-'+str(viewer.pid)
                for _ in range(60):
                    try:
                        actual = page()
                        break
                    except subprocess.SubprocessError:
                        time.sleep(.1)
                else:
                    raise AssertionError('Restarted viewer did not open')
                assert actual == 0, 'Window page memory survived closing the viewer'
                print('PASS: fitting, widening/shrinking, J/K across 6 fullscreen transitions, Page Up/Down with long filenames and spaces, manual-zoom fallback, reload, page memory, and reset on close')
            finally:
                viewer.terminate()
                viewer.wait(timeout=10)
                if previous:
                    try:
                        run('xdotool', 'windowactivate', previous)
                    except subprocess.SubprocessError:
                        pass


if __name__ == '__main__':
    main()
