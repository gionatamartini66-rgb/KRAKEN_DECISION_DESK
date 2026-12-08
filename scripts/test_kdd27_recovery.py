"""Recovery discriminators: no live wallet, network or operational runtime."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from scripts import kdd27_recovery as rc


def stamp(offset=0):
    return (rc.now() + dt.timedelta(seconds=offset)).isoformat()


def wait_for(predicate, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        v = predicate()
        if v:
            return v
        time.sleep(.15)
    raise AssertionError("bounded wait expired")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "runtime"
        self.root.mkdir()
        (self.root / "scripts").mkdir()
        (self.root / "scripts/__init__.py").touch()
        shutil.copyfile(rc.__file__, self.root / "scripts/kdd27_recovery.py")
        (self.root / "scripts/kdd27_service.py").write_text(
            "import time\nwhile True: time.sleep(.2)\n")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        (self.root / "serve.py").write_text(
            "from http.server import HTTPServer,BaseHTTPRequestHandler\n"
            "class H(BaseHTTPRequestHandler):\n"
            " def do_GET(self):\n"
            "  self.send_response(200 if self.path=='/stato' else 404);self.end_headers()\n"
            " def log_message(self,*a): pass\n"
            f"HTTPServer(('127.0.0.1',{self.port}),H).serve_forever()\n")
        dbdir = self.root / ".kdd27_private"
        dbdir.mkdir()
        self.db = dbdir / "monitor.sqlite3"
        self.until = stamp(3600)
        self.start = stamp(-100)
        with sqlite3.connect(self.db) as c:
            c.executescript("CREATE TABLE trial_policy(id PRIMARY KEY,starts,expires);"
                            "CREATE TABLE monitor_exports(observation_id,filename,sha256);"
                            "CREATE TABLE drive_receipts(observation_id);"
                            "CREATE TABLE service_state(key,value);"
                            "CREATE TABLE observations(id,payload);"
                            "INSERT INTO observations VALUES('original','unchanged');")
            c.execute("INSERT INTO trial_policy VALUES(1,?,?)", (self.start, self.until))
            c.execute("INSERT INTO service_state VALUES('heartbeat',?)", (json.dumps(self.start),))
            c.executemany("INSERT INTO monitor_exports VALUES(?,?,?)",
                          [('a','a.json','1'*64),('b','b.json','2'*64)])
            c.execute("INSERT INTO drive_receipts VALUES('a')")
        self.state = self.base / "recovery"
        self.original = hashlib.sha256(self.db.read_bytes()).hexdigest()

    def prepare(self, bin_dir=None, **kw):
        opts = dict(python=sys.executable, bash=shutil.which("bash"),
                    runsvdir=str(bin_dir / "runsvdir") if bin_dir else "/bin/true",
                    runsv=str(bin_dir / "runsv") if bin_dir else "/bin/true",
                    sv=str(bin_dir / "sv") if bin_dir else "/bin/true",
                    not_before=self.start, monitor_until=self.until,
                    web_allowed=True, port=self.port)
        opts.update(kw)
        return rc.prepare(self.state, self.root, **opts)

    def test_prepare_disarmed_and_no_runtime_mutation(self):
        c = self.prepare()
        self.assertFalse(rc.permitted(c, "monitor"))
        self.assertFalse(rc.permitted(c, "web"))
        self.assertEqual(rc.reconcile(c, "job"), "DISARMED")
        for r in rc.ROLES:
            self.assertTrue((rc.role_dir(c,r)/"down").exists())
            self.assertTrue(os.access(rc.role_dir(c,r)/"run", os.X_OK))
        self.assertIn("recover --source job", (self.state/"job.sh").read_text())
        self.assertIn("recover --source boot", (self.state/"boot.sh").read_text())
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), self.original)

    def test_policy_exact_expiration_no_new_authorization(self):
        c = self.prepare()
        rc.atomic(self.state/"armed", {})
        self.assertTrue(rc.permitted(c, "monitor"))
        self.assertTrue(rc.permitted(c, "web"))
        self.assertFalse(rc.permitted(c, "monitor", rc.instant(self.until)))
        self.assertFalse(rc.permitted(dict(c, monitor_until=stamp(3700)), "monitor"))
        self.assertFalse(rc.permitted(dict(c, monitor_until=None), "monitor"))
        self.assertFalse(rc.permitted(dict(c, not_before=stamp(60)), "web"))
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), self.original)

    def test_receipt_plan_is_read_only(self):
        self.assertEqual(rc.receipt_plan(self.root), [
            dict(observation_id="b", filename="b.json", sha256="2"*64)])
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), self.original)

    def test_diagnose_suspension_restart_and_reboot(self):
        x = dict(clock=dict(boot_id="boot-a",boottime=100,monotonic=90),
                 leader=dict(pid=50,start=10))
        y = dict(clock=dict(boot_id="boot-a",boottime=500,monotonic=190),
                 leader=dict(pid=50,start=20))
        self.assertIn("DEVICE_SUSPEND_INTERVAL", rc.classify(x,y))
        self.assertIn("LEADER_INSTANCE_CHANGED", rc.classify(x,y))
        y["clock"]["boot_id"] = "boot-b"
        self.assertEqual(rc.classify(x,y), ["DEVICE_REBOOT"])

    def test_concurrent_reconcile_refused(self):
        c = self.prepare()
        rc.atomic(self.state/"armed", {})
        with rc.lock(self.state/"reconcile.lock") as fd:
            self.assertIsNotNone(fd)
            self.assertEqual(rc.reconcile(c,"boot"),"BUSY")
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), self.original)

    def test_exec_guard_survives_wrapper(self):
        c = self.prepare()
        rc.atomic(self.state/"armed", {})
        p = subprocess.Popen([sys.executable,"-m","scripts.kdd27_recovery",
                              "--state",str(self.state),"role","monitor"], cwd=self.root)
        def cleanup():
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)
        self.addCleanup(cleanup)
        wait_for(lambda: rc.role_identity(c,"monitor"))
        self.assertTrue(rc.held(self.state/"monitor.lock"))
        self.assertEqual(rc.role_identity(c,"monitor")["pid"],p.pid)
        p.kill()
        p.wait(timeout=5)
        self.assertFalse(rc.held(self.state/"monitor.lock"))

    def test_libc_pidfd_fallback_on_own_child(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
        try:
            # Exercise Bionic-compatible libc path on Linux as well.
            with mock.patch.object(os, "pidfd_open", None, create=True), \
                 mock.patch.object(signal, "pidfd_send_signal", None, create=True):
                fd = rc.open_pidfd(p.pid)
                try:
                    self.assertEqual(rc.send_pidfd(fd, 0), 0)
                    rc.send_pidfd(fd, signal.SIGTERM)
                finally:
                    os.close(fd)
            self.assertEqual(p.wait(timeout=5), -signal.SIGTERM)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()

    @unittest.skipUnless(os.environ.get("KDD_RECOVERY_RUNIT_DIR"), "real runit fixture not supplied")
    def test_real_runit_loss_orphan_concurrency_and_rollback(self):
        c = self.prepare(Path(os.environ["KDD_RECOVERY_RUNIT_DIR"]))
        subprocess.run([sys.executable,"-m","scripts.kdd27_recovery","--state",str(self.state),"arm","--confirm"],
                       cwd=self.root,check=True,timeout=10)
        def cleanup():
            rc.disarm(c)
            for p in rc.processes():
                if p["pid"] == os.getpid():
                    continue
                args = p["args"]
                # Kill only exact fixture paths, never another runtime.
                if (str(self.state) in args or str(rc.services(c)) in args or
                        os.path.realpath(p["cwd"]) in {str(self.root),*(str(rc.role_dir(c,r)) for r in rc.ROLES)}):
                    try:
                        os.kill(p["pid"],signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        self.addCleanup(cleanup)

        def job():
            return subprocess.run([str(self.state/"job.sh")],check=True,
                                  capture_output=True,text=True,timeout=100).stdout.strip()

        def ready():
            q=rc.snapshot(c)
            return q if all(q.get(k) for k in ("leader","monitor_supervisor","web_supervisor",
                                                "monitor","web","server")) and rc.health(c) else None

        self.assertEqual(job(),"INFRASTRUCTURE_READY")
        first=wait_for(ready)
        # Simulate entire process-chain loss, not an individual child.
        for key in ("leader","monitor_supervisor","web_supervisor","monitor","web","server"):
            try:
                os.kill(first[key]["pid"],signal.SIGKILL)
            except ProcessLookupError:
                pass
        wait_for(lambda: not rc.leaders(c,rc.processes()) and
                 all(not rc.held(self.state/(r+".lock")) for r in ("monitor","web","server")))
        self.assertEqual(job(),"INFRASTRUCTURE_READY")
        second=wait_for(ready)
        for key in ("leader","monitor","web","server"):
            self.assertNotEqual((first[key]["pid"],first[key]["start"]),
                                (second[key]["pid"],second[key]["start"]))

        # Root supervisor only: orphan runsv units need graceful reattachment.
        os.kill(second["leader"]["pid"],signal.SIGKILL)
        wait_for(lambda: not rc.leaders(c,rc.processes()))
        result=job()
        if result == "DEFER_ORPHAN":
            result=job()
        self.assertEqual(result,"INFRASTRUCTURE_READY")
        third=wait_for(ready)
        self.assertNotEqual(second["leader"]["pid"],third["leader"]["pid"])

        # Concurrent Boot and periodic triggers must not duplicate instances.
        p=subprocess.Popen([str(self.state/"boot.sh")],stdout=subprocess.PIPE,text=True)
        other=job()
        output=p.communicate(timeout=100)[0].strip()
        self.assertIn(other,("BUSY","INFRASTRUCTURE_READY"))
        self.assertIn(output,("BUSY","INFRASTRUCTURE_READY"))
        after=wait_for(ready)
        self.assertEqual(third["leader"]["pid"],after["leader"]["pid"])
        self.assertEqual(third["monitor"]["pid"],after["monitor"]["pid"])
        self.assertEqual(third["server"]["pid"],after["server"]["pid"])
        self.assertEqual(len(rc.leaders(c,rc.processes())),1)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(),self.original)

        # A revoked/mismatched policy cannot be restored by a runit restart.
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE trial_policy SET expires=? WHERE id=1",(stamp(-1),))
        preserved=hashlib.sha256(self.db.read_bytes()).hexdigest()
        os.kill(after["monitor"]["pid"],signal.SIGKILL)
        wait_for(lambda: not rc.held(self.state/"monitor.lock"))
        self.assertEqual(job(),"INFRASTRUCTURE_READY")
        self.assertFalse(rc.permitted(c,"monitor"))
        self.assertFalse(rc.held(self.state/"monitor.lock"))
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(),preserved)

        # Kill the watchdog alone; the listener retains its guard across exec.
        # runit starts another watchdog, but it must not start another listener.
        prior_web=wait_for(lambda: rc.role_identity(c,"web"))
        prior_server=wait_for(lambda: rc.role_identity(c,"server"))
        os.kill(prior_web["pid"],signal.SIGKILL)

        def replacement_web():
            current = rc.role_identity(c,"web")
            if current and (current["pid"], current["start"]) != (prior_web["pid"], prior_web["start"]):
                return current
            return None

        wait_for(replacement_web)
        current_server=rc.role_identity(c,"server")
        self.assertIsNotNone(current_server, "guarded listener disappeared during watchdog replacement")
        self.assertEqual((current_server["pid"],current_server["start"]),
                         (prior_server["pid"],prior_server["start"]))
        self.assertTrue(rc.health(c))
        rc.disarm(c)
        wait_for(lambda: all(not rc.held(self.state/(r+".lock")) for r in ("monitor","web","server")))
        self.assertEqual(job(),"DISARMED")
        self.assertFalse(rc.health(c))
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(),preserved)
        records=[json.loads(line) for line in (self.state/"events.jsonl").read_text().splitlines()]
        self.assertGreaterEqual(sum(x["event"]=="SUPERVISOR_STARTED" for x in records),3)
        self.assertTrue(any(x["event"]=="CHECK_RESULT" and x["source"]=="job" for x in records))
        print("REAL_RUNIT_CHAIN_LOSS_ORPHAN_RECOVERY_CONCURRENCY_EXPIRY_ORPHAN_ROLLBACK_PASS")


if __name__ == "__main__":
    unittest.main()
