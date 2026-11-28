#!/usr/bin/env python3
# fmt: off

# adslib: opens and manages the local Web library, the read-only localhost service of library_web over the personal literature library.
#   adslib [open]            : reuse the library's running service or start one in the background, then open it in the browser
#   adslib start             : the same without the browser
#   adslib status            : the library's managed service; exit code 3 when none runs
#   adslib stop, restart     : stop the service with its private token; restart then starts a new one in the background
#   adslib serve             : serve in the foreground until Ctrl+C or adslib stop; start runs it as a detached child
#   python adslib.py install : write the adslib launcher into ~/.local/bin (or --bin-dir) and add that directory to the user PATH
# Each service leaves a record with its port and stop token in the runtime directory (NASA_ADS_RUNTIME_DIR or the user state directory),
# and a background service also its log; stop removes both, every lookup removes those of a service whose port refuses connections
# or answers as another program, and the log of a failed start stays for reading. A lock file per library there keeps start, stop, and restart from overlapping.
# Run: adslib [command] [--library-dir DIR] [--port PORT] [--no-open]; python adslib.py install [--bin-dir DIR] [--no-path].

import argparse, contextlib, errno, hashlib, json, os, secrets, shlex, shutil, sqlite3, subprocess, sys, time, webbrowser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
if os.name == "nt":
    import ctypes, msvcrt, winreg
else:
    import fcntl

import ads_api, fulltext, library_web, literature_db

MARKER     = "NASA ADS managed adslib launcher"  # tag near the start of every launcher file that install owns
PATH_START = "# >>> NASA ADS adslib PATH >>>"    # first line of the PATH block in a shell profile
PATH_END   = "# <<< NASA ADS adslib PATH <<<"    # last line of the PATH block

LOCK_WAIT          = 25           # seconds to wait for another service operation on the same library
START_WAIT         = 15           # seconds for a background service to report ready
STOP_WAIT          = 10           # seconds for a stopped service to go away
PROBE_TIMEOUT      = 3            # seconds per request to a local service
POLL_INTERVAL      = 0.1          # seconds between checks while waiting
MAX_RESPONSE_BYTES = 1024 * 1024  # largest local service response read
MARKER_SCAN_CHARS  = 256          # MARKER sits within this many leading characters of a launcher file


# Exclusive lock per library, a file in runtime, around one service operation, so that concurrent start, stop, and restart calls run one after another
# ValueError when the lock stays taken for LOCK_WAIT seconds
@contextlib.contextmanager
def service_lock(library_dir, runtime):

    key = hashlib.sha256(os.path.normcase(str(library_dir)).encode()).hexdigest()
    with (runtime / f"{key}.lock").open("ab") as stream:
        # The lock is on the first byte of the file, which stays empty: Windows locks bytes past the end of a file, and a write into
        # a byte that another process has locked fails
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            stream.seek(0)
            try:
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline: raise ValueError("Another service operation is in progress; retry shortly.") from None
                time.sleep(POLL_INTERVAL)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


# JSON answer of a route of the local service on port, requested directly: no proxy, no redirect, PROBE_TIMEOUT seconds
# With a token, a POST that carries it as the bearer credential
def service_request(port, route, token=None):

    request = Request(f"http://127.0.0.1:{port}{route}")
    if token:
        request.method = "POST"
        request.add_header("Authorization", f"Bearer {token}")
        request.data = b""
    with build_opener(ProxyHandler({}), ads_api.RejectRedirectHandler()).open(request, timeout=PROBE_TIMEOUT) as response:
        return json.loads(response.read(MAX_RESPONSE_BYTES))


