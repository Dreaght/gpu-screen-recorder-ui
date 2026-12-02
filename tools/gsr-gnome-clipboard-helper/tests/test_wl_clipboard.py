#!/usr/bin/env python3
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
import json
import base64

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib


@contextmanager
def nested_gnome_session():
    xdg_config_home = tempfile.mkdtemp(prefix="gsr-wl-test-")
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    existing_sockets = {
        name for name in os.listdir(runtime_dir)
        if name.startswith("wayland-") and not name.endswith(".lock")
    }

    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = xdg_config_home

    shell_proc = subprocess.Popen(
        ["gnome-shell", "--headless", "--virtual-monitor", "1280x720", "--unsafe-mode"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                bus.call_sync(
                    "org.gnome.Shell",
                    "/org/gnome/Shell",
                    "org.gnome.Shell.Extensions",
                    "ListExtensions",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    500,
                    None,
                )
                break
            except GLib.Error:
                time.sleep(0.1)
        else:
            raise TimeoutError("Timed out waiting for gnome-shell")

        new_sockets = {
                          name for name in os.listdir(runtime_dir)
                          if name.startswith("wayland-") and not name.endswith(".lock")
                      } - existing_sockets
        assert new_sockets, "No nested wayland socket created"

        nested_env = env.copy()
        nested_env["WAYLAND_DISPLAY"] = sorted(new_sockets).pop()
        nested_env.pop("DISPLAY", None)
        yield nested_env
    finally:
        shell_proc.terminate()
        try:
            shell_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            shell_proc.kill()
            shell_proc.wait()
        shutil.rmtree(xdg_config_home, ignore_errors=True)


def test_wl_clipboard_cli(nested_env: dict[str, str]):
    print(f"[1] Testing wl-copy / wl-paste on WAYLAND_DISPLAY={nested_env.get('WAYLAND_DISPLAY')}...")
    copy_proc = subprocess.Popen(
        ["wl-copy", "--type", "text/plain"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=nested_env,
    )
    _, copy_err = copy_proc.communicate(b"hello-nested-gnome", timeout=2.0)
    if copy_proc.returncode != 0:
        print(f"  wl-copy failed (rc={copy_proc.returncode}): {copy_err.decode().strip()}")
        return False

    paste_res = subprocess.run(
        ["wl-paste", "--no-newline", "--type", "text/plain"],
        env=nested_env,
        capture_output=True,
        timeout=2.0,
    )
    if paste_res.returncode != 0 or paste_res.stdout != b"hello-nested-gnome":
        print(f"  wl-paste failed (rc={paste_res.returncode}): {paste_res.stderr.decode().strip()}")
        return False

    print("  PASS: wl-copy / wl-paste works!")
    return True


def test_gtk4_clipboard_reader(nested_env: dict[str, str]):
    print(f"[2] Testing GTK4 Gdk.Clipboard reader on WAYLAND_DISPLAY={nested_env.get('WAYLAND_DISPLAY')}...")
    # Run in a clean subprocess so Gdk initializes against nested_env['WAYLAND_DISPLAY']
    worker_code = """
import gi, sys
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib

app = Gtk.Application(application_id="com.test.ClipboardProbe")
result = {"ok": False, "err": "timeout"}

def on_activate(app):
    win = Gtk.ApplicationWindow(application=app)
    win.set_default_size(1, 1)
    win.present()

    def try_clipboard():
        cb = Gdk.Display.get_default().get_clipboard()
        cb.set("hello-gtk4-nested")
        def on_read(source, res):
            try:
                text = source.read_text_finish(res)
                result["ok"] = (text == "hello-gtk4-nested")
                result["err"] = f"got {text!r}"
            except Exception as e:
                result["err"] = str(e)
            app.quit()
        cb.read_text_async(None, on_read)
        return False

    GLib.timeout_add(200, try_clipboard)

app.connect("activate", on_activate)
app.run(None)
if not result["ok"]:
    print(result["err"], file=sys.stderr)
    sys.exit(1)
"""
    res = subprocess.run([sys.executable, "-c", worker_code], env=nested_env, capture_output=True, text=True, timeout=5.0)
    if res.returncode != 0:
        print(f"  GTK4 Gdk.Clipboard failed: {res.stderr.strip()}")
        return False
    print("  PASS: GTK4 Gdk.Clipboard works!")
    return True


# Add to test_wl_clipboard.py to test cross-process clipboard reading:
def test_gtk4_cross_process_clipboard(nested_env: dict[str, str]):
    print("[3] Testing cross-process GTK4 Gdk.Clipboard (Sender -> Reader)...")
    sender_code = """
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib

app = Gtk.Application(application_id="com.test.Sender")
def on_activate(app):
    win = Gtk.ApplicationWindow(application=app)
    win.present()
    Gdk.Display.get_default().get_clipboard().set("cross-process-ok")
    GLib.timeout_add(3000, app.quit)
app.connect("activate", on_activate)
app.run(None)
"""
    reader_code = """
import sys, gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib

app = Gtk.Application(application_id="com.test.Reader")
ok = [False]
def on_activate(app):
    win = Gtk.ApplicationWindow(application=app)
    win.present()
    def try_read():
        cb = Gdk.Display.get_default().get_clipboard()
        def on_res(src, res):
            try:
                ok[0] = (src.read_text_finish(res) == "cross-process-ok")
            except Exception as e:
                print(e, file=sys.stderr)
            app.quit()
        cb.read_text_async(None, on_res)
        return False
    GLib.timeout_add(300, try_read)
app.connect("activate", on_activate)
app.run(None)
sys.exit(0 if ok[0] else 1)
"""
    sender = subprocess.Popen([sys.executable, "-c", sender_code], env=nested_env)
    try:
        time.sleep(0.4)
        res = subprocess.run([sys.executable, "-c", reader_code], env=nested_env, capture_output=True, text=True, timeout=5.0)
        if res.returncode != 0:
            print(f"  Cross-process GTK4 failed: {res.stderr.strip()}")
            return False
        print("  PASS: Cross-process GTK4 Gdk.Clipboard works!")
        return True
    finally:
        sender.terminate()
        sender.wait()


def eval_gnome_shell(bus: Gio.DBusConnection, js: str):
    ok, res = bus.call_sync(
        "org.gnome.Shell",
        "/org/gnome/Shell",
        "org.gnome.Shell",
        "Eval",
        GLib.Variant("(s)", (js,)),
        GLib.VariantType("(bs)"),
        Gio.DBusCallFlags.NONE,
        2000,
        None,
    ).unpack()
    assert ok, f"GNOME Shell Eval failed: {res}"
    return json.loads(res) if res else None


def test_gnome_shell_clipboard_observer(nested_env: dict[str, str]):
    print("[3] Testing independent D-Bus St.Clipboard observer (via --unsafe-mode)...")
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    # Set binary bytes on St.Clipboard and trigger async get_content into globalThis.__gsrClipB64
    eval_gnome_shell(bus, """
        const St = imports.gi.St;
        const GLib = imports.gi.GLib;
        globalThis.__gsrClipB64 = null;
        const sample = GLib.Bytes.new(new Uint8Array([137, 80, 78, 71]));
        St.Clipboard.get_default().set_content(St.ClipboardType.CLIPBOARD, 'image/png', sample);
        St.Clipboard.get_default().get_content(St.ClipboardType.CLIPBOARD, 'image/png', (_cb, out) => {
            globalThis.__gsrClipB64 = out ? GLib.base64_encode(out.toArray()) : '';
        });
        'started';
    """)

    deadline = time.monotonic() + 2.0
    b64_data = None
    while time.monotonic() < deadline:
        b64_data = eval_gnome_shell(bus, "globalThis.__gsrClipB64;")
        if b64_data is not None:
            break
        time.sleep(0.05)

    assert b64_data and base64.b64decode(b64_data) == b"\x89PNG", f"Unexpected clipboard data: {b64_data!r}"
    print("  PASS: Independent GNOME Shell St.Clipboard observer works!")
    return True


def main():
    if os.environ.get("GSR_IN_DBUS_SESSION") != "1":
        env = os.environ.copy()
        env.update({"GSR_IN_DBUS_SESSION": "1"})
        os.execvpe("dbus-run-session", ["dbus-run-session", sys.executable, os.path.abspath(__file__)], env)

    with nested_gnome_session() as nested_env:
        assert test_gnome_shell_clipboard_observer(nested_env), "GNOME Shell clipboard observer failed"


if __name__ == "__main__":
    main()
