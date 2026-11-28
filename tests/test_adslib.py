# fmt: off

# Tests of adslib.py, the launcher of the local Web library. The tests cover:
#   1. Reusing a running service of the same library, moving off a port held by another library, and probing safely.
#   2. Serving an empty library without a token or database.
#   3. Installing the adslib command: owned wrappers, foreign commands, Unicode paths, and PATH setup for POSIX shells and Windows.
#   4. Background services: start, status, open, restart, authenticated stop, unmanaged services, and concurrent starts.
# Each test uses its own temporary library and runtime directory (NASA_ADS_RUNTIME_DIR), so no real service or library is touched.
# Run: python -m unittest discover -s tests -p test_adslib.py (from the repository root)

import io, os, re, sys, json, queue, shutil, tempfile, threading, subprocess, socketserver, unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from support import SCRIPTS_DIR, serve
import adslib
import library_web


# Impostor of a managed service: /api/service is redirected to /destination, which answers as the instance "impostor";
# request paths are recorded in server.hits
class ImpostorHandler(BaseHTTPRequestHandler):

    def do_GET(self):

        self.server.hits.append(self.path)
        redirect = self.path == "/api/service"
        self.send_response(302 if redirect else 200)
        if redirect: self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/destination")
        self.end_headers()
        self.wfile.write(json.dumps({"instance": "impostor"}).encode())

    def log_message(self, *args):

        pass


# In-memory user Path value of the Windows registry, standing in for winreg.QueryValueEx and winreg.SetValueEx
class RegistryValue:

    def __init__(self, value, kind):

        self.value = value
        self.kind  = kind

    def query(self, *_args):

        return self.value, self.kind

    def set(self, _key, _name, _reserved, _kind, value):

        self.value = value


