"""scripts/apply.sh, against stubs of Docker and curl.

The automatic update trusts its exit status to keep a version or to go back.
"""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

DOCKER = r"""#!/bin/sh
printf 'docker %s\n' "$*" >> "$STUB/log"
case "$*" in
    "compose version") ;;
    "ps --format {{.Names}}") printf 'orthanc-authelia\northanc-auth-service\northanc-nginx\n' ;;
    "ps --filter name=orthanc-nginx "*) cat "$STUB/nginx-status" ;;
    "ps --filter "*) echo "   orthanc-nginx | Up" ;;
    "exec orthanc-auth-service python "*)    # starting: answers the third time
        echo >> "$STUB/asked"
        [ ! -e "$STUB/auth-service-is-down" ] && [ "$(wc -l < "$STUB/asked")" -ge 3 ] ;;
    "exec orthanc-authelia authelia validate-config "*) [ ! -e "$STUB/authelia-is-wrong" ] ;;
    "exec orthanc-ohif sh "*) [ -e "$STUB/ohif-is-behind" ] ;;
    "exec orthanc-nginx nginx -t")
        [ ! -e "$STUB/volview-is-stopped" ] ||
            { echo 'nginx: [emerg] host not found in upstream "volview:80"'; echo 'test failed'; exit 1; } ;;
    "logs "*) cat "$STUB/nginx-errors" 2>/dev/null ;;
    "exec "* | "inspect "* | "compose up "* | "restart "*) ;;
    *) echo "unexpected: docker $*" >&2; exit 64 ;;
esac
"""

CURL = r"""#!/bin/sh
for url; do :; done
case $url in
    */auth/ | */api/state | */ohif/app-config.js) printf 200 ;;
    */ui/app/ | */ohif/) printf 302 ;;
    *"/dicom-web/studies?token=check") if [ -e "$STUB/auth-service-is-down" ]; then printf 500; else printf 403; fi ;;
    *) printf 000 ;;
esac
"""


class Apply(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.stub = self.root / "stub"
        self.stub.mkdir()
        for name, text in {"docker": DOCKER, "curl": CURL, "sleep": "#!/bin/sh\n"}.items():
            (self.stub / name).write_text(text, encoding="utf-8", newline="\n")
            (self.stub / name).chmod(0o755)
        (self.stub / "nginx-status").write_text("Up 3 weeks (healthy)\n")
        (self.root / "scripts").mkdir()
        # Its own PATH line would put /usr/local/bin before the stubs.
        script = (REPO / "scripts/apply.sh").read_bytes()
        self.assertIn(b"\nPATH=/usr/local/bin:$PATH\n", script)
        (self.root / "scripts/apply.sh").write_bytes(script.replace(b"\nPATH=/usr/local/bin:$PATH\n", b"\n"))
        secrets = ["AUTHELIA_SESSION_SECRET", "AUTHELIA_STORAGE_ENCRYPTION_KEY", "AUTHELIA_JWT_SECRET", "AUTH_PASSWORD"]
        (self.root / ".env").write_text(
            "DOMAIN=pacs.example.org\n" + "".join(f"{name}=0123456789abcdef\n" for name in secrets))

    def apply(self, *args, expect=0):
        env = {**os.environ, "STUB": str(self.stub).replace("\\", "/"),
               "PATH": f"{self.stub}{os.pathsep}{os.environ['PATH']}"}
        done = subprocess.run([shutil.which("sh"), "scripts/apply.sh", *args], cwd=self.root, env=env, text=True,
                              encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(done.returncode, expect, done.stdout)
        return (self.stub / "log").read_text(encoding="utf-8").splitlines()

    def test_nginx_comes_back_once_auth_service_answers(self):
        log = self.apply("auth-service")
        asked = [i for i, line in enumerate(log) if "auth-service python" in line]
        self.assertEqual(len(asked), 3)
        self.assertLess(log.index("docker compose up -d --no-deps --no-build auth-service"), asked[0])
        self.assertLess(asked[-1], log.index("docker restart orthanc-nginx"))

    def test_ohif_comes_back_with_its_new_configuration(self):
        self.assertNotIn("docker restart orthanc-ohif", self.apply())
        (self.stub / "log").unlink()
        (self.stub / "ohif-is-behind").touch()
        log = self.apply()
        self.assertLess(log.index("docker restart orthanc-ohif"), log.index("docker restart orthanc-nginx"))

    def test_errors_from_before_the_restart_do_not_count(self):
        before = int(time.time())
        log = self.apply("auth-service")
        since = next(line for line in log if line.startswith("docker logs")).split()[3]
        self.assertGreaterEqual(int(since), before)

    def test_check_ignores_what_nginx_logged_before_it_started(self):
        for status, since in [("Up 6 seconds (healthy)", "6s"), ("Up 3 weeks (healthy)", "60s"),
                              ("Up 3 seconds (health: starting)", "60s"),
                              ("Restarting (1) 2 seconds ago", "60s")]:
            (self.stub / "nginx-status").write_text(status + "\n")
            log = self.apply("--check")
            asked = [line for line in log if line.startswith("docker logs")][-1]
            self.assertEqual(asked, f"docker logs --since {since} orthanc-nginx")

    def test_error_logged_by_nginx_is_a_failure(self):
        (self.stub / "nginx-errors").write_text("[error] connect() failed (111: Connection refused)\n")
        self.apply("--check", expect=1)

    def test_auth_service_that_does_not_answer_is_a_failure(self):
        (self.stub / "auth-service-is-down").touch()
        self.apply("auth-service", expect=1)
        self.apply("--check", expect=1)

    def test_check_sees_what_a_restart_would_reveal(self):
        for problem in "authelia-is-wrong", "volview-is-stopped":
            with self.subTest(problem):
                (self.stub / problem).touch()
                self.apply("--check", expect=1)
                (self.stub / problem).unlink()

    def test_check_touches_nothing(self):
        log = self.apply("--check")
        self.assertFalse([line for line in log if line.split()[1] in ("compose", "restart")], log)
        self.assertEqual([line for line in log if line.startswith("docker exec")], [
            "docker exec orthanc-authelia authelia validate-config --config /config/configuration.yml",
            "docker exec orthanc-nginx nginx -t"])


if __name__ == "__main__":
    unittest.main()