# Service records of library_dir in runtime whose service still answers as the same instance
# A service that is gone, its port refusing connections or answering as another program, has its record and log removed;
# a probe that times out or fails otherwise keeps them, and a record that does not parse, such as one being written, or names another library is skipped
def managed_services(library_dir, runtime):

    results = []
    for path in runtime.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if Path(record["library_dir"]) != library_dir: continue
            port, instance = record["port"], record["instance"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        try:
            alive = type(port) is int and 1 <= port <= 65535 and service_request(port, "/api/service").get("instance") == instance
        except (HTTPError, ValueError, AttributeError):
            alive = False  # the port answers as another program
        except URLError as exc:
            if not isinstance(exc.reason, ConnectionRefusedError): continue  # a connection timeout leaves it open whether the service runs
            alive = False  # nothing listens on the port
        except OSError:
            continue  # a read timeout or a reset connection leaves it open whether the service runs
        if alive:
            results.append(record)
        else:
            # Windows refuses to delete the log while the process of a service that is still exiting holds it open; a later lookup removes both
            with contextlib.suppress(PermissionError):
                (runtime / f"{instance}.log").unlink(missing_ok=True)
                path.unlink(missing_ok=True)

    return results


# The managed service of library_dir whose actual, or else requested, port is port; None when no service matches
# Without a port: the only running service; among several, the one on or started for library_web.DEFAULT_PORT, otherwise ValueError asks for --port
def find_service(library_dir, port, runtime):

    records = managed_services(library_dir, runtime)
    if port is None:
        if len(records) <= 1: return records[0] if records else None
        port = library_web.DEFAULT_PORT
        if not any(library_web.DEFAULT_PORT in (record["port"], record["requested_port"]) for record in records):
            raise ValueError("Several services serve this library; choose one with --port: " + ", ".join(str(record["port"]) for record in records))
    exact      = [record for record in records if record["port"] == port]
    candidates = exact or [record for record in records if record["requested_port"] == port]
    if len(candidates) > 1: raise ValueError("Multiple services match; choose an actual --port: " + ", ".join(str(record["port"]) for record in candidates))

    return candidates[0] if candidates else None


# Open url in a new browser tab; when no browser opens, print the address to copy
def open_browser(url, stdout):

    if not webbrowser.open(url, new=2):
        stdout.write(f"Open this address in your browser: {url}\n")
        stdout.flush()


# Replace path with content through fulltext.atomic_write_bytes; a replaced file keeps its permission bits, a new one gets 0o644
#   executable : also set the execute bits, on an unchanged file too
# An unchanged file is not rewritten; ValueError for a symlink, which the rename would replace with a regular file
def atomic_write(path, content, *, executable=False):

    if path.is_symlink(): raise ValueError(f"Choose a regular file for the launcher or PATH configuration: {path}")
    data = content.encode("utf-8")
    mode = path.stat().st_mode if path.exists() else 0o644
    if not (path.exists() and path.read_bytes() == data): fulltext.atomic_write_bytes(path, data)
    path.chmod(mode | (0o111 if executable else 0))


# Report the serving port to the start_background that chose instance: {instance}.ready in runtime, holding {"port": port}
# start_background removes the file as soon as it has read it, so nothing touches the file after the rename that completes it
def write_ready_file(runtime, instance, port):

    fulltext.write_json_file(runtime / f"{instance}.ready", {"port": port})


# Stop a managed service with its private token, wait until it no longer answers as that instance, and remove its log from runtime
# ValueError when the instance changed before the stop, or the service still runs after STOP_WAIT seconds
def stop_service(record, runtime, stdout):

    # Recheck the instance immediately before sending its private capability
    if service_request(record["port"], "/api/service").get("instance") != record["instance"]: raise ValueError("The service instance changed. Run adslib status again.")
    service_request(record["port"], "/api/service/stop", record["token"])
    deadline = time.monotonic() + STOP_WAIT
    while time.monotonic() < deadline:
        try:
            if service_request(record["port"], "/api/service").get("instance") != record["instance"]: break
        except (OSError, ValueError):
            break  # the port no longer answers
        time.sleep(POLL_INTERVAL)
    else:
        raise ValueError("Shutdown is still pending. Run adslib status again.")

    # Remove the log of a background service; Windows refuses until the exiting service process closes it
    while time.monotonic() < deadline:
        try:
            (runtime / f"{record['instance']}.log").unlink(missing_ok=True)
            break
        except PermissionError:
            time.sleep(POLL_INTERVAL)
    else:
        raise ValueError("Shutdown is still pending. Run adslib status again.")
    stdout.write(f"Stopped library service on port {record['port']}.\n")


# Register a bound library server in runtime and serve it in the foreground until Ctrl+C or adslib stop, then remove its record
#   port     : the requested port, which the record keeps beside the bound one
#   instance : instance id that start_background chose for its serving child, None in a terminal
#   return   : 0
def launch(server, library_dir, port, runtime, *, instance, stdout):

    stdout.write(f"NASA ADS library: http://127.0.0.1:{server.server_port}\nLibrary: {library_dir}\n")

    # 1. Register: a private record with the stop token, then the ready file that start_background waits for
    server.control_token    = secrets.token_hex(32)
    server.control_instance = instance or secrets.token_hex(16)
    record_path             = runtime / f"{server.control_instance}.json"
    record                  = {
        "instance"       : server.control_instance,
        "token"          : server.control_token,
        "port"           : server.server_port,
        "requested_port" : port,
        "pid"            : os.getpid(),
        "library_dir"    : str(library_dir),
        "version"        : literature_db.VERSION,
    }
    # Created readable only by the user, since the record holds the stop token
    with open(os.open(record_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
        json.dump(record, stream)
    if instance: write_ready_file(runtime, instance, server.server_port)

    # 2. Serve until Ctrl+C or an authenticated stop request, then remove the record
    stdout.write("Keep this terminal open. Press Ctrl+C or use adslib stop to stop the library service.\n")
    stdout.flush()
    try:
        # The socket is already bound; serving stays on the interruptible main thread
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        record_path.unlink(missing_ok=True)

    return 0


# Start the library service as a detached serve child in environ and wait up to START_WAIT seconds for the port of its ready file
#   browser : open the library once it is ready
#   return  : 0; ValueError, after stopping the child, when it never gets ready; its log then stays in runtime for reading
def start_background(library_dir, port, runtime, environ, *, browser, stdout):

    # The instance id of the child names its record, its ready file, and its log
    instance = secrets.token_hex(16)
    ready    = runtime / f"{instance}.ready"
    log      = runtime / f"{instance}.log"
    command  = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "--library-dir", str(library_dir), "--port", str(port), "--instance", instance, "serve"]
    options  = {"creationflags": subprocess.DETACHED_PROCESS} if os.name == "nt" else {"start_new_session": True}
    with log.open("wb") as stream:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, env=environ, **options)
    try:
        deadline = time.monotonic() + START_WAIT
        while time.monotonic() < deadline:
            if ready.exists():
                actual = json.loads(ready.read_text(encoding="utf-8"))["port"]
                url    = f"http://127.0.0.1:{actual}"
                stdout.write(f"NASA ADS library: {url}\nLibrary: {library_dir}\nLog: {log}\n")
                stdout.write(f'Stop with: adslib stop --port {actual} --library-dir "{library_dir}"\n')
                if browser: open_browser(url, stdout)
                return 0
            if process.poll() is not None: break
            time.sleep(POLL_INTERVAL)
        if process.poll() is None:
            process.terminate()  # only the child that this invocation started
            process.wait(timeout=5)
        raise ValueError(f"Service startup failed. Read the log: {log}")
    finally:
        ready.unlink(missing_ok=True)


# Whether directory is an entry of a PATH value; entries may be quoted or hold environment variables, and Windows compares them without case
def path_contains(path_value, directory, *, windows):

    expected = str(directory.resolve())
    if windows: expected = expected.casefold()
    for item in path_value.split(";" if windows else os.pathsep):
        if not item.strip(): continue
        candidate = str(Path(os.path.expandvars(item.strip().strip('"'))).expanduser().resolve())
        if (candidate.casefold() if windows else candidate) == expected: return True

    return False


# Append directory to the user PATH in the Windows registry unless it is there; return whether the value changed
# The value keeps its registry type, so %VARIABLES% in a REG_EXPAND_SZ value still expand
def windows_user_path(directory):

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            current, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current, kind = "", winreg.REG_EXPAND_SZ
        if path_contains(current, directory, windows=True): return False
        updated = current + ("" if not current or current.endswith(";") else ";") + str(directory)
        winreg.SetValueEx(key, "Path", 0, kind, updated)
    # Broadcast WM_SETTINGCHANGE (0x001A) to all top-level windows (HWND_BROADCAST, 0xFFFF), skipping hung ones (SMTO_ABORTIFHUNG, 0x0002)
    # and waiting at most 2000 ms per window, so future terminals see the new PATH; current shells keep their environment
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, ctypes.c_wchar_p("Environment"), 0x0002, 2000, None)

    return True


