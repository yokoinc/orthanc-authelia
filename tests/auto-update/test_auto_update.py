"""The automatic update, against a local git server and a stub of Docker.

It runs at night with nobody watching, so what matters is as much what it
refuses, and how it goes back, as what it installs. Each test publishes one or
more versions the way GitHub does -- a commit on master, then
.github/mark-tested.sh -- and runs scripts/auto-update.sh in an installation
that is one version behind.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SH = shutil.which("sh")
AUTH = "ghcr.io/yokoinc/orthanc-auth-service"
NGINX = "ghcr.io/yokoinc/orthanc-nginx"

# What the script looks at in a version. scripts/apply.sh is replaced by a stub.
FILES = [
    ".gitattributes", ".gitignore", ".env.example", "README.md",
    "docker-compose.yml.example", "orthanc.json.example",
    "authelia-configuration.yml.example", "scripts/auto-update.sh",
    ".github/mark-tested.sh", "services/nginx/nginx.ssl.conf",
    "services/nginx/conf.d/proxy_headers.conf", "services/nginx/conf.d/remove_csp.conf",
    "services/ohif/config/app-config.js", "services/volview/docker/Dockerfile",
]

DOCKER = r"""#!/bin/sh
printf 'docker %s\n' "$*" >> "$STUB/log"
case "${1:-} ${2:-}" in
    "ps -q") [ ! -e "$STUB/docker-is-down" ] ;;
    "compose config")
        ! grep -qs NOT-YAML docker-compose.yml || exit 1
        # As compose does: the override wins, service by service.
        cat docker-compose.yml docker-compose.override.yml "$STUB/one-more.yml" 2>/dev/null | awk -v ask="$3" '
            /^  [a-z-]+:/ { service = $1; sub(/:/, "", service) }
            /^    image:/ { gsub(/"/, "", $2); image[service] = $2 }
            END {
                if (ask == "--images") for (s in image) print image[s]
                if (ask == "--services") for (s in image) print s
            }' ;;
    "compose up") ;;
    "image inspect") grep -qxF "$3" "$STUB/here" ;;
    "pull -q") grep -qxF "$3" "$STUB/published" && echo "$3" >> "$STUB/here" ;;
    *) echo "unexpected: docker $*" >&2; exit 64 ;;