class LauncherTests(unittest.TestCase):

    def setUp(self):

        self.temporary   = tempfile.TemporaryDirectory(prefix="ads library 测试 ")
        self.root        = Path(self.temporary.name).resolve()  # resolved, as adslib.run resolves --library-dir
        self.library     = self.root / "library"
        self.runtime     = self.root / "runtime"
        self.environment = {**os.environ, "NASA_ADS_RUNTIME_DIR": str(self.runtime)}

    def tearDown(self):

        self.temporary.cleanup()

    # Run adslib.py on the test library in a subprocess and check its exit code; return its stdout
    def cli(self, *args, expected=0):

        command = [sys.executable, "-X", "utf8", "-S", str(SCRIPTS_DIR / "adslib.py"), "--library-dir", str(self.library), *args]
        result  = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=25, env=self.environment)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

        return result.stdout

    def test_existing_matching_server_opens_without_starting_another(self):

        server                  = serve(self, library_web.make_server(self.library, 0))
        server.control_instance = "test-instance"
        self.runtime.mkdir()
        record = {"instance": "test-instance", "port": server.server_port, "requested_port": server.server_port, "library_dir": str(self.library)}
        (self.runtime / "test.json").write_text(json.dumps(record), encoding="utf-8")
        with patch.object(adslib.webbrowser, "open", return_value=True) as browser, patch.object(library_web, "make_server") as create:
            self.assertEqual(adslib.run(["--library-dir", str(self.library), "--port", str(server.server_port), "open"], environ=self.environment, stdout=io.StringIO()), 0)
        create.assert_not_called()
        self.assertEqual(browser.call_args.args[0], f"http://127.0.0.1:{server.server_port}")
        self.assertFalse(self.library.exists())

    def test_occupied_port_with_other_library_chooses_new_port(self):

        occupied = serve(self, library_web.make_server(self.root / "another library", 0))
        output   = io.StringIO()
        # The new server stops at once, as after Ctrl+C; the occupied server already runs the real serve_forever.
        with patch.object(socketserver.BaseServer, "serve_forever", side_effect=KeyboardInterrupt):
            self.assertEqual(adslib.run(["--library-dir", str(self.library), "--port", str(occupied.server_port), "serve"], environ=self.environment, stdout=output), 0)
        port = int(re.search(r"NASA ADS library: http://127\.0\.0\.1:(\d+)", output.getvalue()).group(1))
        self.assertNotEqual(port, occupied.server_port)

    def test_probe_rejects_redirects(self):

        server      = ThreadingHTTPServer(("127.0.0.1", 0), ImpostorHandler)
        server.hits = []
        serve(self, server)
        self.runtime.mkdir()
        record = {"instance": "impostor", "port": server.server_port, "requested_port": server.server_port, "library_dir": str(self.library)}
        (self.runtime / "impostor.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(adslib.run(["--library-dir", str(self.library), "--port", str(server.server_port), "status"], environ=self.environment, stdout=io.StringIO()), 3)
        self.assertEqual(server.hits, ["/api/service"])

    def test_fresh_launcher_serves_without_token_or_database(self):

        environment = {key: value for key, value in self.environment.items() if key != "ADS_API_TOKEN"}
        command     = [sys.executable, "-X", "utf8", "-S", str(SCRIPTS_DIR / "adslib.py"), "--library-dir", str(self.library), "--port", "0", "--no-open", "serve"]
        process     = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=environment)
        lines       = queue.Queue()
        threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
        try:
            line = lines.get(timeout=10)
            self.assertTrue(line.startswith("NASA ADS library: http://127.0.0.1:"), line)
            url = line.strip().split(": ", 1)[1]
            for route in ("/", "/style.css", "/app.js", "/api/stats", "/api/papers", "/api/collections"):
                with urlopen(url + route, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    if route == "/api/stats":
                        payload = json.load(response)
                        self.assertEqual(payload["counts"]["papers"], 0)
                        self.assertEqual(Path(payload["library_dir"]), self.library)
            self.assertFalse(self.library.exists())
        finally:
            process.terminate()
            process.communicate(timeout=10)

    def test_owned_wrapper_is_idempotent_and_executable(self):

        bin_dir = self.root / "command bin"
        for _ in range(2): self.assertEqual(adslib.install(environ={"PATH": ""}, stdout=io.StringIO(), bin_dir=bin_dir, update_path=False), 0)
        wrapper = bin_dir / ("adslib.cmd" if os.name == "nt" else "adslib")
        result  = subprocess.run([str(wrapper), "--version"], capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"adslib {adslib.literature_db.VERSION}")
        self.assertEqual(len(list(bin_dir.iterdir())), 3 if os.name == "nt" else 1)
        if os.name == "nt":
            # The default Git Bash location comes first, so that the WSL bash on PATH is not taken for it
            default = Path("C:/Program Files/Git/bin/bash.exe")
            bash    = str(default) if default.is_file() else shutil.which("bash")
            if not bash: self.skipTest("Git Bash is not installed")
            script = 'export PATH="$(cygpath -u "$1"):$PATH"; adslib --version'
            result = subprocess.run([bash, "--noprofile", "--norc", "-c", script, "adslib-test", bin_dir.as_posix()], capture_output=True, text=True, encoding="utf-8", timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(adslib.literature_db.VERSION, result.stdout)

    def test_foreign_command_is_preserved(self):

        target = self.root / ("adslib.cmd" if os.name == "nt" else "adslib")
        target.write_text("an existing user command", encoding="utf-8")
        with self.assertRaises(ValueError):
            adslib.install(environ={"PATH": ""}, stdout=io.StringIO(), bin_dir=self.root, update_path=False)
        self.assertEqual(target.read_text(encoding="utf-8"), "an existing user command")

    def test_installed_script_in_unicode_path_and_failure_exit_status(self):

        scripts = self.root / "已安装 skill" / "scripts"
        shutil.copytree(SCRIPTS_DIR, scripts, ignore=shutil.ignore_patterns("__pycache__"))
        bin_dir     = self.root / "启动命令"
        environment = {**os.environ, "PATH": ""}
        command     = [sys.executable, "-X", "utf8", str(scripts / "adslib.py"), "install", "--bin-dir", str(bin_dir), "--no-path"]
        install     = subprocess.run(command, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(install.returncode, 0, install.stderr)
        wrapper = bin_dir / ("adslib.cmd" if os.name == "nt" else "adslib")
        for arguments, expected in ((["--version"], 0), (["--invalid-option"], 2)):
            result = subprocess.run([str(wrapper), *arguments], capture_output=True, text=True, encoding="utf-8", timeout=10)
            self.assertEqual(result.returncode, expected, result.stderr)
            if expected == 0: self.assertIn(adslib.literature_db.VERSION, result.stdout)

    def test_conflicting_path_command_is_preserved(self):

        with patch.object(adslib.shutil, "which", return_value=str(self.root / "other/adslib")):
            with self.assertRaises(ValueError):
                adslib.install(environ={}, stdout=io.StringIO(), bin_dir=self.root / "bin", update_path=False)
        self.assertFalse((self.root / "bin").exists())

    def test_posix_path_preserves_existing_profile_and_handles_spaces(self):

        profile = self.root / ".bash_profile"
        profile.write_text("# user's settings\nexport EXISTING=yes\n", encoding="utf-8")
        environment = {"HOME": str(self.root), "SHELL": "/bin/bash", "PATH": ""}
        for _ in range(2): adslib.posix_user_path(self.root / "command bin", environment)
        for name in (".bash_profile", ".bashrc"):
            content = (self.root / name).read_text(encoding="utf-8")
            self.assertEqual(content.count(adslib.PATH_START), 1)
            self.assertIn('"$PATH"', content)
        self.assertTrue(profile.read_text(encoding="utf-8").startswith("# user's settings\nexport EXISTING=yes\n"))

    def test_zsh_uses_zdotdir_and_existing_path_needs_no_profile_edit(self):

        directory   = self.root / ".local/bin"
        environment = {"HOME": str(self.root), "ZDOTDIR": str(self.root / "zsh"), "SHELL": "/bin/zsh", "PATH": str(directory)}
        self.assertEqual(adslib.posix_user_path(directory, environment), [])
        self.assertFalse((self.root / "zsh").exists())
        environment["PATH"] = ""
        adslib.posix_user_path(directory, environment)
        self.assertTrue((self.root / "zsh/.zshrc").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows registry interface")
    def test_windows_path_preserves_registry_value_and_is_idempotent(self):

        import winreg  # Exists only on Windows

        registry = RegistryValue(r"%USERPROFILE%\tools;C:\existing", winreg.REG_EXPAND_SZ)
        with (
            patch.object(winreg, "CreateKeyEx"),
            patch.object(winreg, "QueryValueEx", side_effect=registry.query),
            patch.object(winreg, "SetValueEx", side_effect=registry.set) as setter,
            patch("ctypes.windll.user32.SendMessageTimeoutW"),
        ):
            self.assertTrue(adslib.windows_user_path(self.root / "bin"))
            self.assertFalse(adslib.windows_user_path(self.root / "bin"))
        setter.assert_called_once()
        self.assertEqual(setter.call_args.args[3], winreg.REG_EXPAND_SZ)
        self.assertTrue(registry.value.startswith(r"%USERPROFILE%\tools;C:\existing;"))

    def test_invalid_port_fails_before_starting_a_server(self):

        with patch.object(library_web, "make_server") as create:
            self.assertEqual(adslib.run(["--port", "65536"], environ=self.environment, stderr=io.StringIO()), 1)
        create.assert_not_called()

    def test_background_lifecycle_and_authenticated_stop(self):

        self.cli("status", "--port", "0", expected=3)
        self.cli("--port", "0", "--no-open")
        try:
            record = adslib.find_service(self.library, 0, self.runtime)
            self.assertIsNotNone(record)
            port = record["port"]
            self.assertIn(str(port), self.cli("status", "--port", "0"))
            self.cli("--port", "0", "start", "--no-open")
            self.assertEqual(len(adslib.managed_services(self.library, self.runtime)), 1)
            rejected_headers = (
                {},
                {"Authorization": "Bearer incorrect"},
                {"Authorization": f"Bearer {record['token']}", "Origin": "http://evil.invalid"},
            )
            for headers in rejected_headers:
                request = Request(f"http://127.0.0.1:{port}/api/service/stop", data=b"", headers=headers)
                with self.assertRaises(HTTPError) as rejected:
                    urlopen(request, timeout=3)
                self.assertEqual(rejected.exception.code, 403)
            with urlopen(f"http://127.0.0.1:{port}/api/stats", timeout=3) as response:
                self.assertNotIn(record["token"], response.read().decode("utf-8"))
            self.cli("restart", "--port", "0", "--no-open")
            replacement = adslib.find_service(self.library, 0, self.runtime)
            self.assertNotEqual(replacement["instance"], record["instance"])
            self.assertFalse(self.library.exists())
        finally:
            self.cli("stop", "--port", "0")
        self.cli("status", "--port", "0", expected=3)
        self.cli("stop", "--port", "0")
        # Stopping removed the records and logs of both services; the lock file of the library stays
        self.assertEqual([path.suffix for path in self.runtime.iterdir()], [".lock"])

    def test_unmanaged_service_is_left_running(self):

        server = serve(self, library_web.make_server(self.library, 0))
        self.cli("status", "--port", str(server.server_port), expected=3)
        self.cli("stop", "--port", str(server.server_port))
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/service", timeout=3) as response:
            self.assertEqual(response.status, 200)

    def test_commands_without_a_port_find_the_library_service(self):

        self.cli("start", "--port", "0", "--no-open")
        try:
            port = adslib.find_service(self.library, 0, self.runtime)["port"]
            self.assertIn(f"127.0.0.1:{port}", self.cli("status"))
            self.assertIn("Using the running library service", self.cli("open", "--no-open"))
            self.assertEqual(len(adslib.managed_services(self.library, self.runtime)), 1)
        finally:
            self.cli("stop")
        self.cli("status", expected=3)

    def test_portless_status_among_several_services(self):

        status  = ["--library-dir", str(self.library), "status"]
        records = [{"port": 9001, "requested_port": 0}, {"port": 9002, "requested_port": 0}]
        errors  = io.StringIO()
        with patch.object(adslib, "managed_services", return_value=records):
            self.assertEqual(adslib.run(status, environ=self.environment, stderr=errors), 1)
        self.assertIn("9001, 9002", errors.getvalue())
        default = {"port": library_web.DEFAULT_PORT, "requested_port": library_web.DEFAULT_PORT, "version": "test", "pid": 1}
        output  = io.StringIO()
        with patch.object(adslib, "managed_services", return_value=[*records, default]):
            self.assertEqual(adslib.run(status, environ=self.environment, stdout=output), 0)
        self.assertIn(f"127.0.0.1:{library_web.DEFAULT_PORT}", output.getvalue())

    def test_status_removes_stale_records_and_skips_malformed_ones(self):

        self.runtime.mkdir()
        (self.runtime / "bad.json").write_text("{", encoding="utf-8")
        (self.runtime / "stale.json").write_text(json.dumps({"instance": "stale", "library_dir": str(self.library), "port": 0}), encoding="utf-8")
        (self.runtime / "stale.log").write_text("", encoding="utf-8")
        self.assertEqual(adslib.run(["--library-dir", str(self.library), "status"], environ=self.environment, stdout=io.StringIO()), 3)
        self.assertEqual([path.name for path in self.runtime.iterdir()], ["bad.json"])

    def test_simultaneous_starts_reuse_one_service(self):

        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(lambda _: self.cli("start", "--port", "0"), range(3)))
            self.assertEqual(len(results), 3)
            self.assertEqual(len(adslib.managed_services(self.library, self.runtime)), 1)
        finally:
            self.cli("stop", "--port", "0")


if __name__ == "__main__": unittest.main()

# fmt: on