# Add directory to PATH through a marked block in the startup profiles of the user's shell (bash, zsh, sh, dash, ksh)
#   environ : supplies HOME, SHELL, ZDOTDIR, and PATH
#   return  : the changed profiles, empty when PATH already holds directory
# A present block is rewritten in place; ValueError for another shell or a damaged block
def posix_user_path(directory, environ):

    if path_contains(environ.get("PATH", ""), directory, windows=False): return []
    user_dir = Path(environ.get("HOME") or Path.home()).expanduser()
    shell    = Path(environ.get("SHELL", "/bin/sh")).name
    if shell == "zsh":
        profiles = [Path(environ.get("ZDOTDIR") or user_dir) / ".zshrc"]
    elif shell == "bash":
        # Login shells read the first of these profiles that exists, interactive shells .bashrc
        login    = next((user_dir / name for name in (".bash_profile", ".bash_login", ".profile") if (user_dir / name).is_file()), user_dir / ".profile")
        profiles = [user_dir / ".bashrc", login]
    elif shell in {"sh", "dash", "ksh"}:
        profiles = [user_dir / ".profile"]
    else:
        raise ValueError(f"Add {directory} to your shell PATH, then run the installer again. Supported automatic setup: bash, zsh, sh, dash, ksh.")
    block   = f'{PATH_START}\nexport PATH={shlex.quote(str(directory))}:"$PATH"\n{PATH_END}\n'
    changed = []
    for profile in profiles:
        # Read bytes so that the profile keeps its own line endings, which text mode would translate
        original = profile.read_bytes().decode("utf-8") if profile.exists() else ""
        if PATH_START in original or PATH_END in original:
            if original.count(PATH_START) != 1 or original.count(PATH_END) != 1: raise ValueError(f"Repair the incomplete NASA ADS PATH block in {profile}.")
            start, end = original.index(PATH_START), original.index(PATH_END) + len(PATH_END)
            if end < start: raise ValueError(f"Repair the NASA ADS PATH block in {profile}.")
            updated = original[:start] + block.rstrip("\n") + original[end:]
        else:
            updated = original + ("\n" if original and not original.endswith("\n") else "") + "\n" + block
        if updated != original:
            atomic_write(profile, updated)
            changed.append(str(profile))

    return changed