esac
"""

# Answers like the real one: fails when what is in place does not work.
APPLY = r"""#!/bin/sh
cd "$(dirname "$0")/.."
printf 'apply %s\n' "$*" >> "$STUB/log"
[ ! -e "$STUB/stack-is-down" ] || exit 1
[ "$1" != --check ] || exit 0
[ ! -e "$STUB/no-version-works" ] || exit 1
[ ! -e "$STUB/power-cut" ] || { rm "$STUB/power-cut"; kill -9 $PPID; exit 1; }
! grep -q DOES-NOT-WORK services/nginx/nginx.ssl.conf
"""


def run(*command, cwd, env=None, check=True):
    done = subprocess.run(command, cwd=cwd, env=env, text=True, encoding="utf-8",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if check and done.returncode:
        raise AssertionError(f"{' '.join(command)}: {done.returncode}\n{done.stdout}")
    return done


class AutoUpdate(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.github, self.developer = self.root / "github.git", self.root / "developer"
        self.here, self.stub = self.root / "installation", self.root / "stub"
        self.env = {
            **os.environ, "STUB": str(self.stub).replace("\\", "/"),
            "PATH": f"{self.stub}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org",
        }
        self.stub.mkdir()
        self.write(self.stub / "docker", DOCKER)
        (self.stub / "docker").chmod(0o755)

        self.git("init", "-q", "--bare", "-b", "master", self.github, cwd=self.root)
        self.git("clone", "-q", self.github, self.developer, cwd=self.root)
        self.git("checkout", "-q", "-B", "master")
        for name in FILES:
            (self.developer / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / name, self.developer / name)
        self.write(self.developer / "scripts/apply.sh", APPLY)
        self.commit("the version installed")
        self.auth, self.nginx = self.pinned(AUTH), self.pinned(NGINX)
        (self.stub / "here").write_text(f"{AUTH}:{self.auth}\n{NGINX}:{self.nginx}\n")
        (self.stub / "published").write_text(f"{AUTH}:9.0.0\n{AUTH}:9.0.1\n{NGINX}:9.0.0\n")

        self.git("clone", "-q", self.github, self.here, cwd=self.root)
        # As on a real installation: docker-compose.yml is a copy of the example.
        self.compose = self.here / "docker-compose.yml"
        shutil.copyfile(self.here / "docker-compose.yml.example", self.compose)
        self.installed = self.head(self.here)

    # --- the two sides ------------------------------------------------------

    @staticmethod
    def write(path, text):
        path.write_text(text, encoding="utf-8", newline="\n")

    def write_in(self, name, text):
        (self.developer / name).parent.mkdir(parents=True, exist_ok=True)
        self.write(self.developer / name, text)

    def git(self, *args, cwd=None):
        return run("git", *map(str, args), cwd=cwd or self.developer, env=self.env).stdout.strip()

    def head(self, where):
        return self.git("rev-parse", "HEAD", cwd=where)

    def pinned(self, image):
        text = (self.developer / "docker-compose.yml.example").read_text(encoding="utf-8")
        return text.split(f"{image}:")[1].split()[0]

    def edit(self, name, old, new):
        path = self.developer / name
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        self.write(path, text.replace(old, new))

    def bump(self, version, image=AUTH):
        old = self.pinned(image)
        self.edit("docker-compose.yml.example", f"{image}:{old}", f"{image}:{version}")
        if image == AUTH:
            self.edit("docker-compose.yml.example", f"IMAGE_VERSION={old}", f"IMAGE_VERSION={version}")

    def commit(self, message, tested=True):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        self.git("push", "-q", "origin", "master")
        if tested:
            run(SH, ".github/mark-tested.sh", cwd=self.developer, env=self.env)
        return self.head(self.developer)

    def update(self, *args, expect=0):
        """Runs the script in the installation; returns its output and the log."""
        (self.stub / "log").write_text("")
        done = run(SH, "scripts/auto-update.sh", *args, cwd=self.here, env=self.env, check=False)
        self.assertEqual(done.returncode, expect, done.stdout)
        return done.stdout, (self.stub / "log").read_text(encoding="utf-8").splitlines()

    def applied(self, log):
        return [line for line in log if line.startswith("apply ") and "--check" not in line]

    def assertUntouched(self, log, before):
        self.assertEqual(self.head(self.here), self.installed)
        self.assertEqual(self.compose.read_bytes(), before)
        self.assertEqual(self.applied(log), [])
        self.assertFalse([line for line in log if "compose up" in line])

    def assertInstalled(self, commit, *images):
        self.assertEqual(self.head(self.here), commit)
        text = self.compose.read_text(encoding="utf-8")
        for image in images:
            self.assertIn(f"image: {image}\n", text)
        self.assertEqual(self.git("status", "--porcelain", "-uno", cwd=self.here), "")
        self.assertFalse((self.here / "data/auto-update/installing").exists())
        self.assertFalse((self.here / "data/auto-update/before").exists())

    # --- what GitHub marks ----------------------------------------------------

    def push_and_check_out(self, words):
        """A commit on master, and the checkout its run works on."""
        self.write(self.developer / "README.md", words)
        commit = self.commit(words, tested=False)
        runner = Path(tempfile.mkdtemp(dir=self.root)) / "runner"
        self.git("clone", "-q", self.github, runner, cwd=self.root)
        return commit, runner

    def mark(self, runner):
        run(SH, ".github/mark-tested.sh", cwd=runner, env=self.env)
        return self.git("show", "tested:commit", cwd=self.github)

    def test_older_run_that_ends_last(self):
        older, first = self.push_and_check_out("older")
        newer, second = self.push_and_check_out("newer")
        self.assertEqual(self.mark(second), newer)
        self.assertEqual(self.mark(first), newer)

    def test_code_that_is_in_no_published_image(self):
        for image, code, elsewhere in [
                ("auth-service", "services/auth-service/sources/auth_service.py",
                 "services/auth-service/sources/tests/test_api.py"),
                ("nginx", "services/nginx/docker-entrypoint.sh", "services/nginx/conf.d/new.conf"),
                ("ohif", "services/ohif/docker/entrypoint.sh", "services/ohif/config/new.js")]:
            with self.subTest(image):
                # Mounted, or used by the tests: not in the image.
                self.write_in(elsewhere, "# x\n")
                before = self.commit(f"{image}: not in the image")
                self.assertEqual(self.git("show", "tested:commit", cwd=self.github), before)
                self.write_in(code, "# x\n")
                _, runner = self.push_and_check_out(f"{image}: new code")
                done = run(SH, ".github/mark-tested.sh", cwd=runner, env=self.env, check=False)
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn(f"::error::New code in {image}", done.stdout)
                self.assertEqual(self.git("show", "tested:commit", cwd=self.github), before)
                self.edit("docker-compose.yml.example", f"orthanc-{image}:", f"orthanc-{image}:9-")
                commit = self.commit(f"{image}: new version")
                self.assertEqual(self.git("show", "tested:commit", cwd=self.github), commit)

    def test_commit_taken_off_master(self):
        kept, first = self.push_and_check_out("kept")
        self.assertEqual(self.mark(first), kept)
        _, removed = self.push_and_check_out("removed")
        self.git("reset", "-q", "--hard", kept)
        self.git("push", "-q", "--force", "origin", "master")
        self.assertEqual(self.mark(removed), kept)

        # Marked, then taken off: the next run puts the mark back on master.
        removed, second = self.push_and_check_out("removed too")
        self.assertEqual(self.mark(second), removed)
        self.git("push", "-q", "origin", f"{removed}:refs/heads/elsewhere")
        self.git("push", "-q", "--force", "origin", f"{kept}:master")
        self.assertEqual(self.mark(first), kept)

    # --- what it installs ---------------------------------------------------

    def test_nothing_new(self):
        before = self.compose.read_bytes()
        out, log = self.update()
        self.assertIn("Up to date", out)
        self.assertUntouched(log, before)

    def test_new_version_of_auth_service(self):
        before = self.compose.read_text(encoding="utf-8")
        self.bump("9.0.0")
        commit = self.commit("auth-service 9.0.0")
        out, log = self.update()
        self.assertInstalled(commit, f"{AUTH}:9.0.0", f"{NGINX}:{self.nginx}")
        self.assertEqual(self.applied(log), ["apply auth-service"])
        self.assertIn(f"docker pull -q {AUTH}:9.0.0", log)
        self.assertIn("UPDATED", out)
        # Only the image and the version shown by the panel have moved.
        self.assertEqual(self.compose.read_text(encoding="utf-8").rstrip(),
                         before.replace(f"{AUTH}:{self.auth}", f"{AUTH}:9.0.0")
                               .replace(f"IMAGE_VERSION={self.auth}", "IMAGE_VERSION=9.0.0").rstrip())
        out, log = self.update()
        self.assertIn("Up to date", out)
        self.assertEqual(self.applied(log), [])

    def test_versions_written_in_the_override(self):
        """docker-compose.yml kept an older version, the override decides."""
        self.write(self.compose, self.compose.read_text(encoding="utf-8").rstrip()
                   .replace(f"{AUTH}:{self.auth}", f"{AUTH}:1.0.0")
                   .replace(f"IMAGE_VERSION={self.auth}", "IMAGE_VERSION=1.0.0") + "\n")
        base, override = self.compose.read_bytes(), self.here / "docker-compose.override.yml"
        text = ("services:\n  auth-service:\n"
                "    # image: {i}:{v} was tried here\n"
                "    image: \"{i}:{v}\"   # published\n"
                "    environment:\n      IMAGE_VERSION: \"{v}\"  # shown in the panel\n      OTHER: \"{v}\"\n")
        self.write(override, text.format(i=AUTH, v=self.auth))
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        self.update()
        self.assertEqual(self.compose.read_bytes(), base)
        expected = text.replace("image: \"{i}:{v}\"", f"image: \"{AUTH}:9.0.0\"")
        expected = expected.replace("IMAGE_VERSION: \"{v}\"", "IMAGE_VERSION: \"9.0.0\"")
        self.assertEqual(override.read_text(encoding="utf-8"), expected.format(i=AUTH, v=self.auth))

    def test_several_versions_at_once(self):
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        self.bump("9.0.0", NGINX)
        self.commit("nginx 9.0.0")
        self.bump("9.0.1")
        commit = self.commit("auth-service 9.0.1")
        _, log = self.update()
        self.assertInstalled(commit, f"{AUTH}:9.0.1", f"{NGINX}:9.0.0")
        self.assertEqual(self.applied(log), ["apply auth-service nginx"])

    def test_nginx_files_alone(self):
        self.edit("services/nginx/nginx.ssl.conf", "upstream orthanc {", "# x\n    upstream orthanc {")
        commit = self.commit("nginx: a comment")
        _, log = self.update()
        self.assertInstalled(commit)
        self.assertEqual(self.applied(log), ["apply nginx"])
        self.assertFalse([line for line in log if "force-recreate" in line])

    def test_a_file_that_leaves_conf_d_goes_with_its_container(self):
        (self.developer / "services/nginx/conf.d/remove_csp.conf").unlink()
        self.commit("nginx: one file less")
        _, log = self.update()
        recreated = [i for i, line in enumerate(log) if "--force-recreate" in line and line.endswith(" nginx")]
        self.assertEqual(len(recreated), 1)
        self.assertLess(recreated[0], log.index("apply nginx"))

    def test_documentation_restarts_nothing(self):
        self.edit("README.md", "## Backups", "## Backups\n\nNew words.")
        commit = self.commit("docs")
        out, log = self.update()
        self.assertInstalled(commit)
        self.assertIn("nothing to restart", out)
        self.assertEqual([line for line in log if line.startswith("apply")], [])

    def test_check_changes_nothing(self):
        before = self.compose.read_bytes()
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        out, log = self.update("--check")
        self.assertIn("Would restart: auth-service", out)
        self.assertUntouched(log, before)
        self.assertFalse((self.here / "data/auto-update").exists())
        self.assertFalse([line for line in log if "pull" in line])

    # --- what it leaves to a person -----------------------------------------

    def assertLeftToAPerson(self, reason):
        """Reported once, then silent, and nothing has moved."""
        before = self.compose.read_bytes()
        out, log = self.update("--check", expect=1)
        self.assertIn(reason, out)
        out, log = self.update(expect=1)
        self.assertIn(reason, out)
        self.assertUntouched(log, before)
        for args in [], ["--check"]:
            out, log = self.update(*args)
            self.assertIn(reason, out)
            self.assertIn("set aside", out)
            self.assertUntouched(log, before)
            self.assertEqual([line for line in log if "pull" in line], [])

    def test_version_not_tested(self):
        before = self.compose.read_bytes()
        self.bump("9.0.0")
        self.commit("not tested yet", tested=False)
        out, log = self.update()
        self.assertIn("Up to date", out)
        self.assertUntouched(log, before)

    def test_setting_added_to_a_template(self):
        self.edit(".env.example", "\nDOMAIN=", "\nNEW_SETTING=1\nDOMAIN=")
        self.bump("9.0.0")
        self.commit("a new setting")
        self.assertLeftToAPerson(".env.example")
        # Still there in the next version: reported for that one too.
        self.edit("README.md", "## Backups", "## Backups\n")
        self.commit("docs")
        self.assertLeftToAPerson(".env.example")

    def test_setting_changed_in_another_template(self):
        for name, setting in [("orthanc.json.example", '"Name"'),
                              ("authelia-configuration.yml.example", "\ntheme:")]:
            with self.subTest(name):
                self.edit(name, setting, setting.replace('"Name"', '"New": 1, "Name"')
                                                .replace("\ntheme:", "\nnew: 1\ntheme:"))
                self.commit(f"a new setting in {name}")
                self.assertLeftToAPerson(name)

    def test_another_version_of_what_it_does_not_build(self):
        for image in "orthancteam/orthanc", "authelia/authelia", "postgres", "redis":
            with self.subTest(image):
                self.edit("docker-compose.yml.example", f"image: {image}:", f"image: {image}:next-")
                self.commit(image)
                self.assertLeftToAPerson("docker-compose.yml.example")
                self.edit("docker-compose.yml.example", f"image: {image}:next-", f"image: {image}:")

    def test_image_of_a_service_this_installation_does_not_run(self):
        """PostgreSQL runs elsewhere here: its version in the example says nothing."""
        self.write(self.compose, self.compose.read_text(encoding="utf-8")
                   .replace("image: postgres:", "image: elsewhere/postgres:"))
        self.edit("docker-compose.yml.example", "image: postgres:", "image: postgres:99-")
        commit = self.commit("postgres")
        self.update()
        self.assertInstalled(commit)

    def test_comment_in_a_template(self):
        self.edit("docker-compose.yml.example", "\nservices:", "\n# New words.\nservices:")
        commit = self.commit("a comment")
        self.update()
        self.assertInstalled(commit)

    def test_commit_that_asks_for_a_person(self):
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0\n\nUpdate-By-Hand: name the administrators' group first", tested=False)
        self.edit("README.md", "## Backups", "## Backups\n")
        self.commit("docs")
        self.assertLeftToAPerson("name the administrators' group first")

    def test_instructions_below_the_line(self):
        self.edit("README.md", "## Backups", "## Backups\n")
        self.commit("docs\n\nUpdate-by-hand:\n- name the group\n- restart Authelia\n\nCo-Authored-By: x")
        self.assertLeftToAPerson("- name the group\n- restart Authelia\n")

    def test_volview(self):
        self.edit("services/volview/docker/Dockerfile", "FROM ", "# x\nFROM ")
        self.commit("volview")
        self.assertLeftToAPerson("VolView")

    def test_version_changed_here_by_hand(self):
        self.write(self.compose, self.compose.read_text(encoding="utf-8")
                   .replace(f"{AUTH}:{self.auth}", f"{AUTH}:mine"))
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        self.assertLeftToAPerson("mine")

    def test_installation_already_behind(self):
        """The files came with git, the image was never changed by hand."""
        self.write(self.compose, self.compose.read_text(encoding="utf-8")
                   .replace(f"{AUTH}:{self.auth}", f"{AUTH}:1.0.0"))
        self.edit("services/nginx/nginx.ssl.conf", "upstream orthanc {", "# x\n    upstream orthanc {")
        # Nothing new on GitHub, and still not up to date.
        self.assertLeftToAPerson(f"auth-service is at 1.0.0 here, {self.auth} was expected")
        self.commit("nginx: a comment")
        self.assertLeftToAPerson(f"auth-service is at 1.0.0 here, {self.auth} was expected")

    def test_installed_by_hand(self):
        self.bump("9.0.0")
        commit = self.commit("auth-service 9.0.0\n\nUpdate-By-Hand: name the group first")
        self.assertLeftToAPerson("name the group first")
        # Half of it, then the other half.
        self.git("pull", "-q", "--ff-only", "origin", "master", cwd=self.here)
        out, _ = self.update(expect=1)
        self.assertIn(f"auth-service is at {self.auth} here, 9.0.0 was expected", out)
        self.update("--check")
        self.write(self.compose, (self.here / "docker-compose.yml.example").read_text(encoding="utf-8"))
        for args in ["--check"], []:
            out, log = self.update(*args)
            self.assertIn(f"Up to date ({commit[:7]})", out)
            self.assertEqual(self.applied(log), [])

    def test_image_from_elsewhere(self):
        self.write(self.compose, self.compose.read_text(encoding="utf-8")
                   .replace(f"image: {AUTH}:", "image: registry.example.org/orthanc-auth-service:"))
        self.edit("services/nginx/nginx.ssl.conf", "upstream orthanc {", "# x\n    upstream orthanc {")
        self.commit("nginx: a comment")
        self.assertLeftToAPerson("auth-service does not run the published image here")

    def test_service_that_does_not_run_here(self):
        text = self.compose.read_text(encoding="utf-8")
        start = text.index("\n  ohif:\n")
        self.write(self.compose, text[:start] + text[text.index("\n  volview:\n"):])
        self.edit("docker-compose.yml.example", "orthanc-ohif:", "orthanc-ohif:9-")
        commit = self.commit("ohif")
        _, log = self.update()
        self.assertInstalled(commit)
        self.assertEqual(self.applied(log), [])

    def test_refuses_an_unusual_copy(self):
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        before = self.compose.read_bytes()

        self.write(self.here / "README.md", "edited here")
        _, log = self.update(expect=1)
        self.assertUntouched(log, before)
        self.git("checkout", "-q", "README.md", cwd=self.here)

        (self.stub / "docker-is-down").touch()
        _, log = self.update(expect=1)
        self.assertUntouched(log, before)
        (self.stub / "docker-is-down").unlink()

        self.git("checkout", "-q", "-b", "other", cwd=self.here)
        _, log = self.update(expect=1)
        self.assertUntouched(log, before)

    @unittest.skipUnless(shutil.which("flock"), "no flock here")
    def test_one_run_at_a_time(self):
        before = self.compose.read_bytes()
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        (self.here / "data/auto-update").mkdir(parents=True)
        other = subprocess.Popen(["flock", "data/auto-update/lock", "sleep", "60"], cwd=self.here)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        while subprocess.run(["flock", "-n", "data/auto-update/lock", "true"], cwd=self.here).returncode == 0:
            pass
        out, log = self.update(expect=1)
        self.assertIn("another run", out)
        self.assertUntouched(log, before)

    def test_github_does_not_answer(self):
        before = self.compose.read_bytes()
        self.github.rename(self.root / "elsewhere.git")
        _, log = self.update(expect=1)
        self.assertUntouched(log, before)

    @unittest.skipIf(getattr(os, "geteuid", lambda: 0)() == 0, "root writes everywhere")
    def test_compose_file_that_cannot_be_written(self):
        before = self.compose.read_bytes()
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        self.compose.chmod(0o400)
        out, log = self.update(expect=1)
        self.assertIn("cannot write docker-compose.yml", out)
        self.assertUntouched(log, before)

    def test_image_that_cannot_be_downloaded(self):
        before = self.compose.read_bytes()
        self.bump("9.9.9")
        self.commit("auth-service 9.9.9")
        _, log = self.update(expect=1)
        self.assertUntouched(log, before)

    def test_installation_that_already_has_a_problem(self):
        before = self.compose.read_bytes()
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        (self.stub / "stack-is-down").touch()
        _, log = self.update(expect=1)
        self.assertUntouched(log, before)

    # --- how it goes back -----------------------------------------------------

    def test_version_that_does_not_work(self):
        before, inode = self.compose.read_bytes(), self.compose.stat().st_ino
        self.edit("services/nginx/nginx.ssl.conf", "upstream orthanc {", "# DOES-NOT-WORK\nupstream orthanc {")
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        out, log = self.update(expect=1)
        self.assertIn(f"Back on {self.installed[:7]}", out)
        self.assertInstalled(self.installed, f"{AUTH}:{self.auth}")
        self.assertEqual(self.compose.read_bytes(), before)
        self.assertEqual(self.compose.stat().st_ino, inode)
        # Once for the new version, once for the one it goes back to.
        self.assertEqual(self.applied(log), ["apply auth-service nginx"] * 2)

        # The next night: not again.
        out, log = self.update()
        self.assertIn("set aside", out)
        self.assertUntouched(log, before)

        # The version that repairs it is installed.
        self.edit("services/nginx/nginx.ssl.conf", "# DOES-NOT-WORK\n", "")
        self.bump("9.0.1")
        commit = self.commit("auth-service 9.0.1")
        self.update()
        self.assertInstalled(commit, f"{AUTH}:9.0.1")
        self.assertFalse((self.here / "data/auto-update/skipped").exists())

    def test_neither_version_answers(self):
        before = self.compose.read_bytes()
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        (self.stub / "no-version-works").touch()
        for _ in range(2):    # until someone comes, every night
            out, log = self.update(expect=1)
            self.assertIn("WARNING", out)
            self.assertEqual(self.head(self.here), self.installed)
            self.assertEqual(self.compose.read_bytes(), before)
        (self.stub / "no-version-works").unlink()
        out, log = self.update(expect=1)
        self.assertIn("Back on", out)
        self.assertInstalled(self.installed)
        self.assertEqual(self.applied(log), ["apply auth-service"])

    def test_going_back_drops_what_the_version_added(self):
        self.write(self.developer / "services/nginx/conf.d/new.conf", "# x\n")
        self.edit("services/nginx/nginx.ssl.conf", "upstream orthanc {", "# DOES-NOT-WORK\nupstream orthanc {")
        self.commit("nginx: one more file")
        _, log = self.update(expect=1)
        self.assertFalse((self.here / "services/nginx/conf.d/new.conf").exists())
        self.assertEqual(len([line for line in log if "--force-recreate" in line]), 1)

    def test_configuration_refused_by_compose(self):
        """The new version is written, and compose no longer accepts the file."""
        self.write(self.stub / "docker", DOCKER.replace(
            "NOT-YAML docker-compose.yml", "orthanc-auth-service:9.0.0 docker-compose.yml"))
        before = self.compose.read_bytes()
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        self.update(expect=1)
        self.assertInstalled(self.installed)
        self.assertEqual(self.compose.read_bytes(), before)

    def test_version_decided_by_a_file_it_does_not_know(self):
        """COMPOSE_FILE names a third file: what is written here changes nothing."""
        self.write(self.stub / "one-more.yml", f"services:\n  auth-service:\n    image: {AUTH}:{self.auth}\n")
        before = self.compose.read_bytes()
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        self.update(expect=1)
        self.assertInstalled(self.installed)
        self.assertEqual(self.compose.read_bytes(), before)

    def test_power_cut_then_the_update_is_finished(self):
        self.bump("9.0.0")
        commit = self.commit("auth-service 9.0.0")
        self.cut_the_power()
        self.assertEqual(self.head(self.here), commit)
        out, log = self.update()
        self.assertInstalled(commit, f"{AUTH}:9.0.0")
        self.assertEqual(self.applied(log), ["apply auth-service"])

    def test_power_cut_then_the_version_does_not_work(self):
        before = self.compose.read_bytes()
        self.bump("9.0.0")
        self.edit("services/nginx/nginx.ssl.conf", "upstream orthanc {", "# DOES-NOT-WORK\nupstream orthanc {")
        self.commit("auth-service 9.0.0")
        self.cut_the_power()
        self.update(expect=1)
        self.assertInstalled(self.installed)
        self.assertEqual(self.compose.read_bytes(), before)

    def test_power_cut_then_someone_took_over(self):
        self.bump("9.0.0")
        self.commit("auth-service 9.0.0")
        self.cut_the_power()
        self.edit("README.md", "## Backups", "## Backups\n")
        by_hand = self.commit("docs")
        self.git("pull", "-q", "--ff-only", "origin", "master", cwd=self.here)
        out, log = self.update()
        self.assertIn("Up to date", out)
        self.assertInstalled(by_hand)
        self.assertEqual(self.applied(log), [])

    def cut_the_power(self):
        """Stops the script dead while it puts the new version into service."""
        (self.stub / "power-cut").touch()
        run(SH, "scripts/auto-update.sh", cwd=self.here, env=self.env, check=False)
        self.assertTrue((self.here / "data/auto-update/installing").exists())


if __name__ == "__main__":
    unittest.main()