# PowerShell single-quoted string literal of a value
def powershell_quote(value):

    return "'" + str(value).replace("'", "''") + "'"


# Whether path exists without MARKER near its start, that is, belongs to another program
def foreign_file(path, encoding="utf-8"):

    return path.exists() and MARKER not in path.read_text(encoding=encoding)[:MARKER_SCAN_CHARS]


# Register this script as the user's adslib command
#   environ     : supplies HOME and PATH
#   bin_dir     : launcher directory, ~/.local/bin when None
#   update_path : also add bin_dir to the user PATH (the registry on Windows, shell profiles elsewhere)
#   return      : 0; ValueError when a file that install does not own, or another adslib on PATH, is in the way
# Windows gets adslib.cmd, which runs adslib-bootstrap.ps1, and an sh launcher named adslib for Git Bash; other systems get one sh launcher
def install(*, environ, stdout, bin_dir, update_path):

    # 1. Launcher paths; files of another program stop the install before anything is written
    windows = os.name == "nt"
    script  = Path(__file__).resolve()
    if bin_dir is None: bin_dir = Path(environ.get("HOME") or Path.home()) / ".local/bin"
    bin_dir     = bin_dir.expanduser().resolve()
    target      = bin_dir / ("adslib.cmd" if windows else "adslib")
    bash_target = bin_dir / "adslib" if windows else None
    if bash_target and foreign_file(bash_target): raise ValueError(f"An existing command owns {bash_target}. Choose another --bin-dir.")
    if foreign_file(target): raise ValueError(f"An existing command owns {target}. Choose another --bin-dir.")
    existing = shutil.which("adslib", path=environ.get("PATH", ""))
    if existing and Path(existing).resolve() != target.resolve(): raise ValueError(f"An existing adslib command is on PATH: {existing}. Keep one active launcher location.")

    # 2. Write the launchers
    if windows:
        bootstrap = bin_dir / "adslib-bootstrap.ps1"
        if foreign_file(bootstrap, encoding="utf-8-sig"): raise ValueError(f"An existing file owns {bootstrap}. Choose another --bin-dir.")
        # A BOM preserves Unicode paths in Windows PowerShell 5.1. The ASCII batch entry point never changes the caller's console code page
        atomic_write(bootstrap, "\ufeff" + f"# {MARKER}\n& {powershell_quote(sys.executable)} -X utf8 {powershell_quote(script)} @args\nexit $LASTEXITCODE\n")
        content = f"@echo off\r\nrem {MARKER}\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n\"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe\" -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File \"%~dp0adslib-bootstrap.ps1\" %*\r\nexit /b %ERRORLEVEL%\r\n"
    else:
        content = f'#!/bin/sh\n# {MARKER}\nexec {shlex.quote(sys.executable)} -X utf8 {shlex.quote(str(script))} "$@"\n'
    atomic_write(target, content, executable=not windows)
    if bash_target: atomic_write(bash_target, f'#!/bin/sh\n# {MARKER}\nexec {shlex.quote(Path(sys.executable).as_posix())} -X utf8 {shlex.quote(script.as_posix())} "$@"\n', executable=True)

    # 3. Put the launcher directory on PATH and report
    changed = []
    if update_path:
        if windows:
            if windows_user_path(bin_dir): changed.append("Windows user PATH")
        else:
            changed = posix_user_path(bin_dir, environ)
    stdout.write(f"Installed adslib: {target}\nSkill launcher: {script}\n")
    if changed: stdout.write("PATH updated: " + ", ".join(changed) + "\n")
    if update_path:
        stdout.write("Open a new terminal and run: adslib\n")
    else:
        stdout.write(f"PATH setup skipped. Run the launcher at: {target}\n")

    return 0


# Carry out a service command for library_dir and return its exit code; runtime holds the service files, and environ is the environment of a background service
#   status                  : 0 with a running service, 3 without one
#   stop, restart           : stop the matching service; restart then continues like start
#   start, open, no command : reuse the running service or start one in the background; open and no command also open the browser
#   serve                   : reuse the running service or serve in the foreground (the child of start_background)
def manage_service(args, library_dir, runtime, environ, stdout):

    # 1. Report or stop the matching service
    record = find_service(library_dir, args.port, runtime)
    if args.command == "status":
        if record:
            stdout.write(f"Running: http://127.0.0.1:{record['port']}\nLibrary: {library_dir}\n")
            stdout.write(f"Version: {record['version']}\nPID: {record['pid']}\nControl: managed\n")
            return 0
        stdout.write(f"No managed service. Library: {library_dir}\n")
        return 3
    if args.command in {"stop", "restart"}:
        if record:
            stop_service(record, runtime, stdout)
        elif args.command == "stop":
            stdout.write("Library service is already stopped.\n")
        if args.command == "stop": return 0
        record = None

    # 2. serve binds its port; when the port is taken, it looks again for this library's service, which a concurrent start may have registered there after the lookup above
    port = library_web.DEFAULT_PORT if args.port is None else args.port
    if args.command == "serve" and record is None:
        try:
            server = library_web.make_server(library_dir, port)
        except OSError as exc:
            # Windows reports a taken port as WSAEADDRINUSE, whose errno is EADDRINUSE, or, for a port it reserves or another user holds, as WSAEACCES (10013)
            if exc.errno != errno.EADDRINUSE and getattr(exc, "winerror", None) != 10013: raise
            record = find_service(library_dir, port, runtime)
            if record is None: server = library_web.make_server(library_dir, 0)

    # 3. Reuse the running service, serve in the foreground, or start a background service
    browser = not args.no_open and args.command in {None, "open"}
    if record:
        url = f"http://127.0.0.1:{record['port']}"
        if args.instance: write_ready_file(runtime, args.instance, record["port"])
        stdout.write(f"NASA ADS library: {url}\nLibrary: {library_dir}\nUsing the running library service.\n")
        if browser: open_browser(url, stdout)
        return 0
    if args.command == "serve": return launch(server, library_dir, port, runtime, instance=args.instance, stdout=stdout)

    return start_background(library_dir, port, runtime, environ, browser=browser, stdout=stdout)


# Command-line entry; returns the exit code
# install has its own parser, so the everyday help stays on opening and managing the library
# status and serve skip the service lock: status starts and stops nothing, and the serving child runs while the start that spawned it holds the lock
def run(argv=None, *, environ=None, stdout=None, stderr=None):

    argv           = list(sys.argv[1:] if argv is None else argv)
    environ        = environ if environ is not None else os.environ
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr

    # 1. install: register the launcher
    if argv[:1] == ["install"]:
        installer = argparse.ArgumentParser(prog="python adslib.py install", description="Register the installed script as the user-level adslib command.")
        installer.add_argument("--bin-dir", type=Path, help="custom user command directory")
        installer.add_argument("--no-path", action="store_true", help="preserve shell PATH settings")
        args = installer.parse_args(argv[1:])
        try:
            return install(environ=environ, stdout=stdout, bin_dir=args.bin_dir, update_path=not args.no_path)
        except (OSError, ValueError) as exc:
            stderr.write(f"error: {exc}\n")
            return 1

    # 2. Service commands; every subcommand also takes --library-dir, --port, and --no-open after its name
    parser = argparse.ArgumentParser(description="Open and manage the local literature library. Default: open in the background.")
    parser.add_argument("--version", action="version", version=f"adslib {literature_db.VERSION}")
    parser.add_argument("--library-dir", help="personal library directory; defaults to NASA_ADS_LITERATURE_DIR or the user library")
    parser.add_argument("--port", type=int, help=f"preferred port for a new service (default: {library_web.DEFAULT_PORT}); status, stop, and open find this library's service on any port without it")
    parser.add_argument("--instance", help=argparse.SUPPRESS)  # instance id that start_background gives its serving child
    parser.add_argument("--no-open", action="store_true", help="print the URL and serve without opening a browser")
    subparsers = parser.add_subparsers(dest="command")
    for name, help_text in (
        ("start", "start a background service"),
        ("open", "open the library, starting a background service if needed"),
        ("status", "show the matching service status"),
        ("stop", "gracefully stop the matching service"),
        ("restart", "restart the matching service in the background"),
        ("serve", "run in the foreground until Ctrl+C or adslib stop"),
    ):
        command = subparsers.add_parser(name, help=help_text)
        command.add_argument("--library-dir", default=argparse.SUPPRESS)
        command.add_argument("--port", type=int, default=argparse.SUPPRESS)
        command.add_argument("--no-open", action="store_true", default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        library_dir = literature_db.resolve_library_dir(args.library_dir, environ)
        if args.port is not None and not 0 <= args.port <= 65535: raise ValueError("Port must be between 0 and 65535.")

        # Directory of service records, ready files, logs, and locks, readable only by the user since records hold stop tokens:
        # NASA_ADS_RUNTIME_DIR, else nasa-ads/runtime under LOCALAPPDATA (Windows) or XDG_STATE_HOME
        runtime = ads_api.user_dir(None, environ, "NASA_ADS_RUNTIME_DIR", "XDG_STATE_HOME", ".local/state", "runtime")
        runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = contextlib.nullcontext() if args.command in {"serve", "status"} else service_lock(library_dir, runtime)
        with lock:
            return manage_service(args, library_dir, runtime, environ, stdout)
    except (OSError, ValueError, sqlite3.Error, literature_db.LiteratureError) as exc:
        stderr.write(f"error: {exc}\n")
        return 1


if __name__ == "__main__":

    ads_api.configure_stdio()
    raise SystemExit(run())

# fmt: on
